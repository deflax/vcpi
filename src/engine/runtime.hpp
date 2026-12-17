#pragma once
#include "transport.hpp"
#include "output_routing.hpp"
#include <array>
#include <atomic>
#include <cmath>
#include <limits>
#include <memory>
#include <mutex>
#include <thread>
#include <tuple>
#include <utility>
#include <vector>

namespace vcpi {
class CueBuffer;

class TrackRunner {
public:
    TrackRunner(std::shared_ptr<Transport> transport, std::shared_ptr<Plugin> plugin, double sampleRate, int frames);
    ~TrackRunner();
    void setEffects(const std::vector<std::shared_ptr<Plugin>>& effects);
    void attachInput(std::shared_ptr<CueBuffer> input);
    void barrier();
    void wake() noexcept { transport->notify(); }
    void shutdown();
    std::vector<float> renderOnce();
private:
    void run() noexcept;
    void collectMidi(std::uint32_t end);
    [[nodiscard]] const char* process();
    std::shared_ptr<Transport> transport;
    std::shared_ptr<Plugin> instrument;
    std::shared_ptr<CueBuffer> input;
    std::vector<std::shared_ptr<Plugin>> effects;
    double sampleRate;
    int frames;
#if defined(__APPLE__)
    bool macosTrackRealtime = true;
#endif
    Ownership gate;
    std::mutex controls;
    std::atomic<bool> stopping{false};
    std::atomic<std::uint32_t> flushEnd{0};
    std::atomic<std::uint64_t> flushTicket{0}, flushedTicket{0};
    std::uint32_t observedMidi = 0;
    std::uint64_t renderedSequence = 0;
    juce::MidiBuffer midi;
    juce::AudioBuffer<float> block;
    std::thread thread;
};
struct DeviceInfo {
    std::string name;
    int maxOutputChannels = 0, hostapi = 0, index = 0, maxInputChannels = 0;
    std::string hostapiName;
};
std::vector<DeviceInfo> devices();
struct EngineStats {
    bool running = false, streamOpen = false;
    int eligibleTracks = 0;
    int outputIndex = -1, outputChannels = 0, inputChannels = 0;
    std::uint64_t underruns = 0, renderErrors = 0, callbackCount = 0, deadlineMisses = 0;
    double lastCallbackMs = 0.0, peakCallbackMs = 0.0, blockPeriodMs = 0.0;
    float outputPeak = 0.0f;
    std::string backendLabel, outputName;
    RealtimeStats realtime;
};
class Engine {
    static constexpr std::size_t trackCount = OutputRouting::trackCount;
    static constexpr std::size_t masterBus = trackCount, cueBus = trackCount + 1;
    using BusOwners = std::array<std::shared_ptr<CueBuffer>, trackCount + 2>;
public:
    using EqGains = std::array<double, 3>; // low, mid, high in dB
    using MixerSettings = std::tuple<double, bool, bool, EqGains, bool, double>;
    Engine(double sampleRate, int frames);
    ~Engine();
    void setSharedSignals(std::shared_ptr<std::uint64_t> signals);
    void attach(int index, std::shared_ptr<Transport> transport, double gain, bool muted, bool solo,
                const EqGains& eq, bool enabled, double delayMs);
    void setTrack(int index, double gain, bool muted, bool solo);
    void setMasterGain(double gain);
    void setMixer(const std::array<MixerSettings, trackCount>& mixing, double masterGain);
    void setMasterEffects(const std::vector<std::shared_ptr<Plugin>>& effects);
    void attachCue(std::shared_ptr<CueBuffer> buffer);
    void attachOutputBuses(const std::map<int, std::string>& paths);
    void setOutputDelays(const std::map<int, double>& delays);
    void setCue(int index, double gain, double mix, std::uint64_t sequence);
    void start(int deviceIndex, const std::string& deviceName, const std::string& backend, OutputRouting routes,
               CaptureSources capture = {});
    void setOutputChannels(OutputRouting routes);
    void stop();
    void shutdown();
    void barrier();
    EngineStats stats();
    using TrackPeaks = std::array<float, trackCount>;
    TrackPeaks trackPeaks() const noexcept;
    std::pair<TrackPeaks, TrackPeaks> routePeaks() const noexcept;
    float masterPeak() const noexcept;
    std::vector<float> renderBlock(OutputRouting routes, std::optional<double> outputRate);
private:
    static constexpr std::size_t commandCapacity = 128;
    enum class CommandType { Attach, Track, MasterGain, Mixer, OutputBuses, OutputDelays, CueRoute, OutputChannels, Barrier };
    struct TrackSample {
        float left, right;
        bool valid;
    };
    struct EqCoefficients {
        double db = 0;
        double b0 = 1, b1 = 0, b2 = 0, a1 = 0, a2 = 0;
    };
    using Eq = std::array<EqCoefficients, 3>;
    struct EqMemory {
        double s1 = 0, s2 = 0;
        float process(float sample, const EqCoefficients& c) noexcept {
            // A bad sample must not corrupt the recursive state for later frames.
            if (!std::isfinite(sample)) sample = 0.0f;
            const double out = c.b0 * sample + s1;
            s1 = c.b1 * sample - c.a1 * out + s2;
            s2 = c.b2 * sample - c.a2 * out;
            return std::abs(out) <= std::numeric_limits<float>::max() ? static_cast<float>(out) : 0.0f;
        }
        void clearTiny() noexcept;
    };
    struct MixerTrack {
        float gain = 1.0f;
        bool muted = false, solo = false, enabled = true;
        Eq eq{};
    };
    struct Command {
        CommandType type = CommandType::Barrier;
        int index = 0;
        Transport* transport = nullptr;
        float gain = 1.0f;
        bool muted = false, solo = false, enabled = true;
        std::uint64_t ticket = 0;
        std::array<MixerTrack, trackCount> mixerTracks{};
        Eq attachEq{};
        bool disarmCue = false;
        float cueMix = 0.0f;
        std::uint64_t cueSequence = 0;
        OutputRouting routes{};
        std::array<int, trackCount + 2> delayFrames{};
    };
    struct PeakWindow {
        // Only the render owner advances the two sample-clock buckets.
        int elapsed = 0;
        float current = 0, previous = 0;
        static_assert(std::atomic<float>::is_always_lock_free, "Live meters must be lock free");
        std::atomic<float> published{0};
        template<typename Process> void accumulate(int frames, int bucketFrames, Process process) noexcept;
        void advance(int count, int bucketFrames) noexcept;
        void push(float peak, int bucketFrames) noexcept;
        void silence(int frames, int bucketFrames) noexcept;
        void publish() noexcept;
        void reset() noexcept;
    };
    struct Track {
        Transport* transport = nullptr;
        float gain = 1.0f;
        bool muted = false, solo = false, enabled = true;
        bool failureReported = false;
        bool eligible = false;
        bool filterInterrupted = false;
        PeakWindow meter, cueMeter, directMeter;
        AudioDelay<TrackSample> delay;
        Eq eq{};
        std::array<std::array<EqMemory, 2>, 3> eqMemory{};
        void applyEq(const Eq& next) noexcept;
        void filter(float* left, float* right, int frames) noexcept;
    };
    void submitControl(const Command& command);
    void submitTrackControl(Command& command, const std::array<double, trackCount>& delays);
    void applyControls() noexcept;
    void updateEligibility() noexcept;
    void resetPeaks() noexcept;
    void resetSource(std::size_t index) noexcept;
    void resetOutput(std::size_t index) noexcept;
    void applyOutputChannels(const OutputRouting& routes) noexcept;
    void resetBuses() noexcept;
    void publishBuses(BusOwners&& next, bool disarmCue);
    void reconcileRetained();
    void prepareOutput(OutputFormat format);
    float renderCueOutput(float* output, int channels, StereoChannels pair) noexcept;
    float renderGraph(float* output, int channels, const OutputRouting& routes) noexcept;
    void render(float* output, int channels, const OutputRouting& routes, const float* input = nullptr) noexcept;
    void stopUnlocked();
    void checkOperational() const;
    void recordTiming(std::uint64_t elapsed) noexcept;
    [[noreturn]] void ownershipFailure(PaError error, const char* operation);
    static int callback(const void*, void*, unsigned long, const PaStreamCallbackTimeInfo*, PaStreamCallbackFlags, void*) noexcept;
    static void validateTrack(int index);
    static std::size_t outputSlot(int role);
    static float validateGain(double gain);
    Eq prepareEq(const EqGains& gains, const Eq& previous) const;
    const double sampleRate;
    const int frames;
    const int peakBucketFrames;
    std::mutex controls;
    std::array<Track, trackCount> tracks{};
    std::array<double, trackCount> trackDelaysMs{}; // Control thread, before normalization.
    std::array<AudioDelay<Stereo>, trackCount + 2> outputDelays{};
    // Lifetimes retained/reclaimed only by the control thread after callback ACK.
    std::array<std::shared_ptr<Transport>, trackCount> retained{};
    std::vector<std::shared_ptr<Transport>> pendingRetirement;
    std::vector<std::shared_ptr<Plugin>> masterEffects;
    std::array<Command, commandCapacity> commands{};
    std::atomic<std::uint32_t> commandWrite{0}, commandRead{0};
    std::atomic<std::uint64_t> acknowledged{0};
    std::uint64_t nextTicket = 0;
    float masterGain = 1.0f;
    // The callback borrows the mappings. Retain both sets through the ACK
    // so even a timed-out control cannot unmap data the callback may still use.
    BusOwners retainedBuses{}, pendingBuses{};
    std::array<CueBuffer*, trackCount + 2> buses{};
    bool legacyCue = false;
    int cueIndex = -1;
    std::uint64_t cueSequence = 0;
    float cueGain = 0.0f, cueMix = 0.0f;
    std::vector<float> cueScratch;
    PeakWindow masterMeter;
    std::vector<float> left, right, trackLeft, trackRight;
    juce::MidiBuffer masterMidi;
    PaStream* stream = nullptr;
    std::optional<PortAudioSession> outputSession;
    // Immutable until the stream's callback is known to have stopped.
    DeviceChannels deviceChannels{};
    CaptureRouting capture;
    OutputRouting outputRoutes{};
    OutputFormat outputFormat;
    // Alternate-rate cue-only clock: one stereo graph block plus its preceding frame.
    std::vector<float> cueBlock;
    double cuePosition = 0;
    std::atomic<bool> running{false};
    // The binding's buffer export stays live through shutdown in ~Engine().
    std::shared_ptr<std::uint64_t> sharedSignals;
    RealtimeRecord realtime;
    std::uint64_t realtimeStart = 0;
    enum class Failure : std::uint32_t { None, Timeout, Ownership };
    static_assert(std::atomic<Failure>::is_always_lock_free, "Output failure latch must be lock free");
    std::atomic<Failure> failure{Failure::None};
    bool closed = false;
    std::atomic<int> eligibleTracks{0};
    std::atomic<std::uint64_t> underruns{0}, renderErrors{0}, callbackCount{0}, deadlineMisses{0}, lastCallbackNs{0}, peakCallbackNs{0};
    std::atomic<std::uint32_t> outputPeakBits{0};
    std::string backendLabel, outputName;
    int outputIndex = -1;
};
} // namespace vcpi
