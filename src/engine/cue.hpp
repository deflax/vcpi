#pragma once
#include "output_routing.hpp"
#include <atomic>
#include <cstddef>
#include <cstdint>
#include <cstring>
#include <memory>
#include <mutex>
#include <string>
#include <utility>
#include <vector>

namespace vcpi {
// Single producer (write/reset), single consumer (read), possibly in different
// processes. The creator exclusively creates the file; its caller owns unlink.
class CueBuffer {
public:
    CueBuffer(const std::string& path, int frames, bool create);
    ~CueBuffer();
    CueBuffer(const CueBuffer&) = delete;
    CueBuffer& operator=(const CueBuffer&) = delete;
    const std::string& filePath() const noexcept { return path; }
    void reset() noexcept;
    // Finished, clamped output, either interleaved or planar.
    void writeMix(int frames, const float* left, const float* right, int stride) noexcept;
    // Generate a standalone send in place so the same tap can feed either
    // device channels or this ring. Commit the entire block together.
    template<typename SampleAt> void writeFrames(unsigned long frames, SampleAt sampleAt) noexcept {
        if (!frames) return;
        const auto begin = header->committed.load(std::memory_order_relaxed);
        const auto end = begin + frames;
        header->reserved.store(end, std::memory_order_relaxed);
        // If a reader sees *any* overwritten slot, its trailing acquire fence must
        // also see this reservation, even before the whole write is committed.
        std::atomic_thread_fence(std::memory_order_release);
        for (unsigned long i = frames > capacity ? frames - capacity : 0; i < frames; ++i) {
            const Stereo sample = sampleAt(i);
            std::uint64_t bits;
            std::memcpy(&bits, &sample, sizeof(bits));
            slots[(begin + i) & (capacity - 1)].store(bits, std::memory_order_relaxed);
        }
        header->committed.store(end, std::memory_order_release);
    }
    // The caller clears any unused channels once, before reading all pairs.
    void read(float* interleaved, unsigned long frames, int channels, double ratio,
              StereoChannels pair) noexcept;
    void writeCapture(const float* interleaved, unsigned long frames, int channels, StereoChannels pair) noexcept;
    void readCapture(float* left, float* right, unsigned long frames) noexcept;
private:
    void readStereo(float* left, float* right, unsigned long frames, int stride, double ratio) noexcept;
    // No process-local pointers in the mapping. Absolute producer-frame
    // positions and atomic stereo pairs allow a writer to lap a stalled reader.
    static constexpr std::uint64_t cueMagic = 0x5643504943554531ULL; // VCPI CUE1
    struct alignas(64) Header {
        std::uint64_t magic = cueMagic, frames, bytes;
        std::atomic<std::uint64_t> reserved{0}, committed{0}, resetFloor{0};
    };
    using Slot = std::atomic<std::uint64_t>;
    Header* header = nullptr;
    Slot* slots = nullptr;
    std::size_t mappedBytes = 0;
    const std::string path;
    const int blockSize;
    const std::uint64_t capacity;
    // Consumer-local interpolation and clock tracking state.
    std::uint64_t cursor = 0, observedReset = 0;
    double fraction = 0.0, filteredError = 0.0;
    bool primed = false;
};

struct CueOutputStats {
    bool active = false;
    std::uint64_t callbacks = 0;
    double sampleRate = 0;
    int channels = 0, inputChannels = 0;
    double blockPeriodMs = 0;
};
// One PortAudio stream and one clock per independent device.
class MultiOutput {
public:
    using Sources = std::vector<std::pair<std::shared_ptr<CueBuffer>, ChannelPair>>;
    MultiOutput(Sources sources, double masterRate, int frames, CaptureSources capture = {});
    ~MultiOutput();
    void start(int deviceIndex, const std::string& expectedName, const std::string& backend);
    void stop();
    CueOutputStats stats();
    std::pair<std::vector<float>, int> renderBlock();
    void captureBlock(const float* interleaved, int frames, int channels);
protected:
    void startDevice(const std::string& expectedName, const std::string& backend,
                     std::optional<ChannelPair> singlePair);
private:
    static int callback(const void*, void*, unsigned long, const PaStreamCallbackTimeInfo*, PaStreamCallbackFlags, void*) noexcept;
    void read(float* output, unsigned long count, int width, double step) noexcept;
    void stopUnlocked();
    void checkOwnership() const;
    struct Input {
        std::shared_ptr<CueBuffer> buffer;
        StereoChannels pair;
    };
    std::vector<Input> inputs;
    int minimumWidth = 0;
    CaptureRouting capture;
    const double masterRate;
    const int frames;
    std::mutex controls;
    PaStream* stream = nullptr;
    std::optional<PortAudioSession> outputSession;
    bool ownershipLost = false;
    // Immutable between stream start and proven callback termination.
    DeviceChannels channels{};
    double sampleRate = 0, ratio = 1;
    double blockPeriodMs = 0;
    std::atomic<std::uint64_t> callbacks{0};
};

class CueOutput final : public MultiOutput {
public:
    CueOutput(std::shared_ptr<CueBuffer> buffer, double rate, int frames)
        : MultiOutput({{std::move(buffer), {1, 2}}}, rate, frames) {}
    void start(int, const std::string& name, ChannelPair pair, const std::string& backend) {
        startDevice(name, backend, pair);
    }
};
} // namespace vcpi
