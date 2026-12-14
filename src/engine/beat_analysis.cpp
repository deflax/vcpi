#include "beat_analysis.hpp"
#include <dsp/onsets/DetectionFunction.h>
#include <dsp/tempotracking/TempoTrackV2.h>
#include <juce_audio_formats/juce_audio_formats.h>
#include <algorithm>
#include <array>
#include <cmath>
#include <cstdio>
#include <iomanip>
#include <limits>
#include <numeric>
#include <sstream>
#include <stdexcept>
#include <vector>

namespace vcpi {
namespace {
// TempoTrackV2 contains constants for 44100 / 512 novelty frames per second.
// Normalize audio, rather than changing that frame rate for high-rate files.
constexpr double analysisRate = 22050.0;
constexpr int hop = 256, window = 512, decodeSize = 16384;
constexpr double step = hop / analysisRate, tolerance = 0.025;
constexpr std::size_t trackerWindow = 4096, trackerOverlap = 1024;
constexpr std::size_t minimumBeats = 16;

// Only used by the non-real-time analysis worker. Raw stderr follows the
// daemon's existing debug routing; never emit per-beat or render-thread logs.
struct Diagnostics {
    const char* reason = "cancelled";
    std::size_t windows = 0, silentWindows = 0, invalidWindows = 0;
    std::size_t predicted = 0, boundary = 0, weak = 0, supported = 0;
    std::size_t gaps = 0, unstable = 0, regions = 0, matched = 0, total = 0;
    std::size_t halfBeatMatched = 0;
    bool twoStep = false;
    double bpm = 0, coverage = -1, rms = -1, confidence = -1;

