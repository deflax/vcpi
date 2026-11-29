#pragma once
#include <juce_audio_basics/juce_audio_basics.h>
#include <juce_audio_formats/juce_audio_formats.h>
#include "ownership.hpp"
#include "analysis_cache.hpp"
#include "stereo_sinc.hpp"
#include <array>
#include <atomic>
#include <cstdint>
#include <memory>
#include <mutex>
#include <string>
#include <thread>
#include <vector>
#include <unordered_map>

namespace vcpi {
static_assert(std::atomic<double>::is_always_lock_free && std::atomic<std::uint64_t>::is_always_lock_free,
              "Deck rendering requires lock-free scalar snapshots");
struct DeckSongState {
    double position = 0, cue = 0, pitch = 0, phaseOffset = 0;
    bool sync = true, play = false;
};
struct DeckStatus {
    std::string bankId, trackId, trackTitle, requestedTrackId, state, error, syncError;
    int trackSelect = 1, requestedTrackSelect = 1;
    std::string loopState, loopError;
    int loopBars = 16, activeLoopBars = 0;
    std::optional<double> loopStartSeconds;
    std::uint64_t requestId = 0;
    std::uint64_t songWraps = 0, armedLoopWraps = 0;
    bool loading = false, ready = true, buffering = false, ended = false, play = false;
    double position = 0, duration = 0, cue = 0, pitch = 0, nudge = 0, phaseOffset = 0;
    bool sync = true, syncActive = false, syncFilter = true;
    double bpm = 0, beatOffset = 0, beatConfidence = 0, playbackSpeed = 1, beatPhaseError = 0;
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
    explicit Deck(const std::string& catalog, double outputRate);
    ~Deck();
    Deck(const Deck&) = delete;
    Deck& operator=(const Deck&) = delete;
    void render(float* left, float* right, int frames) noexcept;
    DeckStatus status() const;
    double parameter(const std::string& key) const;
    double setParameter(const std::string& key, double value);
    void command(const std::string& action, double value = 0);
    void setClock(double bpm, double beat, double sampledAtSeconds);
    void updateCatalog(const std::string& catalog, Ownership& ownership);
    int trackCount() const noexcept { return static_cast<int>(tracks.size()); }
    const std::string& bankId() const noexcept { return bank; }
    const std::string& bankPath() const noexcept { return locator; }
private:
    static constexpr std::size_t capacity = 262144, mirror = 512;
    static constexpr int decodeFrames = 4096, history = StereoSinc::history;
    enum State { free, preparing, ready, held, active, retired, loopReady };
    enum LoopState { loopOff, loopArmed, looping, loopResizing, loopExiting };
    enum LoopError { noLoopError, loopTooLong, loopReadFailed };
    enum Mode { selection, seek, restart, recall, restore, reanalysis };
    // Atomic scalars keep concurrent status snapshots race-free. Only the
    // render owner writes remembered state, at successful selection commits.
    struct SongMemory {
        std::atomic<double> position{0}, cue{0}, pitch{0}, phaseOffset{0};
        std::atomic<bool> sync{true}, play{false};
        DeckSongState load() const noexcept;
        void store(const DeckSongState& state) noexcept;
    };
    struct AnalysisMemory {
        // Negative means pending; grids themselves remain worker-owned.
        std::atomic<double> bpm{-1};
        std::atomic<bool> force{false};
    };
    struct Track {
        std::string id, path, title;
        std::optional<double> bpmHint;
        std::optional<BeatAnalysis> grid;
        std::shared_ptr<BeatAnalysisCache> gridSource;
        std::unique_ptr<SongMemory> memory = std::make_unique<SongMemory>();
        std::unique_ptr<AnalysisMemory> analysis = std::make_unique<AnalysisMemory>();
    };
    struct Catalog {
        std::string bank, locator;
        std::vector<Track> tracks;
        int initialTrack = 1;
        bool syncFilter = true;
        LoopState loop = loopOff;
        int loopBars = 16, activeLoopBars = 0;
        double loopStartSeconds = 0;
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
        juce::int64 length = 0, nextSource = 0;
        std::atomic<bool> failed{false};
    };
    void request(int track, double seconds, Mode mode);
    bool prepare(Stream& stream, const Request& request, Track& track, bool requireGrid = false);
    bool prepareAudio(Stream& stream, double target);
    bool prepareLoop();
    void prepareCatalog(Stream& stream, Request request, std::vector<Track>& entries, bool filter);
    bool fill(Stream& stream);
    bool feedStreams();
    std::unique_ptr<juce::AudioFormatReader> openReader(const Track& track);
    bool ensureGrid(Track& track, std::uint64_t id, juce::AudioFormatReader* reader = nullptr);
    bool analyze(Track& track, juce::AudioFormatReader& reader, std::uint64_t id, BeatAnalysis& grid);
    void unavailable(Track& track, std::uint64_t id);
    void publishGrid(const Stream& stream) noexcept;
    void setPlaying(bool value);
    void setPhase(double value) noexcept;
    void queueSnap(double phaseChange) noexcept;
    bool snap(Stream& stream, double error) noexcept;
    static bool loopRequested(LoopState state) noexcept;
    void setLoop(LoopState state, bool enabled);
    void resetLoop(LoopError error = noLoopError) noexcept;
    double loopEndFor(int bars) const noexcept;
    bool processLoop(double beat, double speed) noexcept;
    bool wrapLoop(double target, double speed) noexcept;
    void work() noexcept;
    void rememberSong(double phase) noexcept;
    void commit(int index, double& phase, bool live = true) noexcept;
    void retirePending() noexcept;
    void retireSeekTail() noexcept;
    void setError(std::uint64_t id, const std::string& error);
    bool cancelled(std::uint64_t id) const noexcept;
    const double outputRate, rampStep, pitchStep, nudgeStep;
    const int fadeFrames;
    const float fadeStep;
    const bool phaseSnap;
    std::string bank, locator;
    std::vector<Track> tracks;
    bool syncFilter = true; // Control-owned; worker changes only while joined.
    std::array<Stream, 3> streams;
    juce::AudioBuffer<float> decode{2, decodeFrames};
    juce::AudioFormatManager formats;
    mutable std::mutex controlMutex, errorMutex;
    Request requested;
    std::string lastError;
    std::string analyzingTrackId; // Protected by controlMutex, never read by render().
    std::atomic<std::uint64_t> latestRequest{0}, finishedRequest{0}, commitSequence{0};
    std::atomic<int> requestedTrack{1}, appliedTrack{1};
    std::atomic<bool> stopping{false}, playing{false}, buffering{false}, ended{false};
    std::atomic<double> positionSeconds{0}, durationSeconds{0}, cueSeconds{0}, pitchTarget{0}, nudgeTarget{0};
    std::atomic<double> phaseOffset{0};
    std::atomic<bool> syncEnabled{true}, syncActive{false};
    std::atomic<double> detectedBpm{0}, detectedOffset{0}, detectedConfidence{0};
    std::atomic<double> sourceRate{0};
    std::atomic<double> playbackSpeed{1}, beatPhaseError{0}, targetTempo{0};
    std::atomic<bool> clockReceived{false};
    std::atomic<LoopState> loopState{loopOff};
    std::atomic<LoopError> loopError{noLoopError};
    std::atomic<int> loopBars{16}, activeLoopBars{0};
    std::atomic<std::uint64_t> songWraps{0}, armedLoopWraps{0};
    // Source-frame anchor, or -1 when the worker should not prepare a return head.
    std::atomic<double> loopStart{-1};
    std::thread worker;
    // Render-thread-only state, initialized before the worker is started.
    int current = 0, pending = -1, seekTail = -1;
    double cursor = 0, pitch = 0, nudge = 0, gain = 0;
    // Commands share Plugin's render ownership, never the reader-worker mutex.
    double clockAnchorBeat = 0, clockAnchorTime = 0, nextClockTime = 0, syncSpeed = 1;
    bool clockUpdated = false;
    bool launchPending = false; // Explicit Play is armed until the source and clock phases match.
    bool snapPending = false;
    double phaseHold = 0, snapBeat = 0;
    double loopEnd = 0, loopDownbeat = 0;
    int fadeRemaining = 0;
    double seekTailRatio = 0;
    float lastLeft = 0, lastRight = 0;
};
} // namespace vcpi
