#include "deck.hpp"
#include <algorithm>
#include <chrono>
#include <cmath>
#include <cstdlib>
#include <cinttypes>
#include <cstdio>
#include <filesystem>
#include <future>
#include <limits>
#include <stdexcept>
#include <string_view>
#include <unordered_map>
#include <unordered_set>

namespace vcpi {
namespace {
constexpr double minimumSyncSpeed = 0.5, maximumSyncSpeed = 2.0;
constexpr double clockSnapThreshold = 0.08; // Beats; routine clock correction stays continuous.
constexpr int waveformOverviewBins = 96, waveformDetailBinsPerSecond = 32;
constexpr int waveformBinBytes = 3;
constexpr double cueWaveformSeconds = 8;
bool phaseSnapEnabled() noexcept {
    const auto* setting = std::getenv("VCPI_DECK_PHASE_SNAP");
    return setting == nullptr || std::string_view(setting) != "0";
}
double monotonicSeconds() noexcept {
    return std::chrono::duration<double>(std::chrono::steady_clock::now().time_since_epoch()).count();
}
double number(const juce::var& object, const char* key, double fallback) {
    return object.hasProperty(key) ? static_cast<double>(object[key]) : fallback;
}
bool validSyncSpeed(double speed) noexcept {
    return speed >= minimumSyncSpeed && speed <= maximumSyncSpeed;
}
double loopPhasePeriod(double bars) noexcept {
    return bars > 0 && bars < 0.25 ? 4 * bars : 1.0;
}
bool validLoopBars(double bars) noexcept {
    return bars == 1.0 / 32 || bars == 1.0 / 16 || bars == 0.125 || bars == 0.25 || bars == 0.5 ||
           bars == 1 || bars == 2 || bars == 4 || bars == 8 || bars == 16 || bars == 32;
}
DeckLoopState parseLoop(const juce::var& object) {
    DeckLoopState loop;
    auto numeric = [](const juce::var& value) { return value.isInt() || value.isInt64() || value.isDouble(); };
    if (object.hasProperty("loop_bars")) {
        const auto bars = object["loop_bars"];
        if (!numeric(bars) || !validLoopBars(static_cast<double>(bars)))
            throw std::invalid_argument("Invalid deck loop_bars");
        loop.bars = static_cast<double>(bars);
    }
    if (object.hasProperty("loop_state")) {
        const auto state = object["loop_state"].toString();
        while (loop.state < loopExiting && state != loopStates[loop.state])
            loop.state = static_cast<LoopState>(loop.state + 1);
        if (state != loopStates[loop.state]) throw std::invalid_argument("Invalid deck loop_state");
    }
    if (loop.state >= looping) {
        const auto active = object["active_loop_bars"], start = object["loop_start"];
        if (!numeric(active) || !validLoopBars(static_cast<double>(active)) || !numeric(start) ||
            !std::isfinite(static_cast<double>(start)) || static_cast<double>(start) < 0)
            throw std::invalid_argument("Active deck loop requires loop_start and active_loop_bars");
        loop.start = static_cast<double>(start);
        loop.activeBars = static_cast<double>(active);
    }
    return loop;
}
DeckSongState songState(const juce::var& object) {
    DeckSongState state;
    state.cue = number(object, "cue", 0);
    state.position = number(object, "position", state.cue);
    state.pitch = number(object, "pitch", 0);
    if (object.hasProperty("pitch_base")) {
        const auto base = object["pitch_base"];
        if (!(base.isDouble() || base.isInt() || base.isInt64()) || !validSyncSpeed(static_cast<double>(base)))
            throw std::invalid_argument("Deck pitch_base must be a number in [0.5, 2]");
        state.pitchBase = static_cast<double>(base);
    }
    if (object.hasProperty("grid_octave")) {
        const auto octave = object["grid_octave"];
        if (!(octave.isInt() || octave.isInt64()) || static_cast<double>(octave) < -1 ||
            static_cast<double>(octave) > 1)
            throw std::invalid_argument("Deck grid_octave must be -1, 0, or 1");
        state.gridOctave = static_cast<int>(octave);
    }
    state.phaseOffset = number(object, "phase_offset", 0);
    state.sync = number(object, "sync", 1) != 0;
    state.play = number(object, "play", 0) != 0;
    if (object.hasProperty("loop")) {
        if (!object["loop"].isObject()) throw std::invalid_argument("Deck song loop must be an object");
        state.loop = parseLoop(object["loop"]);
    }
    if (!std::isfinite(state.phaseOffset) || state.phaseOffset < -0.5 || state.phaseOffset > 0.5)
        throw std::invalid_argument("Deck phase_offset must be finite and in [-0.5, 0.5]");
    if (!std::isfinite(state.position) || state.position < 0 ||
        !std::isfinite(state.cue) || state.cue < 0 ||
        !std::isfinite(state.pitch) || state.pitch < -16 || state.pitch > 16)
        throw std::invalid_argument("Invalid deck song position, cue or pitch");
    if (object.hasProperty("cue_set") && !object["cue_set"].isBool())
        throw std::invalid_argument("Deck cue_set must be a boolean");
    if (state.cue == 0 && !static_cast<bool>(object["cue_set"])) state.cue = unsetCue;
    return state;
}
}
DeckSongState Deck::SongMemory::load() const noexcept {
    return {position.load(std::memory_order_acquire), cue.load(std::memory_order_acquire),
            pitch.load(std::memory_order_acquire), phaseOffset.load(std::memory_order_acquire),
            sync.load(std::memory_order_acquire), play.load(std::memory_order_acquire),
            {loop.load(std::memory_order_acquire), loopBars.load(std::memory_order_acquire),
             activeLoopBars.load(std::memory_order_acquire), loopStart.load(std::memory_order_acquire)},
            pitchBase.load(std::memory_order_acquire), gridOctave.load(std::memory_order_acquire)};
}
void Deck::SongMemory::store(const DeckSongState& state) noexcept {
    position.store(state.position, std::memory_order_release);
    cue.store(state.cue, std::memory_order_release);
    pitch.store(state.pitch, std::memory_order_release);
    pitchBase.store(state.pitchBase, std::memory_order_release);
    gridOctave.store(state.gridOctave, std::memory_order_release);
    phaseOffset.store(state.phaseOffset, std::memory_order_release);
    sync.store(state.sync, std::memory_order_release);
    play.store(state.play, std::memory_order_release);
    loop.store(state.loop.state, std::memory_order_release);
    loopBars.store(state.loop.bars, std::memory_order_release);
    activeLoopBars.store(state.loop.activeBars, std::memory_order_release);
    loopStart.store(state.loop.start, std::memory_order_release);
}
Deck::Catalog Deck::parseCatalog(const juce::var& parsed) {
    Catalog result{parsed["id"].toString().toStdString(), parsed["bank_path"].toString().toStdString(), {}};
    if (parsed.hasProperty("sync_filter")) {
        if (!parsed["sync_filter"].isBool())
            throw std::invalid_argument("Deck sync_filter must be a boolean");
        result.syncFilter = static_cast<bool>(parsed["sync_filter"]);
    }
    if (parsed.hasProperty("analyze_on_load")) {
        if (!parsed["analyze_on_load"].isBool())
            throw std::invalid_argument("Deck analyze_on_load must be a boolean");
        result.analyzeOnLoad = static_cast<bool>(parsed["analyze_on_load"]);
    }
    const auto initialLoop = parseLoop(parsed);
    const auto* entries = parsed["tracks"].getArray();
    if (result.bank.empty() || entries == nullptr || entries->isEmpty())
        throw std::invalid_argument("Deck requires a resolved nonempty playlist catalog");
    result.tracks.reserve(static_cast<std::size_t>(entries->size()));
    std::unordered_set<std::string> ids;
    const auto saved = parsed["song_states"];
    if (!saved.isVoid() && !saved.isObject())
        throw std::invalid_argument("Deck song_states must be an object");
    bool hasSongLoops = false;
    for (const auto& entry : *entries) {
        Track track{entry["id"].toString().toStdString(), entry["path"].toString().toStdString(),
                    entry["title"].toString().toStdString()};
        if (track.id.empty() || !ids.insert(track.id).second ||
            !juce::File::isAbsolutePath(juce::String(track.path)))
            throw std::invalid_argument("Invalid resolved deck track ID or absolute path");
        if (entry.hasProperty("bpm_hint")) {
            const auto& hint = entry["bpm_hint"];
            if (!hint.isDouble() && !hint.isInt() && !hint.isInt64())
                throw std::invalid_argument("Deck bpm_hint must be a finite number in [60, 200]");
            const double bpm = static_cast<double>(hint);
            if (!std::isfinite(bpm) || bpm < 60 || bpm > 200)
                throw std::invalid_argument("Deck bpm_hint must be a finite number in [60, 200]");
            track.bpmHint = bpm;
        }
        if (track.title.empty()) track.title = track.id;
        const juce::Identifier key{juce::String(track.id)};
        if (saved.hasProperty(key)) {
            const auto state = saved[key];
            if (!state.isObject()) throw std::invalid_argument("Deck song state must be an object");
            hasSongLoops |= state.hasProperty("loop");
            track.memory->store(songState(state));
        }
        result.tracks.push_back(std::move(track));
    }
    const auto initial = number(parsed, "initial_track", 1);
    if (!std::isfinite(initial) || initial != std::floor(initial) ||
        initial < 1 || initial > static_cast<double>(result.tracks.size()))
        throw std::invalid_argument("Invalid initial deck selection");
    result.initialTrack = static_cast<int>(initial);
    auto& selected = result.tracks[static_cast<std::size_t>(result.initialTrack - 1)];
    const auto savedSelected = saved[juce::Identifier{juce::String(selected.id)}];
    auto song = savedSelected.isObject() ? selected.memory->load() : songState(parsed);
    if (!hasSongLoops) song.loop = initialLoop;
    selected.memory->store(song);
    return result;
}
Deck::Deck(const std::string& catalog, double rate)
    : outputRate(rate), rampStep(1.0 / std::max(1.0, rate * 0.005)),
      pitchStep(1.0 - std::exp(-1.0 / (rate * 0.020))),
      nudgeStep(1.0 - std::exp(-1.0 / (rate * 0.010))),
      fadeFrames(static_cast<int>(std::round(0.005 * (std::isfinite(rate)
          ? std::clamp(rate, 8000.0, 768000.0) : 8000.0)))),
      fadeStep(1.0f / static_cast<float>(fadeFrames)),
      phaseSnap(phaseSnapEnabled()) {
    if (!std::isfinite(rate) || rate < 8000 || rate > 768000)
        throw std::invalid_argument("Invalid deck output sample rate");
    const auto parsed = juce::JSON::parse(juce::String::fromUTF8(catalog.c_str()));
    auto resolved = parseCatalog(parsed);
    bank = std::move(resolved.bank);
    locator = std::move(resolved.locator);
    tracks = std::move(resolved.tracks);
    syncFilter = resolved.syncFilter;
    playlistGridLoad = resolved.analyzeOnLoad ? GridLoad::analyzeMissing : GridLoad::cached;
    const auto initial = resolved.initialTrack;
    auto initialState = tracks[static_cast<std::size_t>(initial - 1)].memory->load();
    requested = {0, static_cast<int>(initial), initialState.position, restore, initialState};
    formats.registerFormat(new juce::WavAudioFormat(), true);
    formats.registerFormat(new juce::AiffAudioFormat(), false);
    formats.registerFormat(new juce::MP3AudioFormat(), false);
    formats.registerFormat(new juce::FlacAudioFormat(), false);
    // Nothing is published and no thread exists until the first reader and its
    // bounded read-ahead have succeeded. A throwing constructor cannot leak a worker.
    prepareCatalog(streams[0], requested, tracks, syncFilter, playlistGridLoad);
    requested = streams[0].request;
    initialState = requested.song;
    requestedTrack.store(requested.track);
    appliedTrack.store(requested.track);
    setManualPitch(initialState.pitchBase, initialState.pitch);
    syncSpeed = manualSpeed = manualTarget;
    playbackSpeed.store(manualSpeed);
    phaseOffset.store(initialState.phaseOffset);
    syncEnabled.store(initialState.sync);
    playing.store(initialState.play);
    streams[0].state.store(active);
    cursor = streams[0].target;
    cueSeconds.store(std::min(initialState.cue, static_cast<double>(streams[0].length) / streams[0].rate));
    positionSeconds.store(cursor / streams[0].rate);
    durationSeconds.store(static_cast<double>(streams[0].length) / streams[0].rate);
    ended.store(cursor >= streams[0].length);
    if (ended.load()) playing.store(false);
    publishGrid(streams[0]);
    restoreLoop(initialState.loop);
    if (initialState.loop.state != loopExiting) prepareLoop();
    updateSliceLoop();
    worker = std::thread([this] { work(); });
}
Deck::~Deck() {
    stopping.store(true, std::memory_order_release);
    if (worker.joinable()) worker.join();
}
void Deck::reorder(const std::vector<int>& slots) {
    if (slots.size() != tracks.size())
        throw std::invalid_argument("Deck order must contain every playlist slot exactly once");
    const int count = trackCount();
    int i = 0;
    while (i < count && slots[i] == i + 1) ++i;
    if (i == count) return;

    std::vector<int> nextTrackToSlot(count, 0);
    for (int index = 0; index < count; ++index) {
        const int slot = slots[index];
        if (slot < 1 || slot > count)
            throw std::invalid_argument("Deck order contains an out-of-range playlist slot");
        auto& next = nextTrackToSlot[physicalTrack(slot) - 1];
        if (next != 0) throw std::invalid_argument("Deck order contains a duplicate playlist slot");
        next = index + 1;
    }
    slotToTrack.resize(count);
    for (int track = 0; track < count; ++track)
        slotToTrack[nextTrackToSlot[track] - 1] = track + 1;
    trackToSlot.swap(nextTrackToSlot);
}
void Deck::updateCatalog(const std::string& catalog, Ownership& ownership) {
    // Plugin serializes all control readers/writers, but audio keeps consuming
    // the active ring during parsing, cancellation, joining and preparation.
    auto replacement = parseCatalog(juce::JSON::parse(juce::String::fromUTF8(catalog.c_str())));
    std::unordered_map<std::string_view, std::size_t> oldEntries;
    oldEntries.reserve(tracks.size());
    if (replacement.bank == bank)
        for (std::size_t i = 0; i < tracks.size(); ++i) oldEntries.emplace(tracks[i].id, i);
    std::vector<int> remap(tracks.size(), 0);
    for (std::size_t i = 0; i < replacement.tracks.size(); ++i) {
        const auto old = oldEntries.find(replacement.tracks[i].id);
        if (old == oldEntries.end()) continue;
        if (tracks[old->second].path != replacement.tracks[i].path)
            throw std::invalid_argument("A deck entry ID cannot change its audio path");
        remap[old->second] = static_cast<int>(i + 1);
    }
    stopping.store(true, std::memory_order_release);
    if (worker.joinable()) worker.join();
    // The beat cache is worker-owned until the join, unlike immutable IDs/paths.
    for (std::size_t i = 0; i < tracks.size(); ++i) {
        if (remap[i] == 0) continue;
        auto& replacementTrack = replacement.tracks[static_cast<std::size_t>(remap[i] - 1)];
        replacementTrack.memory->store(tracks[i].memory->load());
        if (replacementTrack.bpmHint != tracks[i].bpmHint) continue;
        if (!tracks[i].gridSource ||
            !BeatAnalysisCache(replacementTrack.path, replacementTrack.bpmHint).matches(*tracks[i].gridSource))
            continue;
        replacementTrack.grid = tracks[i].grid;
        replacementTrack.gridSource = tracks[i].gridSource;
        replacementTrack.waveform = tracks[i].waveform;
        if (replacementTrack.grid)
            replacementTrack.analysis->bpm.store(replacementTrack.grid->bpm);
    }
    int oldTrack, newTrack, prepared = -1;
    const auto load = replacement.analyzeOnLoad ? GridLoad::analyzeMissing : GridLoad::cached;
    bool refreshActive = false;
    DeckSongState activeSong;
    std::uint64_t id;
    {
        ControlOwnership lock(ownership);
        retirePending();
        for (int i = 0; i < static_cast<int>(streams.size()); ++i)
            if (i != current && i != seekTail) streams[i].state.store(retired, std::memory_order_release);
        oldTrack = appliedTrack.load(std::memory_order_relaxed);
        newTrack = remap[static_cast<std::size_t>(oldTrack - 1)];
        refreshActive = newTrack != 0 &&
            (tracks[static_cast<std::size_t>(oldTrack - 1)].bpmHint !=
                 replacement.tracks[static_cast<std::size_t>(newTrack - 1)].bpmHint ||
             (replacement.syncFilter &&
              (!syncFilter || !replacement.tracks[static_cast<std::size_t>(newTrack - 1)].grid ||
               streams[current].grid.bpm <= 0)));
        if (refreshActive)
            activeSong = {cursor / streams[current].rate, cueSeconds.load(std::memory_order_relaxed),
                          pitchTarget.load(std::memory_order_relaxed), phaseOffset.load(std::memory_order_relaxed),
                          syncEnabled.load(std::memory_order_relaxed), playing.load(std::memory_order_relaxed),
                          savedLoop(), pitchBase.load(std::memory_order_relaxed),
                          gridOctave.load(std::memory_order_relaxed)};
        id = latestRequest.load(std::memory_order_relaxed) + 1;
        requested = {id, oldTrack, 0, selection};
        requestedTrack.store(oldTrack, std::memory_order_relaxed);
        finishedRequest.store(id, std::memory_order_relaxed);
        latestRequest.store(id, std::memory_order_release);
        streams[current].request.id = id;
        if (newTrack == 0 || refreshActive)
            for (int i = 0; i < static_cast<int>(streams.size()); ++i)
                if (i != current && i != seekTail) { prepared = i; break; }
    }
    { std::lock_guard<std::mutex> lock(errorMutex); lastError.clear(); }
    // No worker remains, and all pending streams are retired. Clearing this
    // flag lets synchronous replacement preparation use ordinary cancellation.
    stopping.store(false, std::memory_order_release);
    try {
        if (prepared >= 0) {
            if (newTrack == 0)
                newTrack = replacement.bank == bank
                    ? std::min(publicSlot(oldTrack), static_cast<int>(replacement.tracks.size()))
                    : replacement.initialTrack;
            streams[prepared].state.store(preparing, std::memory_order_release);
            auto& next = replacement.tracks[static_cast<std::size_t>(newTrack - 1)];
            // Cancelled pending selections cannot mutate inactive memory.
            const auto old = oldEntries.find(next.id);
            auto song = refreshActive ? activeSong : old == oldEntries.end()
                ? next.memory->load() : tracks[old->second].memory->load();
            if (replacement.syncFilter && !refreshActive && replacement.bank == bank) song.play = false;
            // A hint change refreshes analysis, not the song's performance controls.
            const Request wanted{id, newTrack, song.position, refreshActive ? seek : selection, song};
            prepareCatalog(streams[prepared], wanted, replacement.tracks, replacement.syncFilter, load);
            newTrack = streams[prepared].request.track;
        }
        {
            ControlOwnership lock(ownership);
            // Capture using the OLD catalog index before swapping vectors.
            // Nothing above mutates remembered state if preparation fails.
            if (prepared >= 0) rememberSong(phaseOffset.load(std::memory_order_relaxed));
            for (std::size_t i = 0; i < tracks.size(); ++i)
                if (remap[i] != 0)
                    replacement.tracks[static_cast<std::size_t>(remap[i] - 1)].memory.swap(tracks[i].memory);
            bank.swap(replacement.bank);
            locator.swap(replacement.locator);
            tracks.swap(replacement.tracks);
            syncFilter = replacement.syncFilter;
            requested = {id, newTrack, 0, selection};
            requestedTrack.store(newTrack, std::memory_order_release);
            if (prepared >= 0) {
                auto phase = phaseOffset.load(std::memory_order_relaxed);
                commit(prepared, phase, false);
                gain = 0;
            } else {
                appliedTrack.store(newTrack, std::memory_order_release);
                streams[current].request.track = newTrack;
            }
        }
    } catch (...) {
        if (prepared >= 0) streams[prepared].state.store(retired, std::memory_order_release);
        worker = std::thread([this] { work(); });
        throw;
    }
    slotToTrack.clear();
    trackToSlot.clear();
    playlistGridLoad = load;
    nextPlaylistEntry = 0;
    worker = std::thread([this] { work(); });
}
bool Deck::cancelled(std::uint64_t id) const noexcept {
    return stopping.load(std::memory_order_acquire) || latestRequest.load(std::memory_order_acquire) != id;
}
bool Deck::request(int track, double seconds, Mode mode) {
    std::lock_guard<std::mutex> lock(controlMutex);
    const auto previous = latestRequest.load(std::memory_order_relaxed);
    const bool settled = previous == finishedRequest.load(std::memory_order_acquire);
    if (mode == selection && track == appliedTrack.load(std::memory_order_acquire) &&
        settled && requestedTrack.load(std::memory_order_relaxed) == track) return false;
    if (mode == gridChange && (!settled || requestedTrack.load(std::memory_order_relaxed) != track ||
        playing.load(std::memory_order_relaxed) || streams[current].grid.bpm <= 0)) return false;
    double origin = 0;
    if (mode == beatJump || mode == jogSeek) {
        const bool waiting = previous != finishedRequest.load(std::memory_order_acquire);
        if (waiting && (requested.mode != mode || requested.track != track)) return false;
        const auto& stream = streams[current];
        // Stack relative moves at the pending target, not the outgoing playhead.
        origin = waiting ? requested.seconds : cursor / stream.rate;
        const auto duration = stream.length / stream.rate;
        if (mode == beatJump) {
            if (stream.grid.bpm <= 0 || loopState.load(std::memory_order_relaxed) != loopOff) return false;
            seconds = origin + seconds * 60 / stream.grid.bpm;
            if (seconds < 0 || seconds >= duration) return false;
        } else seconds = std::clamp(origin + seconds, 0.0, duration);
    }
    if (mode != selection) {
        const auto loop = savedLoop();
        if (loop.state == looping || loop.state == loopResizing) {
            const auto& stream = streams[current];
            if (seconds < loop.start || seconds >= loopEnd / stream.rate) seconds = loop.start;
        }
    }
    if (mode == jogSeek && seconds == origin) return false;
    DeckSongState song;
    if (mode == selection) song = tracks[static_cast<std::size_t>(track - 1)].memory->load();
    else {
        song.gridOctave = gridOctave.load(std::memory_order_relaxed);
        if (mode == reanalysis || mode == gridChange) song.loop = savedLoop();
        if (mode == gridChange)
            song.gridOctave = song.gridOctave == 0 ? 1 : song.gridOctave == 1 ? -1 : 0;
    }
    requested = {previous + 1, track, mode == selection ? song.position : seconds, mode, song};
    requestedTrack.store(track, std::memory_order_relaxed);
    {
        std::lock_guard<std::mutex> errorLock(errorMutex);
        lastError.clear();
    }
    // Re-selecting the active entry invalidates any pending preparation/commit.
    if (mode == selection && track == appliedTrack.load(std::memory_order_acquire))
        finishedRequest.store(requested.id, std::memory_order_release);
    latestRequest.store(requested.id, std::memory_order_release);
    return true;
}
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
bool Deck::feedStreams() {
    logLoopTrace();
    bool didWork = false;
    for (auto& stream : streams) {
        const auto state = stream.state.load(std::memory_order_acquire);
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
std::unique_ptr<juce::AudioFormatReader> Deck::openReader(const Track& track) {
    const juce::File file{juce::String(track.path)};
    if (!file.hasFileExtension("wav;wave;aif;aiff;aifc;mp3;flac"))
        throw std::invalid_argument("Deck supports AIFF, WAV, MP3 and FLAC files");
    if (!std::filesystem::is_regular_file(file.getFullPathName().toStdString()))
        throw std::invalid_argument("Deck audio must be a regular file");
    std::unique_ptr<juce::AudioFormatReader> reader(formats.createReaderFor(file));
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
            scan.reader = openReader(song);
            const auto length = scan.reader->lengthInSamples;
            const auto overviewBins = std::min<juce::int64>(waveformOverviewBins, length);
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
        const auto appendBin = [channels](std::string& levels, const WaveformEnergy& energy, juce::int64 frames) {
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
        auto result = std::async(std::launch::async, [&] { return analyzeBeats(reader, cancel, track.bpmHint); });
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
bool Deck::ensureGrid(Track& track, std::uint64_t id, GridLoad load, juce::AudioFormatReader* reader) {
    if (cancelled(id)) return false;
    BeatAnalysisCache source(track.path, track.bpmHint);
    const bool sameSource = track.gridSource && source.matches(*track.gridSource);
    std::optional<BeatAnalysis> grid;
    if (load == GridLoad::refresh) {
        source.erase();
        // A superseding seek may use only cached analysis. Once erasure
        // succeeds, it must not resurrect the worker's copy either. The
        // active stream keeps its own applied grid until a render commit.
        track.grid.reset();
        track.analysis->bpm.store(0, std::memory_order_release);
    } else grid = sameSource && track.grid ? track.grid : source.load();
    if (!grid && load != GridLoad::cached) {
        // Cache hits never open or decode a separate analysis reader.
        auto ownedReader = reader ? nullptr : openReader(track);
        BeatAnalysis analyzed;
        if (!analyze(track, reader ? *reader : *ownedReader, id, analyzed)) return false;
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
void Deck::publishGrid(const Stream& stream) noexcept {
    sourceRate.store(stream.rate, std::memory_order_relaxed);
    gridOctave.store(stream.request.song.gridOctave, std::memory_order_relaxed);
    detectedBpm.store(stream.grid.bpm, std::memory_order_relaxed);
    detectedOffset.store(stream.grid.offset, std::memory_order_relaxed);
    detectedConfidence.store(stream.grid.confidence, std::memory_order_relaxed);
    syncActive.store(false, std::memory_order_relaxed);
    beatPhaseError.store(0, std::memory_order_relaxed);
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
    stream.reader = openReader(track);
    stream.rate = stream.reader->sampleRate;
    stream.length = stream.reader->lengthInSamples;
    if (!ensureGrid(track, wanted.id, load, stream.reader.get())) return false;
    stream.grid = track.grid.value_or(BeatAnalysis{});
    stream.grid.bpm = std::ldexp(stream.grid.bpm, wanted.song.gridOctave);
    if (requireGrid && stream.grid.bpm <= 0)
        throw std::runtime_error("Deck playlist entry is not sync-ready: no reliable beat grid");
    const auto length = static_cast<double>(stream.length);
    // The duration advertised to controls must round-trip to the exact end.
    auto target = wanted.seconds >= length / stream.rate ? length
        : std::clamp(wanted.seconds * stream.rate, 0.0, length);
    const auto& loop = wanted.song.loop;
    if ((loop.state == looping || loop.state == loopResizing) && stream.grid.bpm > 0) {
        const double anchor = loop.start * stream.rate;
        const double end = anchor + loop.activeBars * 240.0 * stream.rate / stream.grid.bpm;
        if (end <= length && (target < anchor || (loop.state == looping && target >= end))) target = anchor;
    }
    return prepareAudio(stream, target);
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
    // Grow only for songs whose source rate/grid won't fit in the default ring.
    stream.retain = phaseSnap && stream.grid.bpm > 0 ? static_cast<std::uint64_t>(
        std::ceil(30 * stream.rate / stream.grid.bpm + 0.012 * stream.rate)) + history : 0;
    const auto extraAhead = loopReturn && stream.grid.bpm > 0
        ? static_cast<std::uint64_t>(std::ceil(60 * stream.rate / stream.grid.bpm)) : 0;
    stream.capacity = capacity;
    while (stream.capacity < 2 * stream.retain + extraAhead + 2 * decodeFrames ||
           stream.capacity < stream.retain + extraAhead + capacity / 2 + 2 * decodeFrames)
        stream.capacity *= 2;
    for (auto& channel : stream.ring) channel.resize(stream.capacity + mirror);
    const auto start = std::max<juce::int64>(0, targetFrame - static_cast<juce::int64>(stream.retain));
    stream.nextSource = (stream.retain == 0 ? targetFrame : start) - history / 2;
    stream.sourceZero = -stream.nextSource;
    const auto prime = static_cast<std::uint64_t>(targetFrame - stream.nextSource - history / 2);
    const auto ahead = static_cast<std::uint64_t>(std::clamp(stream.rate * 0.25, 8192.0,
                                                             static_cast<double>(capacity / 2)));
    const auto goal = prime + extraAhead + std::max(ahead, stream.retain + history);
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
    const auto track = appliedTrack.load(std::memory_order_acquire);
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
        slot->reader = openReader(entry);
        slot->rate = slot->reader->sampleRate;
        slot->length = slot->reader->lengthInSamples;
        if (!entry.grid || start >= slot->length)
            throw std::runtime_error("Deck loop source changed");
        slot->grid = *entry.grid;
        slot->grid.bpm = detectedBpm.load(std::memory_order_acquire);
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
        auto reader = openReader(tracks[static_cast<std::size_t>(track - 1)]);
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

void Deck::updateSliceLoop(bool replaced) noexcept {
    const auto state = loopState.load(std::memory_order_relaxed);
    const double start = state == looping || state == loopResizing ? loopStart.load(std::memory_order_relaxed) : -1;
    const int track = appliedTrack.load(std::memory_order_relaxed);
    const double bpm = streams[current].grid.bpm;
    if (replaced || start != sliceStart.load(std::memory_order_relaxed) ||
        track != sliceTrack.load(std::memory_order_relaxed) ||
        (start >= 0 && (loopEnd != sliceEnd.load(std::memory_order_relaxed) ||
                        bpm != sliceBpm.load(std::memory_order_relaxed)))) {
        sliceRevision.fetch_add(1, std::memory_order_acq_rel);
        sliceStart.store(start, std::memory_order_relaxed);
        sliceEnd.store(loopEnd, std::memory_order_relaxed);
        sliceTrack.store(track, std::memory_order_relaxed);
        sliceBpm.store(bpm, std::memory_order_relaxed);
        sliceRevision.fetch_add(1, std::memory_order_release);
        if (sliceBank >= 0) sliceBanks[sliceBank].state.store(free, std::memory_order_release);
        sliceBank = slicePad = -1;
        sliceHeld = false;
        availableSlices.store(0, std::memory_order_release);
    }
    if (start < 0 || sliceBank >= 0) return;
    const auto revision = sliceRevision.load(std::memory_order_relaxed);
    for (int i = 0; i < static_cast<int>(sliceBanks.size()); ++i) {
        auto& bank = sliceBanks[i];
        int expected = ready;
        if (!bank.state.compare_exchange_strong(expected, held, std::memory_order_acq_rel)) continue;
        if (bank.revision != revision) {
            bank.state.store(free, std::memory_order_release);
            continue;
        }
        sliceBank = i;
        availableSlices.store(bank.count, std::memory_order_release);
        break;
    }
}

void Deck::setSlice(int pad, bool pressed) noexcept {
    updateSliceLoop();
    if (!pressed) {
        if (pad == slicePad) sliceHeld = false;
        return;
    }
    if (sliceBank < 0 || pad >= sliceBanks[sliceBank].count || launchPending ||
        !playing.load(std::memory_order_relaxed)) return;
    const auto& slice = sliceBanks[sliceBank].slices[pad];
    if (sliceMix > 0) {
        sliceTailLeft = sliceLeft;
        sliceTailRight = sliceRight;
        sliceRetrigger = fadeFrames;
    } else sliceRetrigger = 0;
    sliceSinc.reset(slice.pcm[0].data(), slice.pcm[1].data(), 0);
    slicePad = pad;
    sliceRead = history;
    sliceCursor = 0;
    sliceHeld = true;
}

void Deck::mixSlice(double ratio, float& left, float& right) noexcept {
    float target = 0;
    if (slicePad >= 0) {
        const auto& slice = sliceBanks[sliceBank].slices[slicePad];
        if (sliceCursor < slice.length) {
            sliceRead += sliceSinc.process(ratio, slice.pcm[0].data() + sliceRead,
                                          slice.pcm[1].data() + sliceRead, sliceLeft, sliceRight);
            sliceCursor += ratio;
            if (sliceRetrigger > 0) {
                const float tail = static_cast<float>(sliceRetrigger--) * fadeStep;
                sliceLeft += (sliceTailLeft - sliceLeft) * tail;
                sliceRight += (sliceTailRight - sliceRight) * tail;
            }
            if (sliceHeld) target = static_cast<float>(
                std::clamp((slice.length - sliceCursor) / (ratio * fadeFrames), 0.0, 1.0));
        }
    }
    sliceMix += std::clamp(target - sliceMix, -fadeStep, fadeStep);
    left += (sliceLeft - left) * sliceMix;
    right += (sliceRight - right) * sliceMix;
    if (target == 0 && sliceMix == 0) slicePad = -1;
}

void Deck::work() noexcept {
    std::uint64_t handled = 0;
    WaveformScan waveform;
    while (!stopping.load(std::memory_order_acquire)) {
        bool didWork = false;
        for (auto& stream : streams) {
            auto state = stream.state.load(std::memory_order_acquire);
            if (state == ready && cancelled(stream.request.id)) {
                int expected = ready;
                if (stream.state.compare_exchange_strong(expected, preparing, std::memory_order_acq_rel)) state = preparing;
                else state = expected;
            }
            if (state == retired || state == preparing) {
                stream.reader.reset();
                stream.state.store(free, std::memory_order_release);
            }
        }
        const auto newest = latestRequest.load(std::memory_order_acquire);
        if (newest != handled) {
            waveform = {};
            Request wanted;
            { std::lock_guard<std::mutex> lock(controlMutex); wanted = requested; }
            if (wanted.id == finishedRequest.load(std::memory_order_acquire)) handled = wanted.id;
            else for (auto& stream : streams) {
                if (stream.state.load(std::memory_order_acquire) != free) continue;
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
void Deck::retirePending() noexcept {
    if (pending < 0) return;
    streams[pending].state.store(retired, std::memory_order_release);
    pending = -1;
}
void Deck::retireSeekTail() noexcept {
    if (seekTail < 0) return;
    streams[seekTail].state.store(retired, std::memory_order_release);
    seekTail = -1;
}
void Deck::rememberSong(double phase) noexcept {
    tracks[static_cast<std::size_t>(appliedTrack.load(std::memory_order_relaxed) - 1)].memory->store({
        cursor / streams[current].rate, cueSeconds.load(std::memory_order_relaxed),
        pitchTarget.load(std::memory_order_relaxed), phase,
        syncEnabled.load(std::memory_order_relaxed), playing.load(std::memory_order_relaxed), savedLoop(),
        pitchBase.load(std::memory_order_relaxed), gridOctave.load(std::memory_order_relaxed)});
}
void Deck::commit(int index, double& phase, bool live) noexcept {
    commitSequence.fetch_add(1, std::memory_order_acq_rel);
    auto& stream = streams[index];
    if (live && stream.request.mode == selection) rememberSong(phase);
    const bool gridChanged = stream.request.mode == reanalysis || stream.request.mode == gridChange;
    const auto previousLoop = gridChanged ? savedLoop() : DeckLoopState{};
    retireSeekTail();
    fadeRemaining = 0;
    auto& outgoing = streams[current];
    const auto mode = stream.request.mode;
    if (live && liveSeek(mode) && gain > 0) {
        seekTailRatio = outgoing.rate / outputRate * syncSpeed;
        const auto available = outgoing.written.load(std::memory_order_acquire) - outgoing.read[outgoing.head];
        if (available >= seekTailRatio * (fadeFrames + 1) + 2) {
            // Keep the old reader/render head alive until both sides have
            // contributed to the fade; the worker can't recycle it meanwhile.
            seekTail = current;
            fadeRemaining = fadeFrames;
        } else gain = 0;
    }
    if (seekTail < 0) outgoing.state.store(retired, std::memory_order_release);
    current = index;
    pending = -1;
    cursor = stream.target;
    snapPending = false;
    phaseHold = 0;
    if (stream.request.mode == selection) {
        launchPending = false;
        const auto& song = stream.request.song;
        phase = song.phaseOffset;
        phaseOffset.store(phase, std::memory_order_release);
        playing.store(song.play, std::memory_order_release);
        cueSeconds.store(std::min(song.cue, static_cast<double>(stream.length) / stream.rate),
                         std::memory_order_release);
        setManualPitch(song.pitchBase, song.pitch);
        syncSpeed = manualSpeed = manualTarget;
        syncEnabled.store(song.sync, std::memory_order_release);
        nudgeTarget.store(0, std::memory_order_release);
        nudge = 0;
        k2NudgeOwned = false;
        restoreLoop(song.loop);
    } else if (stream.request.mode == recall || stream.request.mode == restore) {
        // The command already paused playback. Preserve Play sent during read-ahead.
        if (stream.request.mode == restore) cueSeconds.store(cursor / stream.rate, std::memory_order_release);
        nudgeTarget.store(0, std::memory_order_release);
        nudge = 0;
        k2NudgeOwned = false;
    }
    if (gridChanged) restoreLoop(previousLoop);
    if (!live && stream.request.mode == seek) restoreLoop(stream.request.song.loop);
    // Read-ahead for an end seek already continues with the start of the file.
    if (liveSeek(mode) && cursor >= stream.length &&
        playing.load(std::memory_order_relaxed)) {
        cursor = 0;
        stream.sourceZero += stream.length;
    }
    ended.store(cursor >= stream.length, std::memory_order_release);
    if (cursor >= stream.length) {
        setPlaying(false);
        launchPending = false;
    }
    buffering.store(false, std::memory_order_release);
    appliedTrack.store(stream.request.track, std::memory_order_release);
    durationSeconds.store(static_cast<double>(stream.length) / stream.rate, std::memory_order_release);
    positionSeconds.store(cursor / stream.rate, std::memory_order_release);
    publishGrid(stream);
    finishedRequest.store(stream.request.id, std::memory_order_release);
    stream.state.store(active, std::memory_order_release);
    if (mode == selection) updateSliceLoop(true);
    lastLeft = lastRight = 0;
    commitSequence.fetch_add(1, std::memory_order_release);
}
void Deck::setManualPitch(double base, double trim) noexcept {
    pitchBase.store(base, std::memory_order_relaxed);
    pitchTarget.store(trim, std::memory_order_release);
    manualTarget = base * (1 + trim / 100);
}
void Deck::setPlaying(bool value) {
    if (value == playing.load(std::memory_order_relaxed)) return;
    if (!value) { slicePad = -1; sliceHeld = false; sliceMix = 0; }
    if (!value && k2NudgeOwned) {
        k2NudgeOwned = false;
        nudgeTarget.store(0, std::memory_order_release);
        nudge = 0;
    }
    // Play supersedes a correction still being prepared for the paused playhead.
    if (value && requested.mode == gridChange && cancelled(finishedRequest.load(std::memory_order_acquire)))
        request(appliedTrack.load(std::memory_order_relaxed), 0, selection);
    if (!value) loopDownbeat = std::numeric_limits<double>::quiet_NaN();
    if (value && ended.load(std::memory_order_relaxed))
        request(appliedTrack.load(std::memory_order_relaxed),
                std::max(0.0, cueSeconds.load(std::memory_order_relaxed)), restart);
    launchPending = value;
    playing.store(value, std::memory_order_release);
}
void Deck::queueSnap(double phaseChange) noexcept {
    if (!phaseSnap || launchPending || loopState.load(std::memory_order_relaxed) != loopOff ||
        !clockReceived.load(std::memory_order_relaxed) ||
        !syncEnabled.load(std::memory_order_relaxed) || !playing.load(std::memory_order_relaxed)) return;
    phaseHold = std::remainder(phaseHold - phaseChange, 1.0);
    snapPending = true;
    snapBeat = std::numeric_limits<double>::quiet_NaN();
}
void Deck::setPhase(double value) noexcept {
    const auto change = std::remainder(value - phaseOffset.load(std::memory_order_relaxed), 1.0);
    if (change != 0) queueSnap(change);
    phaseOffset.store(value, std::memory_order_release);
}
bool Deck::snap(Stream& stream, double error) noexcept {
    const auto target = cursor + error * 60 * stream.rate / stream.grid.bpm;
    if (std::abs(target - cursor) < 1 || std::abs(error) < 0.002) return true;
    // A loop boundary need not be beat-aligned. Retry at the next beat rather
    // than wrapping the target onto the wrong phase or emitting a silent fade.
    if (target < 0 || target >= stream.length) return false;
    const auto frame = static_cast<std::int64_t>(std::floor(target));
    const auto prime = stream.sourceZero + frame - history / 2;
    const auto written = stream.written.load(std::memory_order_acquire);
    const auto fadeInput = mirror + static_cast<std::uint64_t>(0.012 * stream.rate);
    if (prime < 0 || static_cast<std::uint64_t>(prime) < stream.released.load(std::memory_order_relaxed) ||
        static_cast<std::uint64_t>(prime) + history + fadeInput > written ||
        stream.read[stream.head] + fadeInput > written) return false;
    const auto offset = static_cast<std::size_t>(prime) & (stream.capacity - 1);
    stream.head ^= 1;
    stream.sinc[stream.head].reset(stream.ring[0].data() + offset, stream.ring[1].data() + offset, target - frame);
    stream.read[stream.head] = static_cast<std::uint64_t>(prime) + history;
    cursor = target;
    fadeRemaining = fadeFrames;
    return true;
}
void Deck::resetLoop(LoopError error) noexcept {
    loopWaitFrames = 0;
    loopStart.store(-1, std::memory_order_release);
    activeLoopBars.store(0, std::memory_order_relaxed);
    loopError.store(error, std::memory_order_relaxed);
    loopState.store(loopOff, std::memory_order_release);
}
DeckLoopState Deck::savedLoop() const noexcept {
    const auto state = loopState.load(std::memory_order_relaxed);
    return {state, loopBars.load(std::memory_order_relaxed),
            activeLoopBars.load(std::memory_order_relaxed),
            state >= looping ? loopStart.load(std::memory_order_relaxed) / streams[current].rate : 0};
}
void Deck::restoreLoop(const DeckLoopState& loop) noexcept {
    resetLoop();
    loopDownbeat = std::numeric_limits<double>::quiet_NaN();
    loopBars.store(loop.bars, std::memory_order_relaxed);
    if (loop.state < looping) {
        loopState.store(loop.state, std::memory_order_release);
        return;
    }
    const auto& stream = streams[current];
    const double anchor = loop.start * stream.rate;
    if (stream.grid.bpm > 0) {
        loopEnd = anchor + loop.activeBars * 240.0 * stream.rate / stream.grid.bpm;
        if (loopEnd <= stream.length &&
            (loop.state != loopResizing || anchor + loop.bars * 240.0 * stream.rate / stream.grid.bpm <= stream.length)) {
            loopStart.store(anchor, std::memory_order_release);
            activeLoopBars.store(loop.activeBars, std::memory_order_relaxed);
            loopState.store(loop.state, std::memory_order_release);
            return;
        }
    }
    if (loopRequested(loop.state)) {
        loopError.store(loopTooLong, std::memory_order_relaxed);
        loopState.store(loopArmed, std::memory_order_release);
    }
}
bool Deck::loopRequested(LoopState state) noexcept {
    return state != loopOff && state != loopExiting;
}
void Deck::setLoop(LoopState state, bool enabled) {
    if (enabled == loopRequested(state)) return;
    if (!enabled) {
        if (state == loopArmed) resetLoop();
        else loopState.store(loopExiting, std::memory_order_release);
        return;
    }
    if (!clockReceived.load(std::memory_order_relaxed) || streams[current].grid.bpm <= 0 ||
        cancelled(finishedRequest.load(std::memory_order_relaxed)))
        throw std::invalid_argument("Deck loop needs a beat grid and shared clock");
    if (state == loopExiting) {
        loopStart.store(-1, std::memory_order_release);
        activeLoopBars.store(0, std::memory_order_relaxed);
    }
    loopWaitFrames = 0;
    loopDownbeat = std::numeric_limits<double>::quiet_NaN();
    loopError.store(noLoopError, std::memory_order_relaxed);
    snapPending = false;
    phaseHold = 0;
    loopState.store(loopArmed, std::memory_order_release);
}
double Deck::loopEndFor(double bars) const noexcept {
    const auto& stream = streams[current];
    return loopStart.load(std::memory_order_relaxed) + bars * 240.0 * stream.rate / stream.grid.bpm;
}
Deck::LoopStep Deck::wrapLoop(double target, double speed, double& sourceBefore) noexcept {
    const auto anchor = loopStart.load(std::memory_order_relaxed);
    auto& outgoing = streams[current];
    if (activeLoopBars.load(std::memory_order_relaxed) < 0.125) {
        // A short loop can wrap more than once in an output block. Reuse its
        // retained audio instead of waiting for the worker to prime each wrap.
        const auto before = outgoing.beatAt(cursor);
        const auto jump = (target - cursor) * outgoing.grid.bpm / (60 * outgoing.rate);
        if (snap(outgoing, jump)) {
            retireSeekTail();
            sourceBefore = before;
            armedLoopWraps.fetch_add(1, std::memory_order_relaxed);
            return loopWrapped;
        }
    }
    const auto id = finishedRequest.load(std::memory_order_relaxed);
    for (int index = 0; index < static_cast<int>(streams.size()); ++index) {
        auto& next = streams[index];
        int expected = loopReady;
        if (!next.state.compare_exchange_strong(expected, held, std::memory_order_acq_rel)) continue;
        if (next.target != anchor || next.request.id != id ||
            next.request.track != appliedTrack.load(std::memory_order_relaxed)) {
            next.state.store(retired, std::memory_order_release);
            continue;
        }
        if (next.failed.load(std::memory_order_acquire)) {
            next.state.store(retired, std::memory_order_release);
            resetLoop(loopReadFailed);
            loopDownbeat = std::numeric_limits<double>::quiet_NaN();
            loopState.store(loopArmed, std::memory_order_release);
            return loopUnchanged;
        }
        // Carry normal wrap overshoot into the new head so repeats don't drift
        // by a fractional source frame every pass.
        const auto frame = static_cast<std::int64_t>(std::floor(target));
        const auto prime = static_cast<std::uint64_t>(next.sourceZero + frame - history / 2);
        const auto offset = static_cast<std::size_t>(prime) & (next.capacity - 1);
        next.sinc[0].reset(next.ring[0].data() + offset, next.ring[1].data() + offset, target - frame);
        next.read[0] = prime + history;
        retireSeekTail();
        sourceBefore = outgoing.beatAt(cursor);
        seekTailRatio = outgoing.rate / outputRate * speed;
        const auto available = outgoing.written.load(std::memory_order_acquire) - outgoing.read[outgoing.head];
        if (available >= seekTailRatio * (fadeFrames + 1) + 2) {
            seekTail = current;
            fadeRemaining = fadeFrames;
        } else {
            outgoing.state.store(retired, std::memory_order_release);
            fadeRemaining = 0;
            gain = 0;
        }
        current = index;
        cursor = target;
        next.state.store(active, std::memory_order_release);
        armedLoopWraps.fetch_add(1, std::memory_order_relaxed);
        return loopWrapped;
    }
    return loopWaiting;
}
Deck::LoopStep Deck::processLoop(double beat, double phase, double tempo, double speed,
                                 double& sourceBefore) noexcept {
    const auto state = loopState.load(std::memory_order_relaxed);
    if (state == loopOff || !playing.load(std::memory_order_relaxed) || launchPending) return loopUnchanged;
    const bool quantized = state == loopArmed || state == loopResizing;
    if (quantized && std::isnan(loopDownbeat)) loopDownbeat = std::ceil(beat / 4) * 4;
    const bool downbeat = quantized && beat >= loopDownbeat;
    if (state == loopArmed) {
        if (!downbeat) return loopUnchanged;
        auto& stream = streams[current];
        if (stream.grid.bpm <= 0) return loopUnchanged;
        if (stream.written.load(std::memory_order_acquire) < stream.read[stream.head] + mirror) {
            loopDownbeat = std::ceil(beat / 4) * 4;
            if (loopDownbeat <= beat) loopDownbeat += 4;
            return loopUnchanged;
        }
        const auto bars = loopBars.load(std::memory_order_relaxed);
        loopEnd = cursor + bars * 240.0 * stream.rate / stream.grid.bpm;
        if (loopEnd > stream.length) {
            loopError.store(loopTooLong, std::memory_order_relaxed);
            loopDownbeat += 4;
        } else {
            loopError.store(noLoopError, std::memory_order_relaxed);
            positionSeconds.store(cursor / stream.rate, std::memory_order_relaxed);
            loopStart.store(cursor, std::memory_order_release);
            activeLoopBars.store(bars, std::memory_order_relaxed);
            loopState.store(looping, std::memory_order_release);
        }
        return loopUnchanged;
    }
    // A queued shrink owns the next jump, even if an unsynced deck reaches
    // the old loop end before the shared downbeat.
    if (state == loopResizing ? !downbeat : cursor < loopEnd) return loopUnchanged;
    auto& stream = streams[current];
    const auto oldPeriod = loopPhasePeriod(activeLoopBars.load(std::memory_order_relaxed));
    const bool synced = std::isfinite(beat) && syncEnabled.load(std::memory_order_relaxed) &&
                        stream.grid.bpm > 0 && validSyncSpeed(tempo / stream.grid.bpm);
    if (state == loopExiting) {
        // Remove the phase shift from completed sub-beat wraps, without
        // correcting ordinary sync drift or waiting for a whole-beat seam.
        double correction = 0;
        if (synced && oldPeriod < 1) {
            const auto error = std::remainder(beat + phase - stream.beatAt(cursor), 1.0);
            correction = error - std::remainder(error, oldPeriod);
        }
        if (correction == 0 || snap(stream, correction) ||
            snap(stream, correction - std::copysign(1.0, correction))) {
            resetLoop();
            return loopUnchanged;
        }
    }
    const auto anchor = loopStart.load(std::memory_order_relaxed);
    const auto bars = loopBars.load(std::memory_order_relaxed);
    auto target = anchor + (downbeat ? 0 : cursor - loopEnd);
    if (downbeat && synced) {
        const auto period = loopPhasePeriod(bars);
        const auto sourceBeat = stream.beatAt(cursor);
        const auto matchingBeat = period > oldPeriod
            ? beat + phase - std::remainder(beat + phase - sourceBeat, oldPeriod) : sourceBeat;
        auto offset = std::remainder(matchingBeat - stream.beatAt(anchor), period);
        if (offset < 0) offset += period;
        target += offset * 60 * stream.rate / stream.grid.bpm;
    }
    const auto step = wrapLoop(target, speed, sourceBefore);
    if (step == loopWaiting) ++loopWaitFrames;
    if (downbeat && step == loopWrapped) {
        positionSeconds.store(cursor / streams[current].rate, std::memory_order_relaxed);
        loopEnd = loopEndFor(bars);
        activeLoopBars.store(bars, std::memory_order_relaxed);
        loopState.store(looping, std::memory_order_release);
    }
    return step;
}
void Deck::render(float* left, float* right, int frames) noexcept {
    if (pending >= 0 && (cancelled(streams[pending].request.id) ||
                         streams[pending].failed.load(std::memory_order_acquire))) retirePending();
    for (int index = 0; index < static_cast<int>(streams.size()); ++index) {
        int expected = ready;
        if (!streams[index].state.compare_exchange_strong(expected, held, std::memory_order_acq_rel)) continue;
        if (cancelled(streams[index].request.id) || streams[index].failed.load(std::memory_order_acquire))
            streams[index].state.store(retired, std::memory_order_release);
        else { retirePending(); pending = index; }
    }
    const double blockSeconds = frames / outputRate;
    const bool clockValid = clockReceived.load(std::memory_order_relaxed);
    if (clockValid) {
        const auto now = monotonicSeconds();
        const auto drift = now - nextClockTime;
        // Do not turn callback/worker wakeup jitter into a beat jump at each
        // refresh. Track slow wall-clock drift without dropping sample continuity.
        // Re-anchor after a pause or when a fresh clock meets fast offline renders.
        if (nextClockTime == 0 || drift > 0.1 || (clockUpdated && drift < -0.1))
            nextClockTime = now;
        else if (drift >= -0.1)
            nextClockTime += blockSeconds * std::clamp(drift * 0.5, -0.005, 0.005);
        clockUpdated = false;
    }
    const auto tempo = targetTempo.load(std::memory_order_relaxed);
    const auto beatStep = tempo / (60 * outputRate);
    // The clock can also advance by up to 0.5% of a block between callbacks.
    const auto blockStartWindow = beatStep * (1 + 0.005 * frames);
    double globalBeat = clockValid ? clockAnchorBeat + (nextClockTime - clockAnchorTime) * tempo / 60
                                   : std::numeric_limits<double>::quiet_NaN();
    if (clockValid) nextClockTime += blockSeconds;
    bool activeSync = false;
    double speed = playbackSpeed.load(std::memory_order_relaxed);
    double phaseError = beatPhaseError.load(std::memory_order_relaxed);
    // Controls share render ownership. Accumulate locally, publishing once per
    // block; raw nudge release freezes the retained target without a smoothing tail.
    auto phase = phaseOffset.load(std::memory_order_relaxed);
    std::uint64_t wraps = 0;
    for (int frame = 0; frame < frames; ++frame) {
        if (pending >= 0 && (cancelled(streams[pending].request.id) ||
                             streams[pending].failed.load(std::memory_order_acquire))) retirePending();
        const bool playingSeek = pending >= 0 && liveSeek(streams[pending].request.mode) &&
                                 !launchPending && playing.load(std::memory_order_relaxed) &&
                                 cursor < streams[current].length;
        if (pending >= 0) {
            const auto& next = streams[pending];
            bool phaseReady = true;
            if ((next.request.mode == cueJump || next.request.mode == beatJump) &&
                playingSeek && clockValid &&
                syncEnabled.load(std::memory_order_relaxed) && next.grid.bpm > 0 &&
                validSyncSpeed(tempo / next.grid.bpm)) {
                const auto target = next.target < next.length ? next.target : 0;
                const auto period = loopPhasePeriod(activeLoopBars.load(std::memory_order_relaxed));
                const auto error = std::remainder(globalBeat + phase - next.beatAt(target), period);
                phaseReady = error >= 0 && error <= (frame == 0 ? blockStartWindow : beatStep);
            }
            if (phaseReady && (gain <= 0 || (playingSeek && fadeRemaining == 0))) commit(pending, phase);
        }
        double sourceBefore = 0;
        const auto loopStep = processLoop(globalBeat, phase, tempo, speed, sourceBefore);
        const bool loopWaiting = loopStep == Deck::loopWaiting;
        if (loopStep == loopWrapped || (loopStep == loopUnchanged && frame == 0)) updateSliceLoop();
        const double phaseBefore = phaseError, speedBefore = speed;
        const bool requestedSync = syncEnabled.load(std::memory_order_relaxed);
        auto& stream = streams[current];
        if (cursor >= stream.length && !ended.load(std::memory_order_relaxed) &&
            loopStart.load(std::memory_order_relaxed) < 0) {
            const auto loops = static_cast<std::int64_t>(cursor / stream.length);
            const auto rewind = loops * stream.length;
            cursor -= static_cast<double>(rewind);
            stream.sourceZero += rewind;
            wraps += loops;
        }
        manualSpeed += (manualTarget - manualSpeed) * pitchStep;
        const auto targetNudge = nudgeTarget.load(std::memory_order_relaxed);
        nudge += (targetNudge - nudge) * nudgeStep;
        speed = manualSpeed * (1.0 + 0.02 * nudge);
        const auto baseSpeed = stream.grid.bpm > 0 ? tempo / stream.grid.bpm : 0;
        activeSync = requestedSync && clockValid && stream.grid.bpm > 0 &&
                     validSyncSpeed(baseSpeed);
        const bool runRequested = playing.load(std::memory_order_relaxed) && cursor < stream.length;
        if (!activeSync || !runRequested || launchPending || pending >= 0) {
            snapPending = false;
            phaseHold = 0;
        }
        if (fadeRemaining > 0 && !runRequested) {
            fadeRemaining = 0;
            retireSeekTail();
        }
        phaseError = 0;
        if (activeSync && runRequested) {
            const auto period = loopPhasePeriod(activeLoopBars.load(std::memory_order_relaxed));
            phaseError = std::remainder(globalBeat + phase - stream.beatAt(cursor), period);
            if (snapPending) {
                if (std::isnan(snapBeat)) snapBeat = std::ceil(globalBeat);
                if (globalBeat >= snapBeat && fadeRemaining == 0) {
                    if (snap(stream, phaseError)) {
                        snapPending = false;
                        phaseHold = 0;
                        phaseError = 0;
                    } else ++snapBeat;
                }
            }
            // Close large gaps faster without seeking; taper back to the clock
            // tempo as the deck approaches lock.
            const auto trackingError = snapPending ? std::remainder(phaseError + phaseHold, 1.0) : phaseError;
            if (launchPending) syncSpeed = baseSpeed;
            else {
                const auto corrected = baseSpeed * (1 + std::clamp(trackingError * 3.0, -0.16, 0.16));
                syncSpeed += (corrected - syncSpeed) * pitchStep;
            }
            speed = syncSpeed;
        } else {
            // A stopped playhead can't chase phase. Use the tempo-matched rate.
            if (activeSync) speed = baseSpeed;
            syncSpeed = speed;
        }
        const auto ratio = stream.rate / outputRate * speed;
        const auto consumed = stream.read[stream.head];
        const auto written = stream.written.load(std::memory_order_acquire);
        const auto available = written - consumed;
        // The sinc retains its own fractional phase; ceil(ratio)+1 covers the
        // exact next input consumption without mutating history on starvation.
        const auto needed = static_cast<std::uint64_t>(std::ceil(ratio) + 1);
        const bool hasData = available >= needed;
        if (launchPending && runRequested && hasData &&
            (!activeSync || (phaseError >= 0 && phaseError <= (frame == 0 ? blockStartWindow : beatStep))) &&
            latestRequest.load(std::memory_order_relaxed) == finishedRequest.load(std::memory_order_acquire)) {
            // Leave the cursor untouched (including off-beat cues). Use the
            // first sample at or after the matching shared beat phase.
            launchPending = false;
        }
        const bool audible = runRequested && !launchPending && hasData && !loopWaiting;
        const bool isBuffering = loopWaiting || (runRequested && !hasData);
        buffering.store(isBuffering, std::memory_order_relaxed);
        if (loopStep == loopWrapped) {
            wrapTrace = {armedLoopWraps.load(std::memory_order_relaxed), loopWaitFrames,
                         frame == 0 ? lastClockBeat : globalBeat - beatStep, globalBeat,
                         sourceBefore, stream.beatAt(cursor),
                         phaseBefore, phaseError, speedBefore, speed, activeSync,
                         0, 0, 0, phaseError, speed, speed, 0};
            loopWaitFrames = 0;
            wrapTraceFrames = static_cast<int>(std::round(0.35 * outputRate));
        } else if (wrapTraceFrames > 0) {
            ++wrapTrace.afterFrames;
            wrapTrace.afterBufferFrames += isBuffering;
            if (std::abs(phaseError) > std::abs(wrapTrace.peakPhaseError)) {
                wrapTrace.peakPhaseError = phaseError;
                wrapTrace.peakPhaseFrame = wrapTrace.afterFrames;
            }
            wrapTrace.minSpeed = std::min(wrapTrace.minSpeed, speed);
            wrapTrace.maxSpeed = std::max(wrapTrace.maxSpeed, speed);
            if (frame == 0) {
                const double stepError = globalBeat - lastClockBeat - beatStep;
                if (std::abs(stepError) > std::abs(wrapTrace.peakClockStepError))
                    wrapTrace.peakClockStepError = stepError;
            }
            if (--wrapTraceFrames == 0 && !loopTraceReady.load(std::memory_order_acquire)) {
                loopTrace = wrapTrace;
                loopTraceReady.store(true, std::memory_order_release);
            }
        }
        const double targetGain = audible && (pending < 0 || playingSeek) ? 1.0 : 0.0;
        gain += std::clamp(targetGain - gain, -rampStep, rampStep);
        if (audible) {
            if (activeSync && targetNudge != 0)
                phase = std::remainder(phase + 0.02 * targetNudge * beatStep, 1.0);
            const auto offset = static_cast<std::size_t>(consumed) & (stream.capacity - 1);
            stream.read[stream.head] += stream.sinc[stream.head].process(
                ratio, stream.ring[0].data() + offset, stream.ring[1].data() + offset, lastLeft, lastRight);
            if (fadeRemaining > 0) {
                // A phase snap has two heads in one ring; a seek fades
                // between separately buffered positions using the same blend.
                auto& tailStream = seekTail >= 0 ? streams[seekTail] : stream;
                const int tail = seekTail >= 0 ? tailStream.head : stream.head ^ 1;
                const auto tailRatio = seekTail >= 0 ? seekTailRatio : ratio;
                const auto tailWritten = seekTail >= 0 ? tailStream.written.load(std::memory_order_acquire) : written;
                auto& tailRead = tailStream.read[tail];
                const auto oldOffset = static_cast<std::size_t>(tailRead) & (tailStream.capacity - 1);
                if (tailWritten - tailRead >= tailRatio + 1) {
                    float oldLeft, oldRight;
                    tailRead += tailStream.sinc[tail].process(
                        tailRatio, tailStream.ring[0].data() + oldOffset, tailStream.ring[1].data() + oldOffset,
                        oldLeft, oldRight);
                    const auto oldWeight = static_cast<float>(fadeRemaining) * fadeStep;
                    lastLeft += (oldLeft - lastLeft) * oldWeight;
                    lastRight += (oldRight - lastRight) * oldWeight;
                    --fadeRemaining;
                } else fadeRemaining = 0;
                if (fadeRemaining == 0) retireSeekTail();
            }
            cursor += ratio;
            if (cursor >= stream.length && loopStart.load(std::memory_order_relaxed) < 0) {
                // At high ratios even one output sample can span several repetitions.
                const auto loops = static_cast<std::int64_t>(cursor / stream.length);
                const auto rewind = loops * stream.length;
                cursor -= static_cast<double>(rewind);
                stream.sourceZero += rewind;
                wraps += loops;
            }
        }
        left[frame] = lastLeft * static_cast<float>(gain);
        right[frame] = lastRight * static_cast<float>(gain);
        if (slicePad >= 0 || sliceMix > 0)
            mixSlice(activeSync ? stream.rate / outputRate * baseSpeed : ratio, left[frame], right[frame]);
        globalBeat += beatStep;
    }
    if (frames > 0) lastClockBeat = globalBeat - beatStep;
    updateSliceLoop();
    auto& stream = streams[current];
    auto oldest = stream.read[stream.head];
    if (fadeRemaining > 0 && seekTail < 0) oldest = std::min(oldest, stream.read[stream.head ^ 1]);
    if (oldest > stream.retain) {
        const auto release = oldest - stream.retain;
        if (release > stream.released.load(std::memory_order_relaxed))
            stream.released.store(release, std::memory_order_release);
    }
    phaseOffset.store(phase, std::memory_order_release);
    positionSeconds.store(cursor / streams[current].rate, std::memory_order_release);
    if (wraps != 0) songWraps.fetch_add(wraps, std::memory_order_relaxed);
    syncActive.store(activeSync, std::memory_order_release);
    playbackSpeed.store(speed, std::memory_order_release);
    beatPhaseError.store(phaseError, std::memory_order_release);
}
double Deck::parameter(const std::string& key) const {
    if (key == "index") return publicSlot(requestedTrack.load(std::memory_order_acquire));
    if (key == "seek") return positionSeconds.load(std::memory_order_acquire);
    if (key == "play") return playing.load(std::memory_order_acquire) ? 1.0 : 0.0;
    if (key == "pitch") return pitchTarget.load(std::memory_order_acquire);
    if (key == "nudge") return nudgeTarget.load(std::memory_order_acquire);
    if (key == "sync") return syncEnabled.load(std::memory_order_acquire) ? 1.0 : 0.0;
    if (key == "phase_offset") return phaseOffset.load(std::memory_order_acquire);
    if (key == "loop") return loopRequested(loopState.load(std::memory_order_acquire)) ? 1.0 : 0.0;
    if (key == "loop_bars") return loopBars.load(std::memory_order_acquire);
    throw std::invalid_argument("Unknown deck parameter: " + key);
}
double Deck::setParameter(const std::string& key, double value) {
    if (!std::isfinite(value)) throw std::invalid_argument("Deck parameters must be finite");
    if (key == "index") {
        if (value != std::floor(value) || value < 1 || value > trackCount())
            throw std::invalid_argument("Deck index is a 1-based playlist index");
        request(physicalTrack(static_cast<int>(value)), 0, selection);
    } else if (key == "seek") {
        value = std::clamp(value, 0.0, durationSeconds.load(std::memory_order_acquire));
        command("seek", value);
    } else if (key == "play") {
        setPlaying(value != 0);
    } else if (key == "pitch") {
        if (value < -16 || value > 16) throw std::invalid_argument("Deck pitch must be in [-16, 16]");
        setManualPitch(1, value);
    } else if (key == "nudge") {
        if (value < -1 || value > 1) throw std::invalid_argument("Deck nudge must be in [-1, 1]");
        k2NudgeOwned = false;
        nudgeTarget.store(value, std::memory_order_release);
    } else if (key == "phase_offset") {
        if (value < -0.5 || value > 0.5)
            throw std::invalid_argument("Deck phase_offset must be in [-0.5, 0.5]");
        setPhase(value);
    } else if (key == "loop") {
        setLoop(loopState.load(std::memory_order_relaxed), value != 0);
    } else if (key == "loop_bars") {
        if (!validLoopBars(value))
            throw std::invalid_argument("Deck loop_bars must be 1/32, 1/16, 1/8, 1/4, 1/2, 1, 2, 4, 8, 16, or 32");
        const auto state = loopState.load(std::memory_order_relaxed);
        if (state == looping || state == loopResizing) {
            const auto end = loopEndFor(value);
            if (end > streams[current].length)
                throw std::invalid_argument("Deck loop would extend past the end of the song");
            if (cursor >= end) {
                if (state != loopResizing) loopDownbeat = std::numeric_limits<double>::quiet_NaN();
                loopState.store(loopResizing, std::memory_order_release);
            } else {
                loopEnd = end;
                activeLoopBars.store(value, std::memory_order_relaxed);
                loopState.store(looping, std::memory_order_release);
            }
        }
        loopBars.store(value, std::memory_order_release);
    } else if (key == "sync") {
        syncEnabled.store(value != 0, std::memory_order_release);
        if (value == 0) syncActive.store(false, std::memory_order_release);
    } else throw std::invalid_argument("Unknown deck parameter: " + key);
    return value;
}
void Deck::setClock(double bpm, double beat, double sampledAtSeconds) {
    if (!std::isfinite(bpm) || bpm <= 0 || !std::isfinite(beat) || !std::isfinite(sampledAtSeconds))
        throw std::invalid_argument("Deck clock requires positive finite tempo and finite beat/time");
    if (clockReceived.load(std::memory_order_relaxed)) {
        const auto oldTempo = targetTempo.load(std::memory_order_relaxed);
        const auto jump = beat - (clockAnchorBeat + (sampledAtSeconds - clockAnchorTime) * oldTempo / 60);
        const auto phaseChange = std::remainder(jump, 1.0);
        if (std::abs(jump) >= 1) loopDownbeat = std::numeric_limits<double>::quiet_NaN();
        if (std::abs(phaseChange) >= clockSnapThreshold) queueSnap(phaseChange);
        else if (snapPending && std::abs(jump) >= clockSnapThreshold)
            snapBeat = std::numeric_limits<double>::quiet_NaN();
    }
    clockAnchorBeat = beat;
    clockAnchorTime = sampledAtSeconds;
    targetTempo.store(bpm, std::memory_order_release);
    clockUpdated = true;
    clockReceived.store(true, std::memory_order_release);
}
std::optional<bool> Deck::command(const std::string& action, double value, double seekScale) {
    if (!std::isfinite(value)) throw std::invalid_argument("Deck command value must be finite");
    if (action == "slice_press" || action == "slice_release") {
        if (value < 1 || value > deckSliceCount || value != std::floor(value))
            throw std::invalid_argument("Deck slice must be 1-6");
        setSlice(static_cast<int>(value) - 1, action == "slice_press");
    } else if (action == "phase_reset") {
        setPhase(0);
    } else if (action == "phase_cycle") {
        const auto phase = phaseOffset.load(std::memory_order_relaxed);
        setPhase(phase == 0 ? 0.5 : phase == 0.5 ? -0.5 : 0.0);
    } else if (action == "sync_toggle") {
        setParameter("sync", !syncEnabled.load(std::memory_order_relaxed));
    } else if (action == "pitch_adjust") {
        const bool synced = syncEnabled.load(std::memory_order_relaxed);
        auto base = pitchBase.load(std::memory_order_relaxed);
        auto trim = pitchTarget.load(std::memory_order_relaxed);
        if (value == 0) {
            if (synced || (base == 1 && trim == 0)) return std::nullopt;
            setManualPitch(1, 0);
        } else {
            if (synced) {
                const double bpm = streams[current].grid.bpm;
                const double ratio = bpm > 0 ? targetTempo.load(std::memory_order_relaxed) / bpm : 0;
                const bool pausedMatch = !playing.load(std::memory_order_relaxed) && validSyncSpeed(ratio);
                if (pausedMatch || syncActive.load(std::memory_order_relaxed)) {
                    // Capture the audible PLL rate, including any transient phase correction.
                    // Keep even excursions outside the nominal sync range continuous.
                    manualSpeed = pausedMatch ? ratio : syncSpeed;
                    base = std::clamp(manualSpeed, minimumSyncSpeed, maximumSyncSpeed);
                    trim = 100 * (manualSpeed / base - 1);
                    nudge = 0; // Sync incorporated nudge as phase, not a second speed multiplier.
                }
                setParameter("sync", 0);
            }
            const auto next = std::clamp(trim + value, -16.0, 16.0);
            if (!synced && next == trim) return std::nullopt;
            setManualPitch(base, next);
        }
        return synced; // Changed pitch; also publish Sync if this detent took it over.
    } else if (action == "k2_nudge_start" || action == "k2_nudge" || action == "k2_nudge_end") {
        if ((value != 0 && value != -1 && value != 1) || (action == "k2_nudge_end" && value != 0))
            throw std::invalid_argument("Invalid K2 nudge value");
        if (action == "k2_nudge_start") {
            if (!playing.load(std::memory_order_relaxed)) return false;
            k2NudgeOwned = true;
        } else if (!k2NudgeOwned) return false;
        if (action == "k2_nudge_end") k2NudgeOwned = false;
        return nudgeTarget.exchange(value, std::memory_order_acq_rel) != value;
    } else if (action == "grid_cycle") {
        return request(appliedTrack.load(std::memory_order_relaxed), cursor / streams[current].rate, gridChange);
    } else if (action == "jog") {
        if (!std::isfinite(seekScale) || seekScale <= 0)
            throw std::invalid_argument("Deck jog seek scale must be positive and finite");
        if (!playing.load(std::memory_order_relaxed)) {
            if (value == 0) return false;
            const auto bpm = streams[current].grid.bpm;
            const auto fineStep = bpm > 0 ? 0.25 * 60 / bpm : 0.1;
            return request(appliedTrack.load(std::memory_order_relaxed),
                           value * seekScale * fineStep, jogSeek);
        }
        if (!syncEnabled.load(std::memory_order_relaxed)) return false;
        setPhase(std::clamp(phaseOffset.load(std::memory_order_relaxed) + value / 128, -0.5, 0.5));
    } else if (action == "reanalyze") {
        setPlaying(false);
        request(appliedTrack.load(std::memory_order_acquire),
                positionSeconds.load(std::memory_order_acquire), reanalysis);
    } else if (action == "loop_toggle") {
        const auto state = loopState.load(std::memory_order_relaxed);
        setLoop(state, !loopRequested(state));
    } else if (action == "cue_set" || action == "cue_clear") {
        const auto cue = action == "cue_set" ? positionSeconds.load(std::memory_order_acquire) : unsetCue;
        cueSeconds.store(cue, std::memory_order_release);
    } else if (action == "play_toggle") {
        setPlaying(!playing.load(std::memory_order_relaxed));
    } else if (action == "beat_jump") {
        return value != 0 && request(appliedTrack.load(std::memory_order_relaxed), value, beatJump);
    } else if (action == "seek" || action == "cue_jump" || action == "cue" || action == "restore") {
        const auto mode = action == "cue" ? recall : action == "restore" ? restore
                         : action == "cue_jump" ? cueJump : seek;
        const auto seconds = mode == recall || mode == cueJump
            ? cueSeconds.load(std::memory_order_acquire) : value;
        const auto bounded = std::clamp(seconds, 0.0, durationSeconds.load(std::memory_order_acquire));
        if (!liveSeek(mode)) setPlaying(false);
        if (mode == restore) { cueSeconds.store(bounded); nudgeTarget.store(0); k2NudgeOwned = false; }
        request(appliedTrack.load(std::memory_order_acquire), bounded, mode);
    } else throw std::invalid_argument("Unknown deck command: " + action);
    return std::nullopt;
}
DeckStatus Deck::status() const {
    DeckStatus result;
    result.sliceCount = availableSlices.load(std::memory_order_acquire);
    result.bankId = bank;
    result.syncFilter = syncFilter;
    result.songStates.reserve(tracks.size());
    for (const auto& track : tracks) result.songStates.emplace(track.id, DeckSongState{});
    result.songBpms.reserve(tracks.size());
    {
        std::lock_guard<std::mutex> lock(controlMutex);
        result.analyzingTrackId = analyzingTrackId;
    }
    // With catalog edits serialized by the control owner, only a render commit
    // can change this identity/duration tuple. The render thread never waits
    // for snapshot readers; readers retry on the control thread.
    const Track* reanalyzing = nullptr;
    for (;;) {
        const auto sequence = commitSequence.load(std::memory_order_acquire);
        if (sequence & 1) { std::this_thread::yield(); continue; }
        result.trackSelect = appliedTrack.load(std::memory_order_acquire);
        result.buffering = buffering.load(std::memory_order_acquire);
        result.ended = ended.load(std::memory_order_acquire);
        result.play = playing.load(std::memory_order_acquire);
        result.duration = durationSeconds.load(std::memory_order_acquire);
        result.cue = cueSeconds.load(std::memory_order_acquire);
        result.pitch = pitchTarget.load(std::memory_order_acquire);
        result.pitchBase = pitchBase.load(std::memory_order_acquire);
        result.gridOctave = gridOctave.load(std::memory_order_acquire);
        result.nudge = nudgeTarget.load(std::memory_order_acquire);
        result.phaseOffset = phaseOffset.load(std::memory_order_acquire);
        static constexpr const char* loopErrors[] = {"", "Loop would extend past the end of the song",
                                                     "Could not buffer the loop start"};
        const auto state = loopState.load(std::memory_order_acquire);
        result.loopState = loopStates[state];
        result.loopError = loopErrors[loopError.load(std::memory_order_relaxed)];
        result.loopBars = loopBars.load(std::memory_order_acquire);
        result.activeLoopBars = 0;
        result.loopStartSeconds.reset();
        if (state >= looping) {
            const auto anchor = loopStart.load(std::memory_order_acquire);
            result.activeLoopBars = activeLoopBars.load(std::memory_order_relaxed);
            if (anchor < 0 || result.activeLoopBars == 0) continue;
            result.loopStartSeconds = anchor / sourceRate.load(std::memory_order_relaxed);
        }
        result.songWraps = songWraps.load(std::memory_order_relaxed);
        result.armedLoopWraps = armedLoopWraps.load(std::memory_order_relaxed);
        result.position = positionSeconds.load(std::memory_order_acquire);
        if (state != loopState.load(std::memory_order_acquire)) continue;
        result.bpm = detectedBpm.load(std::memory_order_acquire);
        result.beatOffset = detectedOffset.load(std::memory_order_acquire);
        result.beatConfidence = detectedConfidence.load(std::memory_order_acquire);
        result.sync = syncEnabled.load(std::memory_order_acquire);
        result.syncActive = syncActive.load(std::memory_order_acquire);
        result.playbackSpeed = playbackSpeed.load(std::memory_order_acquire);
        result.beatPhaseError = beatPhaseError.load(std::memory_order_acquire);
        {
            std::lock_guard<std::mutex> lock(controlMutex);
            result.requestedTrackSelect = requestedTrack.load(std::memory_order_acquire);
            result.requestId = latestRequest.load(std::memory_order_acquire);
            result.loading = result.requestId != finishedRequest.load(std::memory_order_acquire);
            reanalyzing = result.loading && requested.mode == reanalysis
                ? &tracks[static_cast<std::size_t>(requested.track - 1)] : nullptr;
            const auto& waveform = tracks[static_cast<std::size_t>(result.trackSelect - 1)].waveform;
            result.waveform.reset();
            result.waveformDetail.reset();
            if (waveform) {
                result.waveform = waveform->overview;
                if (!result.play && result.duration > 0 && !waveform->detail.empty()) {
                    // Send only the visible slice, not the song's detail bins on every status poll.
                    const auto bins = static_cast<long>(waveform->detail.size() / waveformBinBytes);
                    const auto count = std::clamp(
                        std::lround(bins * std::min(1.0, cueWaveformSeconds / result.duration)), 1L, bins);
                    const auto head = bins * std::clamp(result.position / result.duration, 0.0, 1.0);
                    const auto first = std::clamp(std::lround(head - count / 2.0), 0L, bins - count);
                    result.waveformDetail.emplace(waveform->detail.substr(first * waveformBinBytes,
                                                                         count * waveformBinBytes),
                                                  (head - first) / count);
                }
            }
        }
        for (const auto& track : tracks) result.songStates.at(track.id) = track.memory->load();
        result.songStates.at(tracks[static_cast<std::size_t>(result.trackSelect - 1)].id) = {
            result.position, result.cue, result.pitch, result.phaseOffset, result.sync, result.play,
            {state, result.loopBars, result.activeLoopBars, result.loopStartSeconds.value_or(0)},
            result.pitchBase, result.gridOctave};
        std::atomic_thread_fence(std::memory_order_acquire);
        if (sequence == commitSequence.load(std::memory_order_acquire)) break;
    }
    for (const auto& track : tracks) {
        const auto bpm = track.analysis->bpm.load(std::memory_order_acquire);
        result.songBpms.emplace(track.id, bpm < 0 || &track == reanalyzing ? std::nullopt :
            std::optional<double>{std::ldexp(bpm, result.songStates.at(track.id).gridOctave)});
    }
    const auto& selected = tracks[static_cast<std::size_t>(result.trackSelect - 1)];
    result.trackId = selected.id;
    result.trackTitle = selected.title;
    result.requestedTrackId = tracks[static_cast<std::size_t>(result.requestedTrackSelect - 1)].id;
    result.trackSelect = publicSlot(result.trackSelect);
    result.requestedTrackSelect = publicSlot(result.requestedTrackSelect);
    result.ready = !result.buffering;
    result.state = result.loading ? "loading" : result.buffering ? "buffering" : result.ended ? "ended" : "ready";
    { std::lock_guard<std::mutex> lock(errorMutex); result.error = lastError; }
    const auto tempo = targetTempo.load(std::memory_order_acquire);
    if (result.sync) {
        if (result.bpm <= 0) result.syncError = "No reliable beat grid";
        else if (!clockReceived.load(std::memory_order_acquire) || tempo <= 0) result.syncError = "Waiting for global clock";
        else if (tempo / result.bpm < minimumSyncSpeed || tempo / result.bpm > maximumSyncSpeed)
            result.syncError = "Unsupported sync speed (supported ratio 0.5 to 2.0)";
    }
    return result;
}
} // namespace vcpi
