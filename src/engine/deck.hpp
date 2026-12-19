#pragma once
#include <juce_audio_basics/juce_audio_basics.h>
#include <juce_audio_formats/juce_audio_formats.h>
#include "ownership.hpp"
#include "analysis_cache.hpp"
#include "stereo_sinc.hpp"
#include <array>
#include <atomic>
#include <cstdint>
#include <limits>
#include <memory>
#include <mutex>
#include <string>
#include <thread>
#include <utility>
#include <vector>
#include <unordered_map>

namespace vcpi {
class Transport;
static_assert(std::atomic<double>::is_always_lock_free && std::atomic<std::uint64_t>::is_always_lock_free,
              "Deck rendering requires lock-free scalar snapshots");
enum LoopState { loopOff, loopArmed, looping, loopResizing, loopExiting };
inline constexpr const char* loopStates[] = {"off", "armed", "looping", "resize queued", "exit queued"};
inline constexpr double unsetCue = -1; // Zero is a valid, explicitly set cue.
struct DeckLoopState {
    LoopState state = loopOff;
    double bars = 16, activeBars = 0;
    double start = 0; // Source seconds.
};
struct DeckSongState {
    double position = 0, cue = unsetCue, pitch = 0, phaseOffset = 0;
    bool sync = true, play = false;
    DeckLoopState loop;
    double pitchBase = 1;
    int gridOctave = 0;
};
struct DeckStatus {
    std::string bankId, trackId, trackTitle, requestedTrackId, state, error, syncError;
    int trackSelect = 1, requestedTrackSelect = 1;
    std::optional<double> requestedSeek;
    std::string loopState, loopError;
    double loopBars = 16, activeLoopBars = 0;
    std::optional<double> loopStartSeconds;
    int sliceCount = 0;
    std::uint64_t requestId = 0;
    std::uint64_t songWraps = 0, armedLoopWraps = 0;
    bool loading = false, ready = true, buffering = false, ended = false, play = false;
    double position = 0, duration = 0, cue = unsetCue, pitch = 0, nudge = 0, phaseOffset = 0;
    double pitchBase = 1;
    int gridOctave = 0;
    bool sync = true, syncActive = false, syncFilter = true;
    double bpm = 0, beatOffset = 0, beatConfidence = 0, playbackSpeed = 1, beatPhaseError = 0;
    std::optional<std::string> waveform; // Three bytes per bin: RMS level, bass share, treble share.
    std::optional<std::pair<std::string, double>> waveformDetail; // Paused window and relative playhead.
    std::vector<double> waveformMarkers; // Phrase starts as fractions of the visible waveform.
    std::shared_ptr<const std::vector<double>> waveformOverviewMarkers; // Whole-song fractions, one per occupied bin.
    std::unordered_map<std::string, DeckSongState> songStates;
    std::unordered_map<std::string, std::optional<double>> songBpms;
    std::string analyzingTrackId;
};

// Readers and ring storage belong to this object until its worker joins.
// render() neither owns nor releases dynamically allocated resources.
// Callers serialize control operations with each other; Plugin uses a control
// mutex. Render-state mutations use its short ownership guard. Catalog edits
// join/prepare off-render and acquire that guard only to publish the change.
class Deck {
public:
    explicit Deck(const std::string& catalog, double outputRate, int blockFrames);
    ~Deck();
    Deck(const Deck&) = delete;
    Deck& operator=(const Deck&) = delete;
    void render(float* left, float* right) noexcept;
    DeckStatus status() const;
    double parameter(const std::string& key) const;
    double setParameter(const std::string& key, double value);
    std::optional<bool> command(const std::string& action, double value = 0, double seekScale = 1,
                                const std::optional<std::string>& expectedSongId = std::nullopt);
    void setClock(double bpm, double beat, double sampledAtSeconds);
    void updateCatalog(const std::string& catalog, Ownership& ownership, const std::vector<Transport*>& transports);
    void reorder(const std::vector<int>& slots);
    int trackCount() const noexcept { return static_cast<int>(tracks.size()); }
    const std::string& bankId() const noexcept { return bank; }
    const std::string& bankPath() const noexcept { return locator; }
private:
    static constexpr std::size_t capacity = 262144, mirror = 512;
    static constexpr int decodeFrames = 4096, history = StereoSinc::history;
    static constexpr int waveformBinBytes = 3;
    enum State { free, preparing, ready, held, active, retired, loopReady };
    enum LoopError { noLoopError, loopTooLong, loopReadFailed };
    enum LoopStep { loopUnchanged, loopWaiting, loopWrapped };
    enum Mode { selection, seek, rewind, cueJump, beatJump, phraseJump, jogSeek, restart, recall, restore,
                reanalysis, gridChange, catalogRefresh };
    enum class GridLoad { cached, analyzeMissing, refresh };
    static bool liveSeek(Mode mode) noexcept {
        return mode == seek || mode == rewind || mode == cueJump || mode == beatJump ||
               mode == phraseJump || mode == jogSeek || mode == catalogRefresh;
    }
    // Atomic scalars keep concurrent status snapshots race-free. Only the
    // render owner writes remembered state, at successful selection commits.
    struct SongMemory {
        std::atomic<double> position{0}, cue{unsetCue}, pitch{0}, phaseOffset{0};
        std::atomic<double> pitchBase{1};
        std::atomic<int> gridOctave{0};
        std::atomic<bool> sync{true}, play{false};
        std::atomic<LoopState> loop{loopOff};
        std::atomic<double> loopBars{16}, activeLoopBars{0};
        std::atomic<double> loopStart{0};
        DeckSongState load() const noexcept;
        void store(const DeckSongState& state) noexcept;
    };
    struct AnalysisMemory {
        // Negative means pending; grids themselves remain worker-owned.
        std::atomic<double> bpm{-1};
    };
    struct Waveform {
        std::string overview, detail;
        std::shared_ptr<const std::vector<double>> phraseStarts;
        std::shared_ptr<const std::vector<double>> overviewMarkers;
    };
    struct Track {
        std::string id, path, title;
        std::optional<double> bpmHint;
        double loopBpm = 0; // Recorded takes already start at beat zero.
        std::optional<BeatAnalysis> grid;
        std::shared_ptr<BeatAnalysisCache> gridSource;
        std::optional<Waveform> waveform;
        std::unique_ptr<SongMemory> memory = std::make_unique<SongMemory>();
        std::unique_ptr<AnalysisMemory> analysis = std::make_unique<AnalysisMemory>();
    };
    struct Catalog {
        std::string bank, locator;
        std::vector<Track> tracks;
        int initialTrack = 1;
        bool loopSource = false;
        bool syncFilter = true;
        bool analyzeOnLoad = true;
    };
    static Catalog parseCatalog(const juce::var& catalog);
    struct Request {
        std::uint64_t id = 0;
        int track = 1;
        double seconds = 0;
        Mode mode = selection;
        DeckSongState song;
    };
    struct Stream {
        std::atomic<int> state{free};
        Request request;
        std::unique_ptr<juce::AudioFormatReader> reader;
        std::shared_ptr<const BeatAnalysisCache> gridSource;
        std::array<std::vector<float>, 2> ring;
        std::array<StereoSinc, 2> sinc;
        std::array<std::uint64_t, 2> read{};
        std::atomic<std::uint64_t> released{0}, written{0};
        std::size_t capacity = 0;
        std::uint64_t retain = 0;
        std::int64_t sourceZero = 0;
        int head = 0;
        double rate = 0, target = 0;
        BeatAnalysis grid;
        double targetFor(double seconds, const DeckLoopState& loop) const noexcept;
        bool primeHead(int index, double position, std::uint64_t ahead) noexcept;
        double beatAt(double frame) const noexcept {
            return (frame / rate - grid.offset) * grid.bpm / 60;
        }
        juce::int64 length = 0, nextSource = 0;
        std::atomic<bool> failed{false};
    };
    struct WaveformScan;
    struct LoopTrace {
        std::uint64_t wrap, waitFrames;
        double clockBefore, clockAfter, sourceBefore, sourceAfter;
        double phaseBefore, phaseAfter, speedBefore, speedAfter;
        bool synced;
        int afterFrames, afterBufferFrames, peakPhaseFrame;
        double peakPhaseError, minSpeed, maxSpeed, peakClockStepError;
    };
    struct Slice {
        std::array<std::vector<float>, 2> pcm;
        std::int64_t length = 0;
    };
    struct SliceBank {
        std::atomic<int> state{free};
        std::uint64_t revision = 0;
        int count = 0;
        std::array<Slice, deckSliceCount> slices;
    };
    bool prepareSlices();
    void updateSliceLoop(bool replaced = false) noexcept;
    void setSlice(int pad, bool pressed) noexcept;
    void mixSlice(double ratio, float& left, float& right) noexcept;
    bool request(int track, double seconds, Mode mode);
    bool prepare(Stream& stream, const Request& request, Track& track, bool requireGrid, GridLoad load);
    bool prepareAudio(Stream& stream, double target, bool loopReturn = false);
    bool prepareLoop();
    void prepareCatalog(Stream& stream, Request request, std::vector<Track>& entries, bool filter, GridLoad load);
    bool fill(Stream& stream);
    int reclaimStream(Stream& stream) noexcept;
    bool feedStreams();
    bool scanWaveform(WaveformScan& scan);
    std::unique_ptr<juce::AudioFormatReader> openReader(const Track& track, const BeatAnalysisCache& source);
    bool ensureGrid(Track& track, std::uint64_t id, GridLoad load, Stream* stream = nullptr);
    bool analyze(Track& track, juce::AudioFormatReader& reader, std::uint64_t id, BeatAnalysis& grid);
    void unavailable(Track& track, std::uint64_t id);
    void publishGrid(const Stream& stream) noexcept;
    void applyEnd(bool wrap) noexcept;
    void setPlaying(bool value);
    void setManualPitch(double base, double trim) noexcept;
    void setPhase(double value) noexcept;
    void queueSnap(double phaseChange) noexcept;
    bool snap(Stream& stream, double error) noexcept;
    static bool loopRequested(LoopState state) noexcept;
    void setLoop(LoopState state, bool enabled);
    void resetLoop(LoopError error = noLoopError) noexcept;
    DeckLoopState savedLoop() const noexcept;
    void restoreLoop(const DeckLoopState& loop) noexcept;
    double loopEndFor(double bars) const noexcept;
    LoopStep processLoop(double beat, double phase, double tempo, double speed, double& sourceBefore) noexcept;
    LoopStep wrapLoop(double target, double speed, double& sourceBefore) noexcept;
    void logLoopTrace() noexcept;
    void work() noexcept;
    void rememberSong(double phase) noexcept;
    double phraseFadeFrames(double sourceRate) const noexcept;
    void switchStream(int index, double speed, bool crossfade) noexcept;
    void commit(int index, double& phase, bool live = true) noexcept;
    void retirePending() noexcept;
    void retireSeekTail() noexcept;
    void setError(std::uint64_t id, const std::string& error);
    bool cancelled(std::uint64_t id) const noexcept {
        return stopping.load(std::memory_order_acquire) || latestRequest.load(std::memory_order_acquire) != id;
    }
    const double outputRate, maxSourceBlockSeconds, rampStep, pitchStep, nudgeStep;
    const int blockFrames, fadeFrames;
    const float fadeStep;
    const bool phaseSnap;
    std::string bank, locator;
    std::vector<Track> tracks;
    bool loopSource = false;
    // Control-only, one-based indices. Empty maps mean catalog order.
    std::vector<int> slotToTrack, trackToSlot;
    int physicalTrack(int slot) const noexcept {
        return slotToTrack.empty() ? slot : slotToTrack[slot - 1];
    }
    int publicSlot(int track) const noexcept {
        return trackToSlot.empty() ? track : trackToSlot[track - 1];
    }
    bool syncFilter = true; // Control-owned; worker changes only while joined.
    // One playlist pass per load. Only the worker advances it; a successful
    // replacement resets it after joining the worker.
    GridLoad playlistGridLoad = GridLoad::analyzeMissing;
    std::size_t nextPlaylistEntry = 0;
    std::array<Stream, 3> streams;
    std::atomic<int> publishedStream{0}; // Worker must distinguish the current reader from a fading tail.
    juce::AudioBuffer<float> decode{2, decodeFrames};
    juce::AudioFormatManager formats;
    mutable std::mutex controlMutex, errorMutex;
    Request requested;
    std::string lastError;
    std::string analyzingTrackId; // Protected by controlMutex, never read by render().
    std::atomic<std::uint64_t> latestRequest{0}, finishedRequest{0}, commitSequence{0};
    std::atomic<int> requestedTrack{1}, appliedTrack{1};
    std::atomic<bool> stopping{false}, playing{false}, buffering{false}, ended{false};
    std::atomic<double> positionSeconds{0}, durationSeconds{0}, cueSeconds{unsetCue}, pitchTarget{0}, nudgeTarget{0};
    std::atomic<double> phaseOffset{0};
    std::atomic<double> pitchBase{1};
    std::atomic<int> gridOctave{0};
    std::atomic<bool> syncEnabled{true}, syncActive{false};
    std::atomic<double> detectedBpm{0}, detectedOffset{0}, detectedConfidence{0};
    std::atomic<double> sourceRate{0};
    std::atomic<double> playbackSpeed{1}, beatPhaseError{0}, targetTempo{0};
    std::atomic<bool> clockReceived{false};
    std::atomic<LoopState> loopState{loopOff};
    std::atomic<LoopError> loopError{noLoopError};
    std::atomic<double> loopBars{16}, activeLoopBars{0};
    std::atomic<std::uint64_t> songWraps{0}, armedLoopWraps{0};
    // Source-frame anchor, or -1 when the worker should not prepare a return head.
    std::atomic<double> loopStart{-1};
    // Single-slot handoff to the reader worker. Rendering never waits for logging.
    LoopTrace loopTrace{};
    std::atomic<bool> loopTraceReady{false};
    // The render owner publishes phrase bounds under an even revision. The
    // reader fills an unclaimed bank; the render owner only reads held banks.
    std::array<SliceBank, 2> sliceBanks;
    std::atomic<std::uint64_t> sliceRevision{0};
    std::atomic<double> sliceStart{-1}, sliceEnd{0}, sliceBpm{0};
    std::atomic<int> sliceTrack{0}, availableSlices{0};
    std::uint64_t preparedSliceRevision = 0; // Reader worker only.
    std::thread worker;
    // Render-thread-only state, initialized before the worker is started.
    int current = 0, pending = -1, seekTail = -1;
    double cursor = 0, manualSpeed = 1, manualTarget = 1, nudge = 0, gain = 0;
    bool k2NudgeOwned = false;
    // Commands share Plugin's render ownership, never the reader-worker mutex.
    double clockAnchorBeat = 0, clockAnchorTime = 0, nextClockTime = 0, syncSpeed = 1;
    bool clockUpdated = false;
    bool launchPending = false; // Explicit Play is armed until the source and clock phases match.
    bool snapPending = false;
    double phaseHold = 0, snapBeat = 0;
    double loopEnd = 0, loopDownbeat = 0;
    double lastClockBeat = std::numeric_limits<double>::quiet_NaN();
    std::uint64_t loopWaitFrames = 0;
    LoopTrace wrapTrace{};
    int wrapTraceFrames = 0;
    int fadeRemaining = 0;
    int matchedFadeFrames = 0; // Pending jump matched phase this many frames before the fade ends.
    double seekTailRatio = 0;
    int sliceBank = -1, slicePad = -1;
    bool sliceHeld = false;
    StereoSinc sliceSinc;
    std::size_t sliceRead = 0;
    double sliceCursor = 0;
    float sliceMix = 0, sliceLeft = 0, sliceRight = 0;
    float sliceTailLeft = 0, sliceTailRight = 0;
    int sliceRetrigger = 0;
    float lastLeft = 0, lastRight = 0;
};
} // namespace vcpi
