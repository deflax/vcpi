#pragma once
#include <portaudio.h>
#include <atomic>
#include <cstddef>
#include <cstdint>
#include <memory>
#include <mutex>
#include <string>

namespace vcpi {
// Single producer (write/reset), single consumer (read), possibly in different
// processes. The creator exclusively creates the file; its caller owns unlink.
class CueBuffer {
public:
    CueBuffer(const std::string& path, int frames, bool create);
    ~CueBuffer();
    CueBuffer(const CueBuffer&) = delete;
    CueBuffer& operator=(const CueBuffer&) = delete;
    void reset() noexcept;
    // Null inputs are silent. Master samples are already interleaved stereo.
    void write(int frames, const float* left, const float* right, float cueGain,
               const float* master, float masterGain) noexcept;
    void read(float* interleaved, unsigned long frames, int channels, double ratio) noexcept;
private:
    struct Header;
    using Slot = std::atomic<std::uint64_t>;
    Header* header = nullptr;
    Slot* slots = nullptr;
    std::size_t mappedBytes = 0;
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
    int channels = 0;
};
// Owns the PortAudio session in the dedicated cue process, never in the master.
class CueOutput {
public:
    CueOutput(std::shared_ptr<CueBuffer> buffer, double masterRate, int frames);
    ~CueOutput();
    void start(int deviceIndex, const std::string& expectedName);
    void stop();
    CueOutputStats stats();
private:
    static int callback(const void*, void*, unsigned long, const PaStreamCallbackTimeInfo*, PaStreamCallbackFlags, void*) noexcept;
    void stopUnlocked();
    void checkOwnership() const;
    std::shared_ptr<CueBuffer> buffer;
    const double masterRate;
    const int frames;
    std::mutex controls;
    PaStream* stream = nullptr;
    bool initialized = false, ownershipLost = false;
    // Immutable between stream start and proven callback termination.
    int channels = 0;
    double sampleRate = 0, ratio = 1;
    std::atomic<std::uint64_t> callbacks{0};
};
} // namespace vcpi
