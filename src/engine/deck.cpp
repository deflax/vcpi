#include "deck.hpp"
#include "transport.hpp"
#include <algorithm>
#include <chrono>
#include <cmath>
#include <cstdlib>
#include <iterator>
#include <limits>
#include <stdexcept>
#include <string_view>
#include <unordered_map>
#include <unordered_set>

namespace vcpi {
namespace {
constexpr double minimumSyncSpeed = 0.5, maximumSyncSpeed = 2.0;
constexpr double maximumPitch = 16.0, nudgeDepth = 0.02;
constexpr double maximumSpeed = maximumSyncSpeed * (1 + maximumPitch / 100) * (1 + nudgeDepth);
constexpr double clockSnapThreshold = 0.08; // Beats; routine clock correction stays continuous.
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
        !std::isfinite(state.pitch) || std::abs(state.pitch) > maximumPitch)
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
    if (parsed.hasProperty("loop_source")) {
        if (!parsed["loop_source"].isBool())
            throw std::invalid_argument("Deck loop_source must be a boolean");
        result.loopSource = static_cast<bool>(parsed["loop_source"]);
    }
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
    if (result.bank.empty() || entries == nullptr || (entries->isEmpty() && !result.loopSource))
        throw std::invalid_argument("Deck requires a resolved nonempty playlist catalog");
    result.tracks.reserve(static_cast<std::size_t>(entries->size()));
    std::unordered_set<std::string> ids;
    const auto saved = parsed["song_states"];
    if (!saved.isVoid() && !saved.isObject())
        throw std::invalid_argument("Deck song_states must be an object");
    if (entries->isEmpty()) {
        if (number(parsed, "initial_track", 0) != 0 ||
            (saved.isObject() && saved.getDynamicObject()->getProperties().size() != 0))
            throw std::invalid_argument("Empty loop source cannot select or remember a song");
        result.initialTrack = 0;
        return result;
    }
    bool hasSongLoops = false;
    for (const auto& entry : *entries) {
        Track track{entry["id"].toString().toStdString(), entry["path"].toString().toStdString(),
                    entry["title"].toString().toStdString()};
        if (track.id.empty() || !ids.insert(track.id).second ||
            !juce::File::isAbsolutePath(juce::String(track.path)))
            throw std::invalid_argument("Invalid resolved deck track ID or absolute path");
        if (result.loopSource) {
            const auto& bpm = entry["loop_bpm"];
            if (!(bpm.isDouble() || bpm.isInt() || bpm.isInt64()) ||
                !std::isfinite(static_cast<double>(bpm)) || static_cast<double>(bpm) <= 0)
                throw std::invalid_argument("Loop recording requires a positive finite loop_bpm");
            track.loopBpm = static_cast<double>(bpm);
        }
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
Deck::Deck(const std::string& catalog, double rate, int frames)
    : outputRate(rate), maxSourceBlockSeconds(frames * maximumSpeed / rate),
      rampStep(1.0 / std::max(1.0, rate * 0.005)),
      pitchStep(1.0 - std::exp(-1.0 / (rate * 0.020))),
      nudgeStep(1.0 - std::exp(-1.0 / (rate * 0.010))),
      blockFrames(frames),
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
    loopSource = resolved.loopSource;
    syncFilter = resolved.syncFilter;
    playlistGridLoad = resolved.analyzeOnLoad ? GridLoad::analyzeMissing : GridLoad::cached;
    formats.registerFormat(new juce::WavAudioFormat(), true);
    formats.registerFormat(new juce::AiffAudioFormat(), false);
    formats.registerFormat(new juce::MP3AudioFormat(), false);
    formats.registerFormat(new juce::FlacAudioFormat(), false);
    if (tracks.empty()) {
        // A loop source has no reader or worker until its first take is published.
        requested.track = 0;
        requestedTrack.store(0);
        appliedTrack.store(0);
        return;
    }
    const auto initial = resolved.initialTrack;
    auto initialState = tracks[static_cast<std::size_t>(initial - 1)].memory->load();
    requested = {0, static_cast<int>(initial), initialState.position, restore, initialState};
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
    publishGrid(streams[0]);
    restoreLoop(initialState.loop);
    applyEnd(false);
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
void Deck::updateCatalog(const std::string& catalog, Ownership& ownership, const std::vector<Transport*>& transports) {
    // Plugin serializes all control readers/writers, but audio keeps consuming
    // the active ring during parsing, cancellation, joining and preparation.
    auto replacement = parseCatalog(juce::JSON::parse(juce::String::fromUTF8(catalog.c_str())));
    if (replacement.loopSource != loopSource)
        throw std::invalid_argument("Cannot change a deck's source type");
    if (replacement.tracks.empty())
        throw std::invalid_argument("Deck catalog update requires at least one track");
    const bool sameBank = !tracks.empty() && replacement.bank == bank;
    std::unordered_map<std::string_view, std::size_t> oldEntries;
    oldEntries.reserve(tracks.size());
    if (sameBank)
        for (std::size_t i = 0; i < tracks.size(); ++i) oldEntries.emplace(tracks[i].id, i);
    std::vector<int> remap(tracks.size(), 0);
    for (std::size_t i = 0; i < replacement.tracks.size(); ++i) {
        const auto old = oldEntries.find(replacement.tracks[i].id);
        if (old == oldEntries.end()) continue;
        if (tracks[old->second].path != replacement.tracks[i].path)
            throw std::invalid_argument("A deck entry ID cannot change its audio path");
        if (tracks[old->second].loopBpm != replacement.tracks[i].loopBpm)
            throw std::invalid_argument("A loop recording cannot change its tempo");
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
        newTrack = sameBank ? remap[static_cast<std::size_t>(oldTrack - 1)] : 0;
        refreshActive = newTrack != 0 &&
            (tracks[static_cast<std::size_t>(oldTrack - 1)].bpmHint !=
                 replacement.tracks[static_cast<std::size_t>(newTrack - 1)].bpmHint ||
             (replacement.syncFilter &&
              (!syncFilter || !replacement.tracks[static_cast<std::size_t>(newTrack - 1)].grid ||
               streams[current].grid.bpm <= 0)));
        if (refreshActive) {
            activeSong.loop = savedLoop();
            activeSong.gridOctave = gridOctave.load(std::memory_order_relaxed);
        }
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
                newTrack = sameBank
                    ? std::min(publicSlot(oldTrack), static_cast<int>(replacement.tracks.size()))
                    : replacement.initialTrack;
            streams[prepared].state.store(preparing, std::memory_order_release);
            auto& next = replacement.tracks[static_cast<std::size_t>(newTrack - 1)];
            // Cancelled pending selections cannot mutate inactive memory.
            const auto old = oldEntries.find(next.id);
            auto song = refreshActive ? activeSong : old == oldEntries.end()
                ? next.memory->load() : tracks[old->second].memory->load();
            if (replacement.syncFilter && !refreshActive && sameBank) song.play = false;
            // A hint change refreshes analysis, not the song's performance controls.
            const Request wanted{id, newTrack, song.position, refreshActive ? catalogRefresh : selection, song};
            prepareCatalog(streams[prepared], wanted, replacement.tracks, replacement.syncFilter, load);
            newTrack = streams[prepared].request.track;
        }
        const bool refreshing = prepared >= 0 && streams[prepared].request.mode == catalogRefresh;
        double refillTarget = -1;
        for (;;) {
            // A wrap or a long read can move the head outside the primed
            // window. Refill only that reader, never under render ownership.
            if (refillTarget >= 0 && !prepareAudio(streams[prepared], refillTarget))
                throw std::runtime_error("Deck playlist preparation was cancelled");
            ControlOwnership lock(ownership);
            if (refreshing) {
                auto& next = streams[prepared];
                next.request.song.loop = savedLoop();
                const auto target = next.targetFor(cursor / streams[current].rate, next.request.song.loop);
                const auto ahead = static_cast<std::uint64_t>(std::ceil(next.rate * maxSourceBlockSeconds)) + 1;
                if (target != next.target && !next.primeHead(next.head, target, ahead)) {
                    refillTarget = target;
                    continue;
                }
                next.target = target;
            }
            // Capture using the OLD catalog index before swapping vectors.
            // Nothing above mutates remembered state if preparation fails.
            if (prepared >= 0 && sameBank) rememberSong(phaseOffset.load(std::memory_order_relaxed));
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
                // Analysis kept the outgoing loop fed under this catalog's
                // request ID. With the worker joined and render excluded,
                // discard those returns even if the new slot and anchor match.
                for (auto& stream : streams)
                    if (stream.state.load(std::memory_order_relaxed) == loopReady)
                        stream.state.store(retired, std::memory_order_release);
                auto phase = phaseOffset.load(std::memory_order_relaxed);
                commit(prepared, phase, false);
                // Output can be stopped with the last old block still due on
                // resume. Keep it only if the active entry actually survived.
                if (!sameBank || remap[static_cast<std::size_t>(oldTrack - 1)] != newTrack)
                    for (auto* transport : transports) transport->discardPrevious();
                if (!refreshing) gain = 0;
            } else {
                appliedTrack.store(newTrack, std::memory_order_release);
                streams[current].request.track = newTrack;
            }
            // The restarted worker can resume an interrupted slice build before
            // the next render. Publish its catalog index under the same guard.
            updateSliceLoop();
            break;
        }
    } catch (...) {
        if (prepared >= 0) streams[prepared].state.store(retired, std::memory_order_release);
        if (!tracks.empty()) worker = std::thread([this] { work(); });
        throw;
    }
    slotToTrack.clear();
    trackToSlot.clear();
    playlistGridLoad = load;
    nextPlaylistEntry = 0;
    worker = std::thread([this] { work(); });
}
bool Deck::request(int track, double seconds, Mode mode) {
    std::lock_guard<std::mutex> lock(controlMutex);
    const auto previous = latestRequest.load(std::memory_order_relaxed);
    const bool settled = previous == finishedRequest.load(std::memory_order_acquire);
    if (mode == selection && track == appliedTrack.load(std::memory_order_acquire) &&
        settled && requestedTrack.load(std::memory_order_relaxed) == track) return false;
    // A settled selection may have failed; grid edits target the committed song.
    if (mode == gridChange && (!settled || playing.load(std::memory_order_relaxed) ||
                              streams[current].grid.bpm <= 0)) return false;
    double origin = 0;
    if (mode == beatJump || mode == phraseJump || mode == jogSeek) {
        const bool waiting = !settled;
        if (waiting && (requested.track != track ||
                        (requested.mode != mode && !(mode == phraseJump && requested.mode == rewind)))) return false;
        const auto& stream = streams[current];
        // Stack relative moves at the pending target, not the outgoing playhead.
        origin = waiting ? requested.seconds : cursor / stream.rate;
        const auto duration = stream.length / stream.rate;
        if (mode == beatJump) {
            if (stream.grid.bpm <= 0 || loopState.load(std::memory_order_relaxed) != loopOff) return false;
            seconds = origin + seconds * 60 / stream.grid.bpm;
            if (seconds < 0 || seconds >= duration) return false;
        } else if (mode == phraseJump) {
            if (!stream.grid.phraseStarts || loopState.load(std::memory_order_relaxed) != loopOff) return false;
            // A live blend can already be committed while its head is still
            // just before the attack. Repeated presses count from that cue.
            if (!waiting && stream.request.mode == phraseJump && cursor >= stream.target)
                origin = std::max(origin, stream.request.seconds);
            const auto& starts = *stream.grid.phraseStarts;
            const double epsilon = 1 / stream.rate;
            if (seconds > 0) {
                const auto next = std::upper_bound(starts.begin(), starts.end(), origin + epsilon);
                if (next == starts.end() || *next >= duration) return false;
                seconds = *next;
            } else {
                auto marker = std::lower_bound(starts.begin(), starts.end(), origin - epsilon);
                if (marker == starts.begin()) return false;
                --marker;
                // Give a second press time to reach the earlier phrase after
                // the first jump lands, without hiding the song's first marker.
                if (!waiting && playing.load(std::memory_order_relaxed) &&
                    marker != starts.begin() && origin - *marker <= 1.0) --marker;
                seconds = *marker;
            }
        } else seconds = std::clamp(origin + seconds, 0.0, duration);
    }
    if (mode != selection && mode != rewind) {
        const auto loop = savedLoop();
        if (loop.state == looping || loop.state == loopResizing) {
            const auto& stream = streams[current];
            // A grid edit preserves the head waiting for a resize downbeat,
            // even if playback has already crossed the old seam.
            const bool resizingGrid = loop.state == loopResizing && (mode == gridChange || mode == reanalysis);
            if (seconds < loop.start || (!resizingGrid && seconds >= loopEnd / stream.rate)) seconds = loop.start;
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
void Deck::publishGrid(const Stream& stream) noexcept {
    sourceRate.store(stream.rate, std::memory_order_relaxed);
    gridOctave.store(stream.request.song.gridOctave, std::memory_order_relaxed);
    detectedBpm.store(stream.grid.bpm, std::memory_order_relaxed);
    detectedOffset.store(stream.grid.offset, std::memory_order_relaxed);
    detectedConfidence.store(stream.grid.confidence, std::memory_order_relaxed);
    syncActive.store(false, std::memory_order_relaxed);
    beatPhaseError.store(0, std::memory_order_relaxed);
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
        if (replaced) {
            sliceMix = sliceLeft = sliceRight = 0;
            sliceTailLeft = sliceTailRight = 0;
            sliceRetrigger = 0;
        }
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
double Deck::phraseFadeFrames(double sourceRate) const noexcept {
    return std::ceil(fadeFrames * maximumSpeed * sourceRate / outputRate);
}

void Deck::switchStream(int index, double speed, bool crossfade) noexcept {
    auto& outgoing = streams[current];
    retireSeekTail();
    fadeRemaining = 0;
    if (crossfade) {
        seekTailRatio = outgoing.rate / outputRate * speed;
        const auto written = outgoing.written.load(std::memory_order_acquire);
        const auto read = outgoing.read[outgoing.head];
        if (written >= read && written - read >= seekTailRatio * (fadeFrames + 1) + 2) {
            // Keep the old reader/render head alive until both sides have
            // contributed to the fade; the worker can't recycle it meanwhile.
            seekTail = current;
            fadeRemaining = fadeFrames;
        } else gain = 0;
    }
    if (seekTail < 0) outgoing.state.store(retired, std::memory_order_release);
    current = index;
    publishedStream.store(index, std::memory_order_release);
}
void Deck::commit(int index, double& phase, bool live) noexcept {
    auto& stream = streams[index];
    const auto mode = stream.request.mode;
    // A cached seek can pick up a new grid or a replacement file. Even
    // at identical tempo and rate, the new EOF can invalidate the loop.
    const bool rebuildLoop = mode == reanalysis || mode == gridChange ||
        (live && mode != selection && (stream.grid.bpm != streams[current].grid.bpm ||
                                       stream.rate != streams[current].rate ||
                                       stream.length != streams[current].length));
    const auto previousLoop = live && mode != selection && mode != rewind ? savedLoop() : DeckLoopState{};
    if ((previousLoop.state == looping || previousLoop.state == loopResizing) && stream.grid.bpm > 0) {
        // The loop can start or shrink while a seek is being decoded or
        // waiting for phase. Keep the current head if the seek no longer fits.
        const auto start = previousLoop.start * stream.rate;
        const auto end = rebuildLoop ? start + previousLoop.activeBars * 240.0 * stream.rate / stream.grid.bpm
                                     : loopEnd;
        const bool resizingGrid = previousLoop.state == loopResizing && stream.request.song.loop.state == loopResizing;
        if (end <= stream.length && (stream.target < start || (!resizingGrid && stream.target >= end))) {
            finishedRequest.store(stream.request.id, std::memory_order_release);
            retirePending();
            return;
        }
    }
    commitSequence.fetch_add(1, std::memory_order_acq_rel);
    if (live && mode == selection) rememberSong(phase);
    const bool replaceSlices = mode == selection || stream.gridSource != streams[current].gridSource;
    switchStream(index, syncSpeed, liveSeek(mode) && gain > 0);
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
    if (mode == rewind) {
        resetLoop();
        loopDownbeat = std::numeric_limits<double>::quiet_NaN();
    } else if (rebuildLoop) restoreLoop(previousLoop);
    if (mode == catalogRefresh) restoreLoop(stream.request.song.loop);
    applyEnd(liveSeek(mode));
    buffering.store(false, std::memory_order_release);
    appliedTrack.store(stream.request.track, std::memory_order_release);
    durationSeconds.store(static_cast<double>(stream.length) / stream.rate, std::memory_order_release);
    positionSeconds.store(cursor / stream.rate, std::memory_order_release);
    publishGrid(stream);
    finishedRequest.store(stream.request.id, std::memory_order_release);
    stream.state.store(active, std::memory_order_release);
    if (replaceSlices || mode == rewind) updateSliceLoop(replaceSlices);
    lastLeft = lastRight = 0;
    commitSequence.fetch_add(1, std::memory_order_release);
}
void Deck::applyEnd(bool wrap) noexcept {
    auto& stream = streams[current];
    // A valid queued resize can run out of audio before its downbeat.
    // It still owns the return to the anchor, even after restoring the song.
    bool atEnd = cursor >= stream.length && loopState.load(std::memory_order_relaxed) != loopResizing;
    if (atEnd && wrap && playing.load(std::memory_order_relaxed)) {
        // Read-ahead for an end seek already continues with the start of the file.
        cursor = 0;
        stream.sourceZero += stream.length;
        atEnd = false;
    }
    ended.store(atEnd, std::memory_order_release);
    if (atEnd) {
        setPlaying(false);
        launchPending = false;
    }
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
    if (value && ended.load(std::memory_order_relaxed)) {
        // EOF describes the outgoing head until render commits the seek.
        const auto track = appliedTrack.load(std::memory_order_relaxed);
        const bool seekingBack = requested.id != finishedRequest.load(std::memory_order_acquire) &&
            requested.track == track && requested.seconds < durationSeconds.load(std::memory_order_relaxed);
        if (!seekingBack) request(track, std::max(0.0, cueSeconds.load(std::memory_order_relaxed)), restart);
    }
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
bool Deck::Stream::primeHead(int index, double position, std::uint64_t ahead) noexcept {
    if (position < 0 || position >= length) return false;
    const auto frame = static_cast<std::int64_t>(std::floor(position));
    const auto prime = sourceZero + frame - history / 2;
    if (prime < 0 || static_cast<std::uint64_t>(prime) < released.load(std::memory_order_relaxed) ||
        static_cast<std::uint64_t>(prime) + history + ahead > written.load(std::memory_order_acquire))
        return false;
    const auto offset = static_cast<std::size_t>(prime) & (capacity - 1);
    sinc[index].reset(ring[0].data() + offset, ring[1].data() + offset, position - frame);
    read[index] = static_cast<std::uint64_t>(prime) + history;
    return true;
}
bool Deck::snap(Stream& stream, double error) noexcept {
    const auto target = cursor + error * 60 * stream.rate / stream.grid.bpm;
    if (std::abs(target - cursor) < 1 || std::abs(error) < 0.002) return true;
    // A loop boundary need not be beat-aligned. Retry at the next beat rather
    // than wrapping the target onto the wrong phase or emitting a silent fade.
    const auto fadeInput = mirror + static_cast<std::uint64_t>(0.012 * stream.rate);
    if (stream.read[stream.head] + fadeInput > stream.written.load(std::memory_order_acquire) ||
        !stream.primeHead(stream.head ^ 1, target, fadeInput)) return false;
    stream.head ^= 1;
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
        // by a fractional source frame every pass. The worker's original
        // anchor remains primed if the requested history isn't published.
        if (target != anchor && !next.primeHead(0, target, mirror)) target = anchor;
        sourceBefore = outgoing.beatAt(cursor);
        switchStream(index, speed, true);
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
    if (state == loopOff || !playing.load(std::memory_order_relaxed)) return loopUnchanged;
    // At EOF there is no playable launch cursor. Let the active loop return
    // (or exit) first, even if Play was pressed while waiting for the downbeat.
    if (launchPending && (state == loopArmed || cursor < streams[current].length)) return loopUnchanged;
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
        // The shared clock keeps advancing after the source stalls at EOF.
        // Only a moving head has a subdivision phase worth preserving.
        auto matchingBeat = beat + phase;
        if (cursor < stream.length) {
            const auto sourceBeat = stream.beatAt(cursor);
            matchingBeat = period > oldPeriod
                ? matchingBeat - std::remainder(matchingBeat - sourceBeat, oldPeriod) : sourceBeat;
        }
        auto offset = std::remainder(matchingBeat - stream.beatAt(anchor), period);
        if (offset < 0) offset += period;
        target += offset * 60 * stream.rate / stream.grid.bpm;
    }
    if (target >= (downbeat ? loopEndFor(bars) : loopEnd)) target = anchor;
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
void Deck::render(float* left, float* right) noexcept {
    if (tracks.empty()) {
        std::fill_n(left, blockFrames, 0.0f);
        std::fill_n(right, blockFrames, 0.0f);
        return;
    }
    if (pending >= 0 && (cancelled(streams[pending].request.id) ||
                         streams[pending].failed.load(std::memory_order_acquire))) retirePending();
    for (int index = 0; index < static_cast<int>(streams.size()); ++index) {
        int expected = ready;
        if (!streams[index].state.compare_exchange_strong(expected, held, std::memory_order_acq_rel)) continue;
        if (cancelled(streams[index].request.id) || streams[index].failed.load(std::memory_order_acquire))
            streams[index].state.store(retired, std::memory_order_release);
        else {
            retirePending();
            pending = index;
            matchedFadeFrames = 0;
        }
    }
    const double blockSeconds = blockFrames / outputRate;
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
    const auto blockStartWindow = beatStep * (1 + 0.005 * blockFrames);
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
    for (int frame = 0; frame < blockFrames; ++frame) {
        if (pending >= 0 && (cancelled(streams[pending].request.id) ||
                             streams[pending].failed.load(std::memory_order_acquire))) retirePending();
        const bool playingSeek = pending >= 0 && liveSeek(streams[pending].request.mode) &&
                                 !launchPending && playing.load(std::memory_order_relaxed) &&
                                 cursor < streams[current].length;
        const auto phaseWindow = frame == 0 ? blockStartWindow : beatStep;
        if (pending >= 0) {
            auto& next = streams[pending];
            // Start the blend just ahead of the measured attack, but keep the
            // request and parked cue at the attack itself.
            const bool phraseFade = playingSeek && next.request.mode == phraseJump;
            const auto transition = phraseFade ? std::max(0.0, next.target - phraseFadeFrames(next.rate)) : next.target;
            bool phaseReady = true;
            if ((next.request.mode == cueJump || next.request.mode == beatJump || next.request.mode == phraseJump) &&
                playingSeek && clockValid &&
                syncEnabled.load(std::memory_order_relaxed) && next.grid.bpm > 0 &&
                validSyncSpeed(tempo / next.grid.bpm)) {
                if (phraseFade || matchedFadeFrames == 0) {
                    const auto target = transition < next.length ? transition : 0;
                    const auto period = loopPhasePeriod(activeLoopBars.load(std::memory_order_relaxed));
                    const auto error = std::remainder(globalBeat + phase - next.beatAt(target), period);
                    phaseReady = error >= 0 && error <= phaseWindow;
                    if (phaseReady && !phraseFade) matchedFadeFrames = fadeRemaining;
                } else if (fadeRemaining == 0) {
                    // A loop may wrap at this same phase on every pass. Finish
                    // its blend once, then join the cue where it would be now.
                    const auto advanced = next.target + matchedFadeFrames * next.rate / outputRate * (tempo / next.grid.bpm);
                    if ((loopStart.load(std::memory_order_relaxed) < 0 || advanced < loopEnd) &&
                        next.primeHead(next.head, advanced, mirror))
                        next.target = advanced;
                }
            }
            if (phaseReady && (gain <= 0 || (playingSeek && fadeRemaining == 0)) &&
                (!phraseFade || transition == next.target || next.primeHead(next.head, transition, mirror))) {
                if (phraseFade) next.target = transition;
                commit(pending, phase);
            }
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
        speed = manualSpeed * (1.0 + nudgeDepth * nudge);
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
        const auto written = stream.written.load(std::memory_order_acquire);
        const bool hasData = stream.read[stream.head] + stream.sinc[stream.head].inputFrames() <= written;
        if (launchPending && runRequested && hasData &&
            latestRequest.load(std::memory_order_relaxed) == finishedRequest.load(std::memory_order_acquire)) {
            const auto launch = stream.request.mode == phraseJump && cursor == stream.target &&
                                loopState.load(std::memory_order_relaxed) == loopOff
                ? std::max(0.0, cursor - phraseFadeFrames(stream.rate)) : cursor;
            const auto launchError = activeSync && launch != cursor
                ? std::remainder(globalBeat + phase - stream.beatAt(launch), 1.0) : phaseError;
            if ((!activeSync || (launchError >= 0 && launchError <= phaseWindow)) &&
                (launch == cursor || stream.primeHead(stream.head, launch, mirror))) {
                cursor = launch;
                phaseError = launchError;
                launchPending = false;
                if (clockValid && loopState.load(std::memory_order_relaxed) == loopArmed) {
                    // The loop pass didn't see this downbeat while Play was queued.
                    loopDownbeat = std::ceil((globalBeat - phaseWindow) / 4) * 4;
                    processLoop(globalBeat, phase, tempo, speed, sourceBefore);
                }
            }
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
                phase = std::remainder(phase + nudgeDepth * targetNudge * beatStep, 1.0);
            const auto consumed = stream.read[stream.head];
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
                if (tailRead + tailStream.sinc[tail].inputFrames() <= tailWritten) {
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
    lastClockBeat = globalBeat - beatStep;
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
    if (tracks.empty()) {
        if (key == "index" && value != 0)
            throw std::invalid_argument("Empty loop source has no selectable track");
        return parameter(key);
    }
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
        if (std::abs(value) > maximumPitch) throw std::invalid_argument("Deck pitch must be in [-16, 16]");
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
std::optional<bool> Deck::command(const std::string& action, double value, double seekScale,
                                  const std::optional<std::string>& expectedSongId) {
    if (tracks.empty() || (loopSource && action == "reanalyze")) return false;
    if (expectedSongId) {
        // Plugin holds render ownership across this check and the mutation.
        // Keep accepting hold updates on the audible song while a switch is
        // pending: a failed selection must not strand a nudge or a slice.
        const auto track = appliedTrack.load(std::memory_order_relaxed);
        if (tracks[static_cast<std::size_t>(track - 1)].id != *expectedSongId ||
            (action != "nudge" && action != "slice_release" &&
             requestedTrack.load(std::memory_order_relaxed) != track &&
             latestRequest.load(std::memory_order_relaxed) != finishedRequest.load(std::memory_order_acquire)))
            return false;
    }
    if (!std::isfinite(value)) throw std::invalid_argument("Deck command value must be finite");
    if (action == "nudge" || action == "sync" || action == "loop" || action == "loop_bars") {
        setParameter(action, value);
    } else if (action == "slice_press" || action == "slice_release") {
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
            const auto next = std::clamp(trim + value, -maximumPitch, maximumPitch);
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
        const auto bpm = streams[current].grid.bpm;
        if (!playing.load(std::memory_order_relaxed)) {
            if (value == 0) return false;
            const auto fineStep = bpm > 0 ? 0.25 * 60 / bpm : 0.1;
            return request(appliedTrack.load(std::memory_order_relaxed),
                           value * seekScale * fineStep, jogSeek);
        }
        // A clock or song change can precede the next render's syncActive snapshot.
        if (!syncEnabled.load(std::memory_order_relaxed) || !clockReceived.load(std::memory_order_relaxed) ||
            bpm <= 0 || !validSyncSpeed(targetTempo.load(std::memory_order_relaxed) / bpm)) return false;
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
    } else if (action == "phrase_next" || action == "phrase_previous") {
        return request(appliedTrack.load(std::memory_order_relaxed), action == "phrase_next" ? 1 : -1, phraseJump);
    } else if (action == "rewind") {
        request(appliedTrack.load(std::memory_order_relaxed), 0, rewind);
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
    if (tracks.empty()) {
        result.trackSelect = result.requestedTrackSelect = 0;
        result.loopState = loopStates[loopOff];
        result.ready = false;
        result.state = "empty";
        return result;
    }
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
            result.requestedSeek = result.loading &&
                (requested.mode == seek || requested.mode == rewind || requested.mode == phraseJump) &&
                requested.track == result.trackSelect
                ? std::optional<double>{requested.seconds} : std::nullopt;
            reanalyzing = result.loading && requested.mode == reanalysis
                ? &tracks[static_cast<std::size_t>(requested.track - 1)] : nullptr;
            const auto& waveform = tracks[static_cast<std::size_t>(result.trackSelect - 1)].waveform;
            result.waveform.reset();
            result.waveformDetail.reset();
            result.waveformMarkers.clear();
            result.waveformOverviewMarkers = waveform ? waveform->overviewMarkers : nullptr;
            if (waveform) {
                result.waveform = waveform->overview;
                double start = 0, span = result.duration;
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
                    start = result.duration * first / bins;
                    span = result.duration * count / bins;
                }
                if (!waveform->overview.empty() && waveform->phraseStarts && span > 0) {
                    const auto& markers = *waveform->phraseStarts;
                    const auto first = std::lower_bound(markers.begin(), markers.end(), start);
                    const auto end = std::upper_bound(first, markers.end(), start + span);
                    result.waveformMarkers.reserve(static_cast<std::size_t>(end - first));
                    for (auto marker = first; marker != end; ++marker)
                        result.waveformMarkers.push_back(std::min(1.0, (*marker - start) / span));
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