    void log(const std::string& source) const {
        std::ostringstream message;
        message << std::fixed << std::setprecision(4)
                << "beat-analysis source=" << source
                << " reason=" << reason
                << " windows=" << windows << " silent_windows=" << silentWindows
                << " invalid_tracker_windows=" << invalidWindows
                << " predicted_beats=" << predicted << " boundary_beats=" << boundary
                << " weak_beats=" << weak << " supported_beats=" << supported
                << " gap_candidates=" << gaps << " unstable_candidates=" << unstable
                << " stable_regions=" << regions << " matched_beats=" << matched
                << " region_beats=" << total
                << " aligned_beats=" << matched - halfBeatMatched
                << " half_beat_matches=" << halfBeatMatched;
        message << " two_step_double_time=" << (twoStep ? "true" : "false");
        if (bpm > 0) message << " candidate_bpm=" << bpm;
        if (twoStep) message << " selected_bpm=" << bpm * 2;
        if (coverage >= 0) message << " coverage=" << coverage;
        if (rms >= 0) message << " rms_error_ms=" << rms * 1000;
        if (confidence >= 0) message << " confidence=" << confidence;
        message << " required_confidence=" << std::setprecision(2) << minimumGridConfidence
                << " tolerance_ms=25 minimum_beats=16";
        std::fprintf(stderr, "%s\n", message.str().c_str());
    }
};

struct Point { double beat, time; };
struct Fit {
    double x = 0, y = 0, xx = 0, xy = 0, count = 0;
    void add(double beat, double time) {
        x += beat; y += time; xx += beat * beat; xy += beat * time; ++count;
    }
    double period() const { return (count * xy - x * y) / (count * xx - x * x); }
    double offset() const { return (y - period() * x) / count; }
};
struct Region {
    std::vector<Point> points;
    double period = 0, offset = 0;
    double span() const { return points.back().time - points.front().time; }
};

// Choose one phase interpretation for the entire region, not for each point:
// a drifting region must not hop between subdivisions to manufacture a fit.
double regionPhase(const Region& region, double period, double offset) {
    const double midpointBeat = region.points.back().beat * 0.5;
    const double phase = region.offset - offset + midpointBeat * (region.period - period);
    return std::abs(std::remainder(phase, period)) > period * 0.25 ? 0.5 : 0.0;
}

void logRegion(const Region& region, std::size_t index, double period, double offset,
               std::size_t phaseRejected, std::size_t matched, double phase, const std::string& source) {
    const double periodLimit = tolerance * 2 / region.points.size();
    const bool tempoCompatible = std::abs(region.period - period) <= periodLimit;
    const char* disagreement = tempoCompatible ? (phaseRejected ? "phase" : "none")
                                              : (phaseRejected ? "both" : "tempo");
    // Compare fitted local-grid phase at both ends: a tempo mismatch can align
    // briefly, then drift. Signed phase wraps to half a global beat.
    const double phaseStart = std::remainder(region.offset - offset, period);
    const double phaseEnd = std::remainder(
        region.offset + region.points.back().beat * region.period - offset, period);
    std::ostringstream message;
    message << std::fixed << std::setprecision(4)
            << "beat-analysis-region source=" << source << " region=" << index
            << " start_seconds=" << region.points.front().time
            << " end_seconds=" << region.points.back().time
            << " bpm=" << 60 / region.period << " beats=" << region.points.size()
            << " candidate_bpm=" << 60 / period
            << " period_delta_ms=" << (region.period - period) * 1000
            << " allowed_period_delta_ms=" << periodLimit * 1000
            << " phase_start_ms=" << phaseStart * 1000
            << " phase_end_ms=" << phaseEnd * 1000
            << " phase_rejected_beats=" << phaseRejected
            << " matched_beats=" << matched
            << " aligned_beats=" << (phase == 0 ? matched : 0)
            << " half_beat_matches=" << (phase == 0.5 ? matched : 0)
            << " phase_group=" << (phase == 0.5 ? "half-beat" : "aligned")
            << " tempo_compatible=" << (tempoCompatible ? "true" : "false")
            << " disagreement=" << disagreement;
    std::fprintf(stderr, "%s\n", message.str().c_str());
}

bool validGridPeriod(double period) {
    return period >= 60 / maximumGridBpm && period <= 60 / minimumGridBpm;
}

// Fit consecutive, acoustically supported tracker beats, not an arbitrary grid
// through all the tracker's predictions (which also exist for white noise).
void appendRegions(const std::vector<Point>& points, std::vector<Region>& regions, Diagnostics& diagnostic) {
    std::size_t begin = 0;
    while (begin + minimumBeats <= points.size()) {
        Fit fit;
        std::size_t end = begin;
        for (; end < begin + minimumBeats; ++end) {
            if (end > begin && points[end].beat != points[end - 1].beat + 1) break;
            fit.add(points[end].beat - points[begin].beat, points[end].time - points[begin].time);
        }
        if (end != begin + minimumBeats) { ++diagnostic.gaps; ++begin; continue; }
        double period = fit.period(), offset = fit.offset();
        bool stable = validGridPeriod(period);
        for (auto i = begin; stable && i < end; ++i)
            stable = std::abs(points[i].time - points[begin].time - offset -
                              (points[i].beat - points[begin].beat) * period) <= tolerance;
        if (!stable) { ++diagnostic.unstable; ++begin; continue; }
        for (; end < points.size(); ++end) {
            if (points[end].beat != points[end - 1].beat + 1 ||
                std::abs(points[end].time - points[begin].time - offset -
                         (points[end].beat - points[begin].beat) * period) > tolerance) break;
            auto extended = fit;
            extended.add(points[end].beat - points[begin].beat, points[end].time - points[begin].time);
            const double nextPeriod = extended.period(), nextOffset = extended.offset();
            // Bounding the change at both ends bounds the change everywhere in
            // this region without a quadratic rescan for every added beat.
            if (std::abs(nextOffset - offset) +
                std::abs(nextPeriod - period) * (points[end].beat - points[begin].beat) > tolerance / 2) break;
            fit = extended; period = nextPeriod; offset = nextOffset;
        }
        Region region;
        region.period = period;
        region.offset = points[begin].time + offset;
        region.points.reserve(end - begin);
        for (auto i = begin; i < end; ++i)
            region.points.push_back({points[i].beat - points[begin].beat, points[i].time});
        regions.push_back(std::move(region));
        begin = end;
    }
}

// A two-step backbeat can look like a perfectly stable half-time pulse. Look
// between those pulses for the alternating straight/displaced kick pattern:
// [backbeat, hat, hat, kick, backbeat, hat, kick, hat], or its bar rotation.
// Uniform eighth/sixteenth notes are not evidence for choosing double time.
// This is a rhythmic preference, not a genre classifier: identical audio can
// legitimately be counted in either octave.
bool twoStepDoubleTime(const std::vector<double>& novelty, const std::vector<Region>& regions,
                       double period, double offset, const std::atomic<bool>& cancel) {
    if (period < 60.0 / 100 || period > 60.0 / 70) return false;
    std::size_t bars = 0, supported = 0;
    auto onset = [&](double time) {
        // Invert the novelty-frame centroid correction used by supported beats.
        const auto center = static_cast<long long>(std::llround(
            (time - (window / 2.0 - hop / 2.0) / analysisRate) / step - 2.0));
        double peak = 0;
        for (int delta = -2; delta <= 2; ++delta) {
            const auto index = center + delta;
            if (index >= 0 && static_cast<std::size_t>(index) < novelty.size())
                peak = std::max(peak, novelty[static_cast<std::size_t>(index)]);
        }
        return peak;
    };
    for (const auto& region : regions) {
        if (cancel.load(std::memory_order_relaxed)) return false;
        if (std::abs(region.period - period) > tolerance * 2 / region.points.size()) continue;
        const double phase = regionPhase(region, period, offset);
        const double start = offset + (std::ceil((region.points.front().time - offset) / period - phase)
                                       + phase) * period;
        std::array<std::size_t, 2> patterns{};
        std::size_t count = 0;
        for (double time = start; time + 2 * period <= region.points.back().time; time += 2 * period) {
            if (cancel.load(std::memory_order_relaxed)) return false;
            std::array<double, 8> energy{};
            for (std::size_t i = 0; i < energy.size(); ++i)
                energy[i] = onset(time + i * period / 4);
            for (int rotation = 0; rotation < 2; ++rotation) {
                auto at = [&](int index) { return energy[static_cast<std::size_t>((index + rotation * 4) % 8)]; };
                const double background = std::max({at(1), at(2), at(5), at(7)});
                const double backbeat = std::min(at(0), at(4));
                const double kicks = std::min(at(3), at(6));
                if (backbeat > background * 1.5 && kicks > background * 1.5 &&
                    kicks > backbeat * 0.2)
                    ++patterns[static_cast<std::size_t>(rotation)];
            }
            ++count;
        }
        bars += count;
        supported += std::max(patterns[0], patterns[1]);
    }
    return supported >= 8 && supported >= bars * 0.6;
}

BeatAnalysis fitGrid(const std::vector<double>& novelty, const std::atomic<bool>& cancel,
                     Diagnostics& diagnostic, const std::string& source,
                     std::optional<double> bpmHint, double trackerTempo) {
    std::vector<Region> regions;
    for (std::size_t start = 0; start < novelty.size(); start += trackerWindow - trackerOverlap) {
        if (cancel.load(std::memory_order_relaxed)) return {};
        const auto end = std::min(start + trackerWindow, novelty.size());
        if (end - start < 768) break; // QM needs at least two tempo-analysis frames.
        ++diagnostic.windows;
        const auto peak = *std::max_element(novelty.begin() + start, novelty.begin() + end);
        if (peak < 1e-4) { ++diagnostic.silentWindows; continue; }
        std::vector<double> df(novelty.begin() + start, novelty.begin() + end);
        // Unit scaling makes support tests independent of the recording's gain.
        for (auto& value : df) value /= peak;
        std::vector<double> periods(df.size(), 0), tempi, beats;
        TempoTrackV2 tracker(analysisRate, hop);
        tracker.calculateBeatPeriod(df, periods, tempi, trackerTempo, false);
        if (cancel.load(std::memory_order_relaxed)) return {};
        if (std::any_of(periods.begin(), periods.end(), [](double p) { return p < 1 || !std::isfinite(p); })) {
            ++diagnostic.invalidWindows;
            continue;
        }
        tracker.calculateBeats(df, periods, beats);
        if (cancel.load(std::memory_order_relaxed)) return {};
        diagnostic.predicted += beats.size();
        std::vector<Point> supported;
        supported.reserve(beats.size());
        for (std::size_t b = 0; b < beats.size(); ++b) {
            const int center = static_cast<int>(beats[b]);
            // Discard the tracker's warmup/tail, except at the file boundaries.
            if ((start != 0 && center < 256) ||
                (end != novelty.size() && center >= static_cast<int>(df.size()) - 256) ||
                center < 4 || center + 4 >= static_cast<int>(df.size())) {
                ++diagnostic.boundary;
                continue;
            }
            double background = 0;
            int backgroundCount = 0;
            for (int i = std::max(0, center - 16); i <= std::min(static_cast<int>(df.size()) - 1, center + 16); ++i) {
                if (std::abs(i - center) <= 3) continue;
                background += df[static_cast<std::size_t>(i)]; ++backgroundCount;
            }
            background /= std::max(1, backgroundCount);
            double localPeak = 0, weight = 0, moment = 0;
            for (int i = center - 3; i <= center + 3; ++i) {
                const double value = df[static_cast<std::size_t>(i)];
                localPeak = std::max(localPeak, value);
                const double excess = std::max(0.0, value - background);
                weight += excess; moment += excess * i;
            }
            if (localPeak < 0.02 || localPeak <= background * 2.0 || weight <= 0) {
                ++diagnostic.weak;
                continue;
            }
            // Each retained DF index refers to original frame index +2. Windows
            // start at frame*hop; their centers are window/2 later. Complex
            // spectral difference compares successive windows, so its burst's
            // centroid has another half-hop delay, removed here. No source-rate
            // dependent magic offset, and no first-two-frame phase loss.
            const double time = (static_cast<double>(start) + moment / weight + 2.0) * step +
                                (window / 2.0 - hop / 2.0) / analysisRate;
            supported.push_back({static_cast<double>(b), time});
        }
        diagnostic.supported += supported.size();
        appendRegions(supported, regions, diagnostic);
        if (end == novelty.size()) break;
    }
    diagnostic.regions = regions.size();
    if (cancel.load(std::memory_order_relaxed)) return {};
    if (regions.empty()) { diagnostic.reason = "no-stable-regions"; return {}; }
    const auto anchor = std::max_element(regions.begin(), regions.end(),
        [](const Region& a, const Region& b) { return a.span() < b.span(); });
    double period = anchor->period, offset = anchor->offset;
    const double origin = offset;
    // Keep the longest region's phase as the anchor. Opposite-phase regions
    // contribute half-integer beat coordinates, never an averaged quarter-beat
    // offset or a doubled tempo. Confidence then measures agreement with this
    // two-phase interpretation, not certainty that the anchor is the kick.
    // Centered regression avoids cancellation in hour-long files.
    for (int pass = 0; pass < 3; ++pass) {
        Fit fit;
        for (const auto& region : regions) {
            if (cancel.load(std::memory_order_relaxed)) return {};
            if (std::abs(region.period - period) > tolerance * 2 / region.points.size()) continue;
            const double phase = regionPhase(region, period, offset);
            for (const auto& point : region.points) {
                const double beat = std::round((point.time - offset) / period - phase) + phase;
                if (std::abs(point.time - offset - beat * period) <= tolerance)
                    fit.add(beat, point.time - origin);
            }
        }
        if (fit.count < minimumBeats) {
            diagnostic.reason = "insufficient-fit-beats";
            return {};
        }
        period = fit.period(); offset = origin + fit.offset();
    }
    double squaredError = 0;
    std::size_t matched = 0, total = 0, regionIndex = 0;
    for (const auto& region : regions) {
        std::size_t regionMatched = 0, phaseRejected = 0;
        const bool tempoCompatible = std::abs(region.period - period) <= tolerance * 2 / region.points.size();
        const double phase = regionPhase(region, period, offset);
        for (const auto& point : region.points) {
            ++total;
            const double directError = std::abs(std::remainder(point.time - offset, period));
            const double error = std::abs(std::remainder(point.time - offset - phase * period, period));
            if (directError > tolerance) ++phaseRejected;
            if (error <= tolerance && tempoCompatible) {
                ++matched; ++regionMatched; squaredError += error * error;
                if (phase == 0.5) ++diagnostic.halfBeatMatched;
            }
        }
        logRegion(region, ++regionIndex, period, offset, phaseRejected, regionMatched, phase, source);
    }
    diagnostic.matched = matched;
    diagnostic.total = total;
    diagnostic.coverage = total ? static_cast<double>(matched) / total : 0;
    if (matched) diagnostic.rms = std::sqrt(squaredError / matched);
    if (std::isfinite(period) && period > 0) diagnostic.bpm = 60 / period;
    if (matched < minimumBeats) { diagnostic.reason = "insufficient-matched-beats"; return {}; }
    if (matched < total * 0.6) { diagnostic.reason = "coverage-below-0.60"; return {}; }
    if (!std::isfinite(period)) { diagnostic.reason = "invalid-period"; return {}; }
    if (!validGridPeriod(period)) {
        diagnostic.reason = "tempo-outside-60-200";
        return {};
    }
    const double coverage = static_cast<double>(matched) / total;
    const double regularity = std::max(0.0, 1.0 - std::sqrt(squaredError / matched) / tolerance);
    const double confidence = coverage * regularity;
    diagnostic.confidence = confidence;
    if (confidence < minimumGridConfidence) { diagnostic.reason = "confidence-below-0.65"; return {}; }
    if (bpmHint) {
        // Keep the acoustically fitted tempo, choosing only its octave. The
        // prior guides QM too, but never substitutes the requested BPM for a fit.
        double selected = period;
        double distance = std::abs(std::log2((60 / period) / *bpmHint));
        for (const double candidate : {period * 0.5, period * 2}) {
            if (!validGridPeriod(candidate)) continue;
            const double nextDistance = std::abs(std::log2((60 / candidate) / *bpmHint));
            if (nextDistance < distance) {
                selected = candidate;
                distance = nextDistance;
            }
        }
        period = selected;
    } else {
        diagnostic.twoStep = twoStepDoubleTime(novelty, regions, period, offset, cancel);
        if (diagnostic.twoStep) period *= 0.5;
    }
    if (cancel.load(std::memory_order_relaxed)) return {};
    diagnostic.reason = "accepted";
    return {60 / period, std::fmod(std::fmod(offset, period) + period, period), confidence};
}

class PhraseOnsetProbe {
    // The grid tells us which beat to look at. The source waveform tells us
    // where its attack begins, independently of the spectral novelty peak.
    static constexpr int search = 45, before = 12, after = 8;
    static constexpr int bins = before + 2 * search + after + 1;
    juce::AudioFormatReader& reader;
    const int stride;
    juce::AudioBuffer<float> audio;

public:
    explicit PhraseOnsetProbe(juce::AudioFormatReader& reader)
        : reader(reader), stride(static_cast<int>(std::lround(reader.sampleRate / 1000))) {}

