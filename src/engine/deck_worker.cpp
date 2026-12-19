#include "deck.hpp"
#include <algorithm>
#include <chrono>
#include <cinttypes>
#include <cmath>
#include <cstdio>
#include <future>
#include <stdexcept>

namespace vcpi {
namespace {
constexpr int waveformOverviewBins = 96, waveformDetailBinsPerSecond = 32;
}

struct Deck::WaveformScan {
    struct Energy {
        double total = 0, bass = 0, mid = 0, treble = 0;
    };
    int track = 0;
    std::unique_ptr<juce::AudioFormatReader> reader;
    juce::int64 offset = 0, bins = 0, subdivisions = 0;
    Energy energy, overviewEnergy;
    std::array<double, 2> crossoverGain{};
    std::array<std::array<double, 2>, 2> crossoverState{};
    Waveform levels;
};

// Reader and analysis state is prepared before the worker starts or while it is joined;
// otherwise only the worker runs these operations. Render consumes the published buffers.
void Deck::setError(std::uint64_t id, const std::string& text) {
    std::lock_guard<std::mutex> lock(controlMutex);
    if (latestRequest.load(std::memory_order_acquire) != id) return;
    {
        std::lock_guard<std::mutex> errorLock(errorMutex);
        lastError = text;
    }
    finishedRequest.store(id, std::memory_order_release);
}
bool Deck::fill(Stream& stream) {
    if (stream.failed.load(std::memory_order_relaxed)) return false;
    const auto written = stream.written.load(std::memory_order_relaxed);
    const auto released = stream.released.load(std::memory_order_acquire);
    const auto available = stream.capacity - static_cast<std::size_t>(written - released);
    if (available < decodeFrames) return false;
    // Read ahead across EOF so the renderer can wrap without a seek or a
    // resampler reset. Only preroll before the start of a fresh stream is silent.
    int offset = 0;
    if (stream.nextSource < 0) {
        offset = static_cast<int>(-stream.nextSource);
        decode.clear(0, offset);
        stream.nextSource = 0;
    }
    while (offset < decodeFrames) {
        const auto count = static_cast<int>(std::min<juce::int64>(
            decodeFrames - offset, stream.length - stream.nextSource));
        if (!stream.reader->read(&decode, offset, count, stream.nextSource, true, true))
            throw std::runtime_error("Failed reading deck audio");
        const auto start = offset;
        offset += count;
        stream.nextSource += count;
        if (stream.nextSource != stream.length) break;
        stream.nextSource = 0;
        if (count != stream.length) continue;
        // A full short song is already decoded. Tile it instead of seeking
        // the reader back to zero for every repeat inside this chunk.
        while (offset < decodeFrames) {
            const auto copied = std::min(offset - start, decodeFrames - offset);
            for (unsigned channel = 0; channel < stream.reader->numChannels; ++channel)
                decode.copyFrom(channel, offset, decode, channel, start, copied);
            offset += copied;
        }
        stream.nextSource = (offset - start) % count;
    }
    if (stream.reader->numChannels == 1) decode.copyFrom(1, 0, decode, 0, 0, decodeFrames);
    auto next = written;
    for (int frame = 0; frame < decodeFrames; ++frame) {
        const auto index = static_cast<std::size_t>(next) & (stream.capacity - 1);
        for (int channel = 0; channel < 2; ++channel) {
            const auto value = decode.getSample(channel, frame);
            stream.ring[channel][index] = value;
            if (index < mirror) stream.ring[channel][stream.capacity + index] = value;
        }
        ++next;
    }
    stream.written.store(next, std::memory_order_release);
    return true;
}
void Deck::logLoopTrace() noexcept {
    if (!loopTraceReady.load(std::memory_order_acquire)) return;
    const auto trace = loopTrace;
    loopTraceReady.store(false, std::memory_order_release);
    std::fprintf(stderr, "deck-loop-wrap wrap=%" PRIu64 " wait_frames=%" PRIu64
                 " sync=%d clock_beat_before=%.9f clock_beat_after=%.9f"
                 " source_beat_before=%.9f source_beat_after=%.9f"
                 " phase_error_before=%.9f phase_error_after=%.9f"
                 " speed_before=%.9f speed_after=%.9f"
                 " after_frames=%d after_buffer_frames=%d"
                 " after_peak_phase_error=%.9f after_peak_phase_ms=%.3f"
                 " after_min_speed=%.9f after_max_speed=%.9f"
                 " after_peak_clock_step_error=%.9f\n",
                 trace.wrap, trace.waitFrames, trace.synced,
                 trace.clockBefore, trace.clockAfter, trace.sourceBefore, trace.sourceAfter,
                 trace.phaseBefore, trace.phaseAfter, trace.speedBefore, trace.speedAfter,
                 trace.afterFrames, trace.afterBufferFrames,
                 trace.peakPhaseError, 1000 * trace.peakPhaseFrame / outputRate,
                 trace.minSpeed, trace.maxSpeed, trace.peakClockStepError);
}
int Deck::reclaimStream(Stream& stream) noexcept {
    auto state = stream.state.load(std::memory_order_acquire);
    if (state == ready && cancelled(stream.request.id) &&
        stream.state.compare_exchange_strong(state, retired, std::memory_order_acq_rel))
        state = retired;
    // Analysis and slice checkpoints also feed the rings between wraps.
    // A preparing reader may still belong to the analysis task itself.
    if (state != retired) return state;
    stream.reader.reset();
    stream.state.store(free, std::memory_order_release);
    return free;
}
bool Deck::feedStreams() {
    logLoopTrace();
    bool didWork = false;
    for (auto& stream : streams) {
        const auto state = reclaimStream(stream);
        if (state != active && state != ready && state != held) continue;
        try { didWork = fill(stream) || didWork; }
        catch (const std::exception& error) {
            stream.failed.store(true, std::memory_order_release);
            setError(stream.request.id, error.what());
        } catch (...) {
            stream.failed.store(true, std::memory_order_release);
            setError(stream.request.id, "Unknown deck read failure");
        }
    }
    return prepareLoop() || didWork;
}
std::unique_ptr<juce::AudioFormatReader> Deck::openReader(const Track& track, const BeatAnalysisCache& source) {
    const juce::File file{juce::String(track.path)};
    if (!file.hasFileExtension("wav;wave;aif;aiff;aifc;mp3;flac"))
        throw std::invalid_argument("Deck supports AIFF, WAV, MP3 and FLAC files");
    auto* format = formats.findFormatForFileExtension(file.getFileExtension());
    std::unique_ptr<juce::AudioFormatReader> reader;
    if (format) reader.reset(format->createReaderFor(source.openSource().release(), true));
    if (!reader) throw std::runtime_error("Unable to decode deck audio: " + file.getFullPathName().toStdString());
    if (reader->numChannels < 1 || reader->numChannels > 2)
        throw std::invalid_argument("Deck audio must be mono or stereo");
    if (!std::isfinite(reader->sampleRate) || reader->sampleRate < 8000 ||
        reader->sampleRate > 768000 || reader->lengthInSamples <= 0)
        throw std::invalid_argument("Invalid deck audio rate or empty audio");
    return reader;
}
bool Deck::scanWaveform(WaveformScan& scan) {
    const int track = appliedTrack.load(std::memory_order_acquire);
    auto& song = tracks[static_cast<std::size_t>(track - 1)];
    if (scan.track != track) {
        scan = {};
        scan.track = track;
    }
    if (song.waveform) return false;
    try {
        // A separate sequential reader avoids disturbing playback or doing
        // costly random seeks in compressed files. Process one chunk at a time.
        if (!scan.reader) {
            const auto& source = streams[publishedStream.load(std::memory_order_acquire)];
            if (source.state.load(std::memory_order_acquire) != active || source.request.track != track) return false;
            scan.reader = openReader(song, *source.gridSource);
            scan.levels.phraseStarts = source.grid.phraseStarts;
            const auto length = scan.reader->lengthInSamples;
            const auto overviewBins = std::min<juce::int64>(waveformOverviewBins, length);
            if (scan.levels.phraseStarts) {
                // Keep the first exact onset in each overview bin. The dashboard's
                // zoomed cue view and phrase jumps still use the full onset map.
                const auto& starts = *scan.levels.phraseStarts;
                const auto duration = length / scan.reader->sampleRate;
                auto markers = std::make_shared<std::vector<double>>();
                markers->reserve(std::min<std::size_t>(starts.size(), overviewBins));
                juce::int64 previous = -1;
                for (const auto seconds : starts) {
                    if (seconds > duration) break;
                    const auto fraction = seconds / duration;
                    const auto bin = std::min(static_cast<juce::int64>(fraction * overviewBins), overviewBins - 1);
                    if (bin != previous) markers->push_back(fraction);
                    previous = bin;
                }
                scan.levels.overviewMarkers = std::move(markers);
            }
            const auto wanted = std::ceil(length / scan.reader->sampleRate * waveformDetailBinsPerSecond
                                          / overviewBins);
            scan.subdivisions = static_cast<juce::int64>(
                std::clamp(wanted, 1.0, static_cast<double>(std::min<juce::int64>(128, length / overviewBins))));
            scan.bins = overviewBins * scan.subdivisions;
            scan.levels.overview.reserve(overviewBins * waveformBinBytes);
            scan.levels.detail.reserve(scan.bins * waveformBinBytes);
            // First-order crossovers split bass from mids at 250 Hz and mids from treble at 3 kHz.
            const auto prewarp = [rate = scan.reader->sampleRate](double frequency) {
                const auto w = std::tan(juce::MathConstants<double>::pi * frequency / rate);
                return w / (1 + w);
            };
            scan.crossoverGain = {prewarp(250), prewarp(3000)};
        }
        const auto length = scan.reader->lengthInSamples;
        const auto boundary = [length, bins = scan.bins](juce::int64 index) {
            return (length / bins) * index + (length % bins) * index / bins;
        };
        const auto count = static_cast<int>(std::min<juce::int64>(decodeFrames, length - scan.offset));
        if (!scan.reader->read(&decode, 0, count, scan.offset, true, true))
            throw std::runtime_error("Failed reading deck waveform");
        const auto channels = scan.reader->numChannels;
        const auto appendBin = [channels](std::string& levels, const WaveformScan::Energy& energy, juce::int64 frames) {
            const auto mean = energy.total / (frames * static_cast<double>(channels));
            const auto scaled = std::isfinite(mean) && mean > 0
                ? std::clamp(1.0 + std::log10(mean) / 6, 0.0, 1.0) : 0.0; // -60 to 0 dBFS.
            const auto level = std::lround(255 * scaled);
            if (!level) {
                levels.append(waveformBinBytes, '\0');
                return;
            }
            const auto bassAndMid = energy.bass + energy.mid;
            const auto scale = 255 / (bassAndMid + energy.treble);
            levels.push_back(static_cast<char>(level));
            levels.push_back(static_cast<char>(std::lround(scale * energy.bass)));
            levels.push_back(static_cast<char>(255 - std::lround(scale * bassAndMid)));
        };
        // The complementary high-pass output is the input minus this low-pass output.
        const auto lowPass = [](double input, double gain, double& state) {
            const auto step = (input - state) * gain;
            const auto low = state + step;
            state = low + step;
            return low;
        };
        const auto cleanState = [](double state) {
            return std::isfinite(state) && std::abs(state) >= 1e-30 ? state : 0;
        };
        const auto [bassGain, midGain] = scan.crossoverGain;
        for (int start = 0; start < count;) {
            const auto bin = static_cast<juce::int64>(scan.levels.detail.size() / waveformBinBytes);
            const auto end = boundary(bin + 1);
            const auto frames = static_cast<int>(std::min<juce::int64>(count - start, end - scan.offset));
            for (unsigned channel = 0; channel < channels; ++channel) {
                const auto* samples = decode.getReadPointer(channel, start);
                auto [bassState, midState] = scan.crossoverState[channel];
                for (int i = 0; i < frames; ++i) {
                    const auto sample = static_cast<double>(samples[i]);
                    const auto bass = lowPass(sample, bassGain, bassState);
                    const auto upper = sample - bass;
                    const auto mid = lowPass(upper, midGain, midState);
                    const auto treble = upper - mid;
                    scan.energy.total += sample * sample;
                    scan.energy.bass += bass * bass;
                    scan.energy.mid += mid * mid;
                    scan.energy.treble += treble * treble;
                }
                // Keep state across bins and chunks, but drop subnormals and invalid filter state.
                scan.crossoverState[channel] = {cleanState(bassState), cleanState(midState)};
            }
            start += frames;
            scan.offset += frames;
            if (scan.offset != end) break;
            appendBin(scan.levels.detail, scan.energy, end - boundary(bin));
            scan.overviewEnergy.total += scan.energy.total;
            scan.overviewEnergy.bass += scan.energy.bass;
            scan.overviewEnergy.mid += scan.energy.mid;
            scan.overviewEnergy.treble += scan.energy.treble;
            scan.energy = {};
            if ((bin + 1) % scan.subdivisions == 0) {
                appendBin(scan.levels.overview, scan.overviewEnergy, end - boundary(bin + 1 - scan.subdivisions));
                scan.overviewEnergy = {};
            }
        }
        if (scan.offset != length) return true;
    } catch (const std::exception&) {
        scan.levels = {};  // Optional display data must never fail a playable deck.
    }
    scan.reader.reset();
    std::lock_guard<std::mutex> lock(controlMutex);
    song.waveform.emplace(std::move(scan.levels));
    return true;
}

bool Deck::analyze(Track& track, juce::AudioFormatReader& reader, std::uint64_t id, BeatAnalysis& grid) {
    {
        std::lock_guard<std::mutex> lock(controlMutex);
        if (cancelled(id)) return false;
        analyzingTrackId = track.id;
    }
    // The same bounded, cancellable QM task serves selected and unvisited
    // entries. Its reader is private; this worker keeps ALL playable rings fed.
    std::atomic<bool> cancel{false};
    try {
        auto result = std::async(std::launch::async, [&] {
            return analyzeBeats(reader, cancel, track.path, track.bpmHint);
        });
        while (result.wait_for(std::chrono::milliseconds(1)) != std::future_status::ready) {
            if (cancelled(id)) cancel.store(true, std::memory_order_relaxed);
            feedStreams();
        }
        grid = result.get();
    } catch (...) {
        std::lock_guard<std::mutex> lock(controlMutex);
        analyzingTrackId.clear();
        throw;
    }
    std::lock_guard<std::mutex> lock(controlMutex);
    analyzingTrackId.clear();
    return !cancelled(id);
}
bool Deck::ensureGrid(Track& track, std::uint64_t id, GridLoad load, Stream* stream) {
    if (cancelled(id)) return false;
    BeatAnalysisCache source(track.path, track.bpmHint);
    if (stream) stream->reader = openReader(track, source);
    const bool sameSource = track.gridSource && source.matches(*track.gridSource);
    std::optional<BeatAnalysis> grid;
    if (track.loopBpm > 0) {
        // The recorder rotated this file to its first beat. Never substitute
        // a detected tempo or a cached offset for its exact whole-file grid.
        grid = BeatAnalysis{track.loopBpm, 0, 1};
    } else if (load == GridLoad::refresh) {
        source.erase();
        // A superseding seek may use only cached analysis. Once erasure
        // succeeds, it must not resurrect the worker's copy either. The
        // active stream keeps its own applied grid until a render commit.
        track.grid.reset();
        track.analysis->bpm.store(0, std::memory_order_release);
    } else grid = sameSource && track.grid ? track.grid : source.load();
    if (!grid && load != GridLoad::cached) {
        // Cache hits never open or decode a separate analysis reader.
        auto ownedReader = stream ? nullptr : openReader(track, source);
        BeatAnalysis analyzed;
        if (!analyze(track, stream ? *stream->reader : *ownedReader, id, analyzed)) return false;
        source.store(analyzed);
        grid = analyzed;
    }
    // A completed result can stay on disk even if a newer request superseded it.
    auto identity = sameSource ? nullptr : std::make_shared<BeatAnalysisCache>(std::move(source));
    std::lock_guard<std::mutex> lock(controlMutex);
    if (cancelled(id)) return false;
    if (identity) track.gridSource = std::move(identity);
    if (!sameSource || load == GridLoad::refresh) track.waveform.reset();
    track.grid = grid;
    track.analysis->bpm.store(grid ? grid->bpm : 0, std::memory_order_release);
    return true;
}
void Deck::unavailable(Track& track, std::uint64_t id) {
    std::lock_guard<std::mutex> lock(controlMutex);
    if (cancelled(id)) return;
    track.grid.reset();
    track.gridSource.reset();
    track.analysis->bpm.store(0, std::memory_order_release);
}

void Deck::prepareCatalog(Stream& stream, Request wanted, std::vector<Track>& entries, bool filter, GridLoad load) {
    const int initial = wanted.track;
    const int count = static_cast<int>(entries.size());
    for (int offset = 0; offset < (filter ? count : 1); ++offset) {
        wanted.track = (initial - 1 + offset) % count + 1;
        auto& track = entries[static_cast<std::size_t>(wanted.track - 1)];
        if (offset != 0) {
            wanted.song = track.memory->load();
            wanted.song.play = false;
            wanted.seconds = wanted.song.position;
            wanted.mode = selection;
        }
        try {
            if (prepare(stream, wanted, track, filter, load)) return;
            throw std::runtime_error("Deck playlist preparation was cancelled");
        } catch (const std::exception&) {
            if (!filter || cancelled(wanted.id)) throw;
            unavailable(track, wanted.id);
        }
    }
    if (load == GridLoad::cached)
        throw std::runtime_error("No sync-ready playlist entries in the beat-grid cache; load the playlist to analyze it");
    throw std::runtime_error("No sync-ready playlist entries: no readable audio with a reliable beat grid");
}
bool Deck::prepare(Stream& stream, const Request& wanted, Track& track, bool requireGrid, GridLoad load) {
    stream.request = wanted;
    if (!ensureGrid(track, wanted.id, load, &stream)) return false;
    stream.rate = stream.reader->sampleRate;
    stream.length = stream.reader->lengthInSamples;
    stream.gridSource = track.gridSource;
    stream.grid = track.grid.value_or(BeatAnalysis{});
    stream.grid.bpm = std::ldexp(stream.grid.bpm, wanted.song.gridOctave);
    if (requireGrid && stream.grid.bpm <= 0)
        throw std::runtime_error("Deck playlist entry is not sync-ready: no reliable beat grid");
    // Analysis may have taken many blocks. Start read-ahead near the live
    // position; publication will align it exactly under render ownership.
    const auto seconds = wanted.mode == catalogRefresh ? positionSeconds.load(std::memory_order_acquire)
                                                       : wanted.seconds;
    return prepareAudio(stream, stream.targetFor(seconds, wanted.song.loop));
}
double Deck::Stream::targetFor(double seconds, const DeckLoopState& loop) const noexcept {
    // The duration advertised to controls must round-trip to the exact end.
    const auto frames = static_cast<double>(length);
    auto position = seconds >= frames / rate ? frames : std::clamp(seconds * rate, 0.0, frames);
    if ((loop.state == looping || loop.state == loopResizing) && grid.bpm > 0) {
        const double anchor = loop.start * rate;
        const double end = anchor + loop.activeBars * 240.0 * rate / grid.bpm;
        if (end <= frames && (position < anchor || (loop.state == looping && position >= end))) position = anchor;
    }
    return position;
}
bool Deck::prepareAudio(Stream& stream, double target, bool loopReturn) {
    const auto obsolete = [&] {
        return loopReturn ? stopping.load(std::memory_order_acquire) ||
                                stream.request.id != finishedRequest.load(std::memory_order_acquire)
                          : cancelled(stream.request.id);
    };
    stream.failed.store(false);
    stream.released.store(0);
    stream.head = 0;
    stream.written.store(0);
    stream.target = target;
    const auto targetFrame = static_cast<juce::int64>(std::floor(target));
    // Keep a half-beat on either side, including the priming window and fades.
    stream.retain = phaseSnap && stream.grid.bpm > 0 ? static_cast<std::uint64_t>(
        std::ceil(30 * stream.rate / stream.grid.bpm + 0.012 * stream.rate)) + history : 0;
    if (stream.request.mode == phraseJump)
        stream.retain = std::max(stream.retain, static_cast<std::uint64_t>(phraseFadeFrames(stream.rate)) + history);
    const auto extraAhead = loopReturn && stream.grid.bpm > 0
        ? static_cast<std::uint64_t>(std::ceil(60 * stream.rate / stream.grid.bpm)) : 0;
    // Render releases space only at block end. Even after a forward phase
    // snap, a full block at maximum pitch and nudge must fit and be primed.
    const auto blockInput = static_cast<std::uint64_t>(std::ceil(stream.rate * maxSourceBlockSeconds)) + 1;
    const auto window = stream.retain + history + blockInput;
    stream.capacity = capacity;
    while (stream.capacity < stream.retain + extraAhead + std::max<std::uint64_t>(window, capacity / 2)
                             + 2 * decodeFrames)
        stream.capacity *= 2;
    for (auto& channel : stream.ring) channel.resize(stream.capacity + mirror);
    const auto start = std::max<juce::int64>(0, targetFrame - static_cast<juce::int64>(stream.retain));
    stream.nextSource = (stream.retain == 0 ? targetFrame : start) - history / 2;
    stream.sourceZero = -stream.nextSource;
    const auto prime = static_cast<std::uint64_t>(targetFrame - stream.nextSource - history / 2);
    const auto ahead = static_cast<std::uint64_t>(std::clamp(stream.rate * 0.25, 8192.0,
                                                             static_cast<double>(capacity / 2)));
    const auto goal = prime + extraAhead + std::max(ahead, window);
    while (stream.written.load() < goal) {
        if (obsolete()) return false;
        if (!fill(stream)) break;
    }
    if (obsolete()) return false;
    // Prime the retained history directly; no discarded convolution is needed.
    // Preserve the fractional source-frame seek phase for the first output.
    stream.sinc[0].reset(stream.ring[0].data() + prime, stream.ring[1].data() + prime,
                         stream.target - targetFrame);
    stream.read[0] = prime + history;
    return true;
}
bool Deck::prepareLoop() {
    const auto id = finishedRequest.load(std::memory_order_acquire);
    const auto start = loopStart.load(std::memory_order_acquire);
    const auto& source = streams[publishedStream.load(std::memory_order_acquire)];
    if (source.state.load(std::memory_order_acquire) != active) return false;
    const auto track = source.request.track;
    Stream* slot = nullptr;
    for (auto& stream : streams) {
        const auto state = stream.state.load(std::memory_order_acquire);
        if (state == free && !slot) slot = &stream;
        if (state != loopReady) continue;
        if (start == stream.target && track == stream.request.track && id == stream.request.id) return false;
        int expected = loopReady;
        stream.state.compare_exchange_strong(expected, retired, std::memory_order_acq_rel);
    }
    if (start < 0 || !slot) return false;
    slot->state.store(preparing, std::memory_order_relaxed);
    slot->request = {id, track, 0, seek};
    slot->target = start;
    try {
        const auto& entry = tracks[static_cast<std::size_t>(track - 1)];
        slot->reader = openReader(entry, *source.gridSource);
        slot->rate = slot->reader->sampleRate;
        slot->length = slot->reader->lengthInSamples;
        // A pending seek may already have refreshed the catalog's grid. The
        // seam and anchor still belong to the reader actually playing.
        if (start >= slot->length || slot->rate != source.rate || slot->length != source.length ||
            slot->reader->numChannels != source.reader->numChannels)
            throw std::runtime_error("Deck loop source changed");
        slot->gridSource = source.gridSource;
        slot->grid = source.grid;
        if (!prepareAudio(*slot, start, true)) {
            slot->state.store(retired, std::memory_order_release);
            return true;
        }
    } catch (...) {
        slot->failed.store(true, std::memory_order_relaxed);
    }
    slot->state.store(loopReady, std::memory_order_release);
    return true;
}
bool Deck::prepareSlices() {
    const auto revision = sliceRevision.load(std::memory_order_acquire);
    if (revision == preparedSliceRevision || revision % 2 != 0) return false;
    const double start = sliceStart.load(std::memory_order_relaxed);
    const double end = sliceEnd.load(std::memory_order_relaxed);
    const double bpm = sliceBpm.load(std::memory_order_relaxed);
    const int track = sliceTrack.load(std::memory_order_relaxed);
    if (revision != sliceRevision.load(std::memory_order_acquire)) return false;
    if (start < 0) {
        preparedSliceRevision = revision;
        return false;
    }
    const auto& source = streams[publishedStream.load(std::memory_order_acquire)];
    if (source.state.load(std::memory_order_acquire) != active || source.request.track != track) return false;
    SliceBank* bank = nullptr;
    for (auto& candidate : sliceBanks) {
        int state = candidate.state.load(std::memory_order_acquire);
        if (state == ready && candidate.revision == revision) return false;
        if ((state == free || state == ready) &&
            candidate.state.compare_exchange_strong(state, preparing, std::memory_order_acq_rel)) {
            bank = &candidate;
            break;
        }
    }
    if (!bank) return false;
    const auto request = latestRequest.load(std::memory_order_acquire);
    const auto checkpoint = [&] {
        if (cancelled(request) || revision != sliceRevision.load(std::memory_order_acquire)) return false;
        feedStreams();
        return true;
    };
    try {
        auto reader = openReader(tracks[static_cast<std::size_t>(track - 1)], *source.gridSource);
        const auto first = static_cast<std::int64_t>(std::floor(start));
        const auto stop = std::min<std::int64_t>(reader->lengthInSamples, static_cast<std::int64_t>(std::ceil(end)));
        const auto cuts = analyzeLoopSlices(*reader, first, stop, bpm, checkpoint);
        const auto beatFrames = static_cast<std::int64_t>(std::ceil(60 * reader->sampleRate / bpm));
        bank->count = 0;
        for (int i = 0; i < deckSliceCount && cuts[i] >= 0 && checkpoint(); ++i) {
            auto& slice = bank->slices[i];
            const auto next = i + 1 < deckSliceCount && cuts[i + 1] >= 0 ? cuts[i + 1] : stop;
            slice.length = std::min(next - cuts[i], beatFrames);
            if (slice.length <= 0) break;
            const auto size = static_cast<int>(slice.length + history + mirror);
            for (auto& pcm : slice.pcm) pcm.resize(static_cast<std::size_t>(size));
            float* channels[]{slice.pcm[0].data(), slice.pcm[1].data()};
            juce::AudioBuffer<float> audio(channels, 2, size);
            const auto pre = cuts[i] - history / 2;
            const auto pad = static_cast<int>(std::max<std::int64_t>(0, -pre));
            if (pad) audio.clear(0, pad);
            const auto readStart = std::max<std::int64_t>(0, pre);
            const int count = static_cast<int>(std::min<std::int64_t>(size - pad, reader->lengthInSamples - readStart));
            if (!reader->read(&audio, pad, count, readStart, true, true))
                throw std::runtime_error("Failed reading deck slice");
            if (pad + count < size) audio.clear(pad + count, size - pad - count);
            if (reader->numChannels == 1) audio.copyFrom(1, 0, audio, 0, 0, size);
            ++bank->count;
        }
        if (checkpoint()) {
            bank->revision = preparedSliceRevision = revision;
            for (int i = 0; i < bank->count; ++i)
                std::fprintf(stderr, "deck-slice pad=%d track_index=%d loop_start=%.6f offset=%.6f "
                                     "source=%.6f length=%.6f\n",
                             i + 1, track, start / reader->sampleRate,
                             (cuts[i] - start) / reader->sampleRate, cuts[i] / reader->sampleRate,
                             bank->slices[i].length / reader->sampleRate);
            bank->state.store(ready, std::memory_order_release);
            return true;
        }
    } catch (const std::exception& error) {
        preparedSliceRevision = revision;
        std::fprintf(stderr, "deck-slice error=%s\n", error.what());
    }
    bank->state.store(free, std::memory_order_release);
    return true;
}

void Deck::work() noexcept {
    std::uint64_t handled = 0;
    WaveformScan waveform;
    while (!stopping.load(std::memory_order_acquire)) {
        bool didWork = false;
        const auto newest = latestRequest.load(std::memory_order_acquire);
        if (newest != handled) {
            waveform = {};
            Request wanted;
            { std::lock_guard<std::mutex> lock(controlMutex); wanted = requested; }
            if (wanted.id == finishedRequest.load(std::memory_order_acquire)) handled = wanted.id;
            else for (auto& stream : streams) {
                if (reclaimStream(stream) != free) continue;
                stream.state.store(preparing, std::memory_order_release);
                auto& track = tracks[static_cast<std::size_t>(wanted.track - 1)];
                const auto load = wanted.mode == reanalysis ? GridLoad::refresh
                    : wanted.mode == selection && track.analysis->bpm.load(std::memory_order_acquire) < 0
                        ? playlistGridLoad : GridLoad::cached;
                try {
                    if (prepare(stream, wanted, track,
                                (syncFilter && wanted.mode == selection) || wanted.mode == gridChange, load))
                        stream.state.store(ready, std::memory_order_release);
                    else stream.state.store(retired, std::memory_order_release);
                } catch (const std::exception& error) {
                    if (wanted.mode == selection) unavailable(track, wanted.id);
                    setError(wanted.id, error.what());
                    stream.state.store(retired, std::memory_order_release);
                } catch (...) {
                    if (wanted.mode == selection) unavailable(track, wanted.id);
                    setError(wanted.id, "Unknown deck preparation failure");
                    stream.state.store(retired, std::memory_order_release);
                }
                handled = wanted.id;
                didWork = true;
                break;
            }
        }
        didWork = feedStreams() || didWork;
        if (latestRequest.load(std::memory_order_acquire) == handled)
            didWork = prepareSlices() || didWork;
        // Waveform work is interruptible between chunks and runs only after
        // read-ahead, slice preparation and any pending selection or seek.
        if (!didWork && latestRequest.load(std::memory_order_acquire) == handled
            && finishedRequest.load(std::memory_order_acquire) == handled)
            didWork = scanWaveform(waveform);
        // Continue the load's one playlist pass. Transport requests preempt
        // unfinished analysis but never rewind to entries already handled.
        if (!didWork && latestRequest.load(std::memory_order_acquire) == handled) {
            while (nextPlaylistEntry < tracks.size() &&
                   tracks[nextPlaylistEntry].analysis->bpm.load(std::memory_order_acquire) >= 0)
                ++nextPlaylistEntry;
            if (nextPlaylistEntry < tracks.size()) {
                auto& track = tracks[nextPlaylistEntry];
                try {
                    if (ensureGrid(track, handled, playlistGridLoad)) ++nextPlaylistEntry;
                } catch (...) {
                    unavailable(track, handled);
                    if (!cancelled(handled)) ++nextPlaylistEntry;
                }
                didWork = true;
            }
        }
        if (!didWork) std::this_thread::sleep_for(std::chrono::milliseconds(1));
    }
}
} // namespace vcpi
