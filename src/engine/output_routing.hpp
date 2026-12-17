#pragma once
#include <portaudio.h>
#include <algorithm>
#include <array>
#include <cmath>
#include <map>
#include <memory>
#include <optional>
#include <stdexcept>
#include <string>
#include <utility>
#include <vector>

namespace vcpi {
using ChannelPair = std::array<int, 2>; // Public device-local channels are one-based.
using DirectChannels = std::map<int, ChannelPair>;
class CueBuffer;
using CaptureSources = std::vector<std::pair<std::shared_ptr<CueBuffer>, ChannelPair>>;
struct Stereo { float left, right; };

// The control thread stages storage before publishing the command. Swap
// only on the render thread, never allocate or free there. Value-initialized
// frames are silence (and for track audio, a gap in the input timeline).
template<typename Frame>
class AudioDelay {
public:
    bool active() const noexcept { return !samples.empty(); }
    void prepare(int count) {
        if (static_cast<int>(samples.size()) != count) staged.resize(count);
    }
    bool configure(int count) noexcept {
        if (static_cast<int>(samples.size()) == count) return false;
        samples.swap(staged);
        reset();
        return true;
    }
    void reset() noexcept {
        // Invalidate even a two-second history in constant time.
        cursor = 0;
        priming = static_cast<int>(samples.size());
    }
    Frame push(Frame input) noexcept {
        if (!active()) return input;
        auto& slot = samples[cursor];
        const auto result = priming ? Frame{} : slot;
        if (priming) --priming;
        slot = input;
        if (++cursor == static_cast<int>(samples.size())) cursor = 0;
        return result;
    }
private:
    std::vector<Frame> samples, staged;
    int cursor = 0, priming = 0;
};

struct StereoChannels {
    int left = -1, right = -1; // Callback offsets; -1 disables the role.
    bool active() const noexcept { return left >= 0; }
    int width() const noexcept { return 1 + std::max(left, right); }
    void requireSeparate(StereoChannels other) const {
        if (active() && other.active() && (left == other.left || left == other.right ||
                                          right == other.left || right == other.right))
            throw std::invalid_argument("Output channels must not overlap");
    }
    static StereoChannels offsets(ChannelPair pair) noexcept {
        return {pair[0] - 1, pair[1] - 1};
    }
    static StereoChannels from(ChannelPair pair) {
        if (pair[0] < 1 || pair[1] < 1 || pair[0] == pair[1])
            throw std::invalid_argument("Select two distinct, positive audio channels");
        return offsets(pair);
    }
};
// A stream's capture fan-out is fixed until its callback has stopped.
class CaptureRouting {
public:
    CaptureRouting() = default;
    explicit CaptureRouting(CaptureSources sources);
    int minimumWidth() const noexcept { return width; }
    void requireSeparate(const std::string& path) const;
    void reset() const noexcept;
    void write(const float* input, unsigned long frames, int channels) const noexcept;
private:
    CaptureSources sources;
    int width = 0;
};
enum class OutputRole { master, cueClock, cueReader };
struct OutputRouting {
    static constexpr std::size_t trackCount = 16;
    StereoChannels master{0, 1}, cue{};
    std::array<StereoChannels, trackCount> direct{};
    bool cueOnly() const noexcept {
        return !master.active() && cue.active() &&
               std::none_of(direct.begin(), direct.end(), [](auto pair) { return pair.active(); });
    }
    OutputRole role() const noexcept { return cueOnly() ? OutputRole::cueClock : OutputRole::master; }
    int minimumWidth(int fallback = 2) const noexcept {
        int width = std::max({fallback, master.width(), cue.width()});
        for (auto pair : direct) width = std::max(width, pair.width());
        return width;
    }
    static OutputRouting from(std::optional<ChannelPair> master, std::optional<ChannelPair> cue,
                              const std::optional<DirectChannels>& direct) {
        OutputRouting routing{master ? StereoChannels::from(*master) : StereoChannels{},
                              cue ? StereoChannels::from(*cue) : StereoChannels{}};
        routing.master.requireSeparate(routing.cue);
        if (direct) for (const auto& [index, pair] : *direct) {
            if (index < 0 || index >= static_cast<int>(trackCount))
                throw std::invalid_argument("Direct output track index must be 0..15");
            const auto mapped = StereoChannels::from(pair);
            mapped.requireSeparate(routing.master);
            mapped.requireSeparate(routing.cue);
            for (auto previous : routing.direct) mapped.requireSeparate(previous);
            routing.direct[index] = mapped;
        }
        return routing;
    }
};
// PortAudio's device list is a snapshot from initialization. Hold a session
// only for an enumeration or a live stream; the next first owner sees hotplug.
class PortAudioSession {
public:
    PortAudioSession();
    PortAudioSession(const PortAudioSession&) = delete;
    PortAudioSession(PortAudioSession&& other) noexcept : active(other.active) { other.active = false; }
    ~PortAudioSession() { close(); }
    PaError close() noexcept;
private:
    bool active = true;
};
struct OutputFormat {
    double rate;
    unsigned long period;
};
struct DeviceChannels {
    int playback, capture;
};
// PortAudio must be initialized by the caller in its own process.
int namedDevice(const std::string& name, const std::string& backend, DeviceChannels channels);
// On success, channels contains the actual interleaved strides negotiated.
OutputFormat openDevice(PaStream** stream, int index, DeviceChannels& channels,
                        double graphRate, int frames, OutputRole role, PaStreamCallback* callback, void* context);

inline float cueSample(float focused, float focusGain, float master, float masterGain) noexcept {
    const float mixed = (std::isfinite(focused) ? focused * focusGain : 0.0f) + master * masterGain;
    return std::isfinite(mixed) ? std::clamp(mixed, -1.0f, 1.0f) : 0.0f;
}
} // namespace vcpi