    std::optional<double> operator()(double beat) {
        const int frames = bins * stride;
        if (audio.getNumSamples() == 0) audio.setSize(static_cast<int>(reader.numChannels), frames);
        const auto first = std::llround(std::max(0.0, beat) * reader.sampleRate) - (search + before) * stride;
        const auto pad = static_cast<int>(std::max(0LL, -first));
        if (pad) audio.clear(0, pad);
        if (!reader.read(&audio, pad, frames - pad, std::max(0LL, first), true, true)) return std::nullopt;

        // Millisecond power bins retain the leading edge and include both
        // channels without cancelling an out-of-phase transient.
        std::array<double, bins + 1> power{};
        for (int bin = 0; bin < bins; ++bin) {
            double energy = 0;
            for (int ch = 0; ch < audio.getNumChannels(); ++ch) {
                const auto* samples = audio.getReadPointer(ch, bin * stride);
                for (int i = 0; i < stride; ++i) energy += static_cast<double>(samples[i]) * samples[i];
            }
            power[bin + 1] = power[bin] + energy / stride;
        }

        int rise = -1;
        double background = 0, contrast = 0;
        for (int bin = before; bin <= before + 2 * search; ++bin) {
            const double prior = (power[bin] - power[bin - before]) / before;
            const double increase = (power[bin + after] - power[bin]) / after - prior;
            if (increase > std::max({contrast, prior * 0.4, 1e-8})) {
                rise = bin;
                background = prior;
                contrast = increase;
            }
        }
        if (rise < 0) return std::nullopt;
        const double edge = background + contrast * 0.04;
        const auto above = [&](int bin) { return power[bin + 1] - power[bin] > edge; };
        const int right = rise + after;
        const int left = rise - before;
        while (rise < right && !above(rise)) ++rise;
        while (rise > left && above(rise - 1)) --rise;
        return std::max(0LL, first + rise * stride) / reader.sampleRate;
    }
};

constexpr int phraseBeats = 32;

std::optional<long long> bassPhraseAnchor(const BeatAnalysis& grid, const std::vector<double>& bass,
                                         const std::atomic<bool>& cancel) {
    constexpr int contextBeats = 4;
    const double period = 60 / grid.bpm;
    if (bass.size() < 2) return std::nullopt;
    const double last = static_cast<double>(bass.size() - 1);
    const double floor = std::max(1e-10, bass.back() / last * 0.25);
    const auto energyAt = [&](double position) {
        const auto frame = std::clamp(position / step, 0.0, last);
        const auto index = static_cast<std::size_t>(frame);
        if (index == bass.size() - 1) return bass.back();
        return bass[index] + (frame - index) * (bass[index + 1] - bass[index]);
    };
    std::array<int, phraseBeats> votes{};
    std::array<long long, phraseBeats> first{};
    for (long long beat = contextBeats;; ++beat) {
        if (cancel.load(std::memory_order_relaxed)) return std::nullopt;
        const auto time = grid.offset + beat * period;
        const auto span = contextBeats * period;
        if (time + span >= last * step) break;
        const auto center = energyAt(time);
        const auto before = (center - energyAt(time - span)) / (span / step);
        const auto after = (energyAt(time + span) - center) / (span / step);
        if (after < std::max(floor, before * 6)) continue;
        const auto previous = center - energyAt(time - period);
        const auto current = energyAt(time + period) - center;
        // A sustained increase is evidence for a new section; a single hit
        // or a rise somewhere inside the lookahead window isn't enough.
        if (current < std::max(previous * 2, after * (period / step) * 0.25)) continue;
        const auto phase = static_cast<std::size_t>(beat % phraseBeats);
        if (votes[phase]++ == 0) first[phase] = beat;
    }
    const auto winner = std::max_element(votes.begin(), votes.end());
    if (*winner < 3) return std::nullopt;
    // Only override the rhythm-entry count when several independent
    // transitions agree on a phrase phase rather than competing for it.
    for (auto vote = votes.begin(); vote != votes.end(); ++vote)
        if (vote != winner && *vote * 2 >= *winner) return std::nullopt;
    return first[static_cast<std::size_t>(winner - votes.begin())];
}

std::vector<double> findPhraseStarts(juce::AudioFormatReader& reader, const BeatAnalysis& grid,
                                     const std::vector<double>& novelty, const std::array<double, 2>& prefix,
                                     const std::vector<double>& bass,
                                     const std::atomic<bool>& cancel) {
    constexpr int attacksToStart = 3, beatsToBreak = 4, maxLeadBeats = 3;
    constexpr double firstFrameTime = (window / 2.0 - hop / 2.0) / analysisRate;
    const double duration = reader.lengthInSamples / reader.sampleRate;
    const double period = 60 / grid.bpm;
    const double minimumPeak = std::max(1e-4, 2 * std::accumulate(novelty.begin(), novelty.end(), 0.0) /
                                                novelty.size());
    const double quietPeak = std::max(1e-4, minimumPeak * 0.1);
    const auto at = [&](long long frame) {
        if (frame < 0) return frame >= -2 ? prefix[static_cast<std::size_t>(frame + 2)] : 0.0;
        return static_cast<std::size_t>(frame) < novelty.size() ? novelty[static_cast<std::size_t>(frame)] : 0.0;
    };
    const auto timeAt = [&](long long beat) { return grid.offset + beat * period; };
    PhraseOnsetProbe onset(reader);
    std::vector<double> starts;
    if (const auto anchor = bassPhraseAnchor(grid, bass, cancel)) {
        for (auto beat = *anchor; timeAt(beat) < duration; beat += phraseBeats) {
            if (cancel.load(std::memory_order_relaxed)) return {};
            const auto time = timeAt(beat);
            // A confirmed arrangement can start with a swell or a rest
            // rather than a sharp kick. Keep that downbeat on the grid.
            starts.push_back(onset(time).value_or(time));
        }
        return starts;
    }
    int attacks = 0, missed = 0, lead = 0;
    long long firstBeat = 0, earliest = 0, nextPhrase = 0;
    // A fitted beat slightly before zero represents a file that starts on it.
    for (long long beat = grid.offset >= period - tolerance ? -1 : 0;; ++beat) {
        if (cancel.load(std::memory_order_relaxed)) return {};
        const double time = timeAt(beat);
        if (time >= duration) break;
        const auto center = std::llround((time - firstFrameTime) / step) - 2;
        double peak = 0, background = 0;
        for (int delta = -12; delta <= 12; ++delta) {
            if (std::abs(delta) <= 3) peak = std::max(peak, at(center + delta));
            else background += at(center + delta);
        }
        const bool quietAttack = peak >= quietPeak && peak > 2 * (background / 18);
        const bool confirmed = attacks == attacksToStart;
        if (!(quietAttack && (confirmed || peak >= minimumPeak))) {
            lead = quietAttack ? std::min(maxLeadBeats, lead + 1) : 0;
            if (attacks && ++missed >= (confirmed ? beatsToBreak : 2)) attacks = 0;
            continue;
        }
        missed = 0;
        if (attacks == 0) {
            firstBeat = beat;
            earliest = beat - lead;
        }
        lead = 0;
        if (!confirmed) {
            if (++attacks != attacksToStart) continue;
            // Confirm the pulse with strong hits, then recover the contiguous
            // quieter lead-in. Anchor the phrase count at the recovered hit.
            for (auto candidate = earliest; candidate <= beat; ++candidate) {
                if (cancel.load(std::memory_order_relaxed)) return {};
                if (const auto cue = onset(timeAt(candidate))) {
                    starts.push_back(*cue);
                    firstBeat = candidate;
                    break;
                }
            }
            nextPhrase = firstBeat + phraseBeats;
        } else if (beat >= nextPhrase) {
            // A missing downbeat leaves no cue, but doesn't shift the count.
            if (const auto cue = onset(timeAt(nextPhrase))) starts.push_back(*cue);
            nextPhrase += phraseBeats;
        }
    }
    return starts;
}

template<class Checkpoint>
bool scanNovelty(juce::AudioFormatReader& reader, juce::int64 first, juce::int64 end,
                 Checkpoint checkpoint, std::vector<double>& novelty, std::vector<double>* colour,
                 std::array<double, 2>* prefix = nullptr, std::vector<double>* bass = nullptr) {
    DFConfig config{hop, window, DF_COMPLEXSD, 3, false, -1, -1};
    DetectionFunction detector(config);
    juce::AudioBuffer<float> audio(2, decodeSize);
    std::array<double, window> samples{};
    int buffered = 0, zeroWindows = 0;
    std::size_t frameIndex = 0;
    const auto expected = std::ceil((end - first) / reader.sampleRate / step);
    if (expected < static_cast<double>(novelty.max_size())) novelty.reserve(static_cast<std::size_t>(expected));
    if (colour) colour->reserve(novelty.capacity());
    if (bass) {
        bass->reserve(novelty.capacity() + 1);
        bass->push_back(0);
    }
    const double dcRate = 1 - std::exp(-2 * juce::MathConstants<double>::pi * 25 / analysisRate);
    const double bassRate = 1 - std::exp(-2 * juce::MathConstants<double>::pi * 110 / analysisRate);
    double dc = 0, low = 0, band = 0, bassPower = 0;
    int bassSamples = 0;
    auto appendSample = [&](double sample) {
        if (bass) {
            dc += dcRate * (sample - dc);
            low += bassRate * (sample - dc - low);
            band += bassRate * (low - band);
            bassPower += band * band;
            if (++bassSamples == hop) {
                bass->push_back(bass->back() + bassPower / hop);
                bassPower = 0;
                bassSamples = 0;
            }
        }
        samples[static_cast<std::size_t>(buffered++)] = sample;
        if (buffered != window) return;
        const bool silent = std::all_of(samples.begin(), samples.end(), [](double x) { return x == 0; });
        zeroWindows = silent ? std::min(3, zeroWindows + 1) : 0;
        // Two zero windows flush complex-spectrum history. Thereafter an exact
        // zero DF is equivalent to running the FFT, important for sparse WAVs.
        const double value = zeroWindows <= 2 ? detector.processTimeDomain(samples.data()) : 0;
        if (frameIndex < 2) {
            if (prefix) (*prefix)[frameIndex] = value;
        } else {
            novelty.push_back(value);
            if (colour) {
                double energy = 0, high = 0;
                for (int i = hop; i < window; ++i) {
                    const double sample = samples[i], diff = sample - samples[i - 1];
                    energy += sample * sample;
                    high += diff * diff;
                }
                colour->push_back(std::sqrt(high / std::max(energy, 1e-12)));
            }
        }
        std::copy(samples.begin() + hop, samples.end(), samples.begin());
        ++frameIndex;
        buffered = window - hop;
    };
    // Area resampling integrates source samples into fixed-rate analysis bins.
    // It keeps just one accumulator, preserves timing at every source rate, and
    // suppresses high-rate aliasing without touching the playback reader/ring.
    const double ratio = reader.sampleRate / analysisRate;
    double remaining = ratio, accumulator = 0;
    for (auto start = first; start < end; start += decodeSize) {
        if (!checkpoint()) return false;
        const int count = static_cast<int>(std::min<juce::int64>(decodeSize, end - start));
        if (!reader.read(&audio, 0, count, start, true, true))
            throw std::runtime_error("Failed reading deck onset analysis");
        const float* left = audio.getReadPointer(0);
        const float* right = reader.numChannels > 1 ? audio.getReadPointer(1) : left;
        for (int i = 0; i < count; ++i) {
            const double value = (static_cast<double>(left[i]) + right[i]) * 0.5;
            double available = 1;
            while (available > 1e-10) {
                const double take = std::min(remaining, available);
                accumulator += value * take;
                remaining -= take; available -= take;
                if (remaining <= 1e-10) {
                    appendSample(accumulator / ratio);
                    accumulator = 0; remaining = ratio;
                }
            }
        }
    }
    if (remaining < ratio) appendSample(accumulator / ratio);
    // Flush one final partial analysis window, not extra source audio.
    if (buffered > window - hop) {
        const int padding = window - buffered;
        for (int i = 0; i < padding; ++i) appendSample(0);
    }
    return true;
}
} // namespace

BeatAnalysis analyzeBeats(juce::AudioFormatReader& reader, const std::atomic<bool>& cancel,
                          const std::string& path, std::optional<double> bpmHint) {
    const auto source = juce::JSON::toString(juce::var(juce::String(path)), true).toStdString();
    Diagnostics diagnostic;
    std::vector<double> novelty, bass;
    std::array<double, 2> prefix{};
    try {
        if (!scanNovelty(reader, 0, reader.lengthInSamples,
                         [&] { return !cancel.load(std::memory_order_relaxed); }, novelty, nullptr, &prefix, &bass)) {
            diagnostic.log(source);
            return {};
        }
    } catch (...) {
        diagnostic.reason = "read-error";
        diagnostic.log(source);
        throw;
    }
    auto result = fitGrid(novelty, cancel, diagnostic, source, bpmHint, bpmHint.value_or(120.0));
    if (bpmHint && *bpmHint != 120 && result.bpm == 0 && !cancel.load(std::memory_order_relaxed)) {
        // A fast prior can predict unsupported subdivisions of a sparse pulse.
        // Recover the ordinary stable fit before applying the same explicit
        // octave preference; reuse decoded novelty and keep cancellation bounded.
        diagnostic.log(source);
        diagnostic = {};
        result = fitGrid(novelty, cancel, diagnostic, source, bpmHint, 120.0);
    }
    diagnostic.log(source);
    if (result.bpm > 0) {
        auto starts = findPhraseStarts(reader, result, novelty, prefix, bass, cancel);
        if (cancel.load(std::memory_order_relaxed)) return {};
        if (!starts.empty()) result.phraseStarts = std::make_shared<const std::vector<double>>(std::move(starts));
    }
    return result;
}
std::array<std::int64_t, deckSliceCount> analyzeLoopSlices(
    juce::AudioFormatReader& reader, std::int64_t first, std::int64_t end,
    double bpm, const std::function<bool()>& checkpoint) {
    std::array<std::int64_t, deckSliceCount> cuts;
    cuts.fill(-1);
    if (first >= end) return cuts;
    cuts[0] = first;
    // Give the detector history before the loop so its start isn't treated
    // as a second attack. Ignore all detected attacks outside the phrase.
    const auto scanStart = std::max<std::int64_t>(0, first - static_cast<std::int64_t>(0.05 * reader.sampleRate));
    std::vector<double> novelty, colour;
    if (!scanNovelty(reader, scanStart, end, checkpoint, novelty, &colour) || novelty.size() < 3)
        return cuts;
    struct Attack { std::int64_t frame; double strength, colour; };
    std::vector<Attack> attacks;
    const auto minGap = static_cast<std::int64_t>(reader.sampleRate * std::clamp(60 / bpm / 8, 0.025, 0.075));
    const auto peak = *std::max_element(novelty.begin(), novelty.end());
    for (std::size_t i = 1; i + 1 < novelty.size(); ++i) {
        const auto value = novelty[i];
        if (value <= 0 || value < peak * 0.06 || value <= novelty[i - 1] || value < novelty[i + 1]) continue;
        auto rise = i;
        while (rise > 0 && i - rise < 2 && novelty[rise - 1] > value * 0.12 &&
               novelty[rise - 1] < novelty[rise]) --rise;
        // Start at the leading edge of the onset analysis window.
        const auto frame = scanStart + static_cast<std::int64_t>((rise + 2) * step * reader.sampleRate);
        if (frame - first < minGap || end - frame < minGap) continue;
        attacks.push_back({frame, std::sqrt(value / peak), colour[i]});
    }
    std::array<double, deckSliceCount> chosenColours{};
    int count = 1;
    while (count < deckSliceCount) {
        const Attack* best = nullptr;
        double bestScore = 0;
        for (const auto& attack : attacks) {
            auto distance = attack.frame - first;
            double contrast = 1;
            for (int i = 1; i < count; ++i) {
                distance = std::min(distance, static_cast<std::int64_t>(std::abs(attack.frame - cuts[i])));
                contrast = std::min(contrast, std::abs(attack.colour - chosenColours[i]));
            }
            if (distance < minGap) continue;
            const auto spread = std::min(1.0, distance / std::max(1.0, (end - first) / 6.0));
            const auto score = attack.strength * (0.5 + 0.5 * spread) * (1 + 0.4 * contrast);
            if (score > bestScore) { bestScore = score; best = &attack; }
        }
        if (!best) break;
        cuts[count] = best->frame;
        chosenColours[count++] = best->colour;
    }
    std::sort(cuts.begin(), cuts.begin() + count);
    return cuts;
}
} // namespace vcpi
