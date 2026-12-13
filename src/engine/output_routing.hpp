#pragma once
#include <portaudio.h>
#include <algorithm>
#include <array>
#include <cmath>
#include <optional>
#include <stdexcept>
#include <string>

namespace vcpi {
using ChannelPair = std::array<int, 2>; // Public device-local channels are one-based.
struct StereoChannels {
    int left = -1, right = -1; // Callback offsets; -1 disables the role.
    bool active() const noexcept { return left >= 0; }
    static StereoChannels from(ChannelPair pair) {
        if (pair[0] < 1 || pair[1] < 1 || pair[0] == pair[1])
            throw std::invalid_argument("Select two distinct, positive output channels");
        return {pair[0] - 1, pair[1] - 1};
    }
};
enum class OutputRole { master, cueClock, cueReader };
struct OutputRouting {
    StereoChannels master{0, 1}, cue{};
    bool cueOnly() const noexcept { return !master.active() && cue.active(); }
    OutputRole role() const noexcept { return cueOnly() ? OutputRole::cueClock : OutputRole::master; }
    int minimumWidth() const noexcept { return 1 + std::max({1, master.left, master.right, cue.left, cue.right}); }
    static OutputRouting from(std::optional<ChannelPair> master, std::optional<ChannelPair> cue) {
        OutputRouting routing{master ? StereoChannels::from(*master) : StereoChannels{},
                              cue ? StereoChannels::from(*cue) : StereoChannels{}};
        if (master && cue && (routing.master.left == routing.cue.left || routing.master.left == routing.cue.right ||
                              routing.master.right == routing.cue.left || routing.master.right == routing.cue.right))
            throw std::invalid_argument("Master and cue output channels must not overlap");
        return routing;
    }
};
// PortAudio's device list is a snapshot from initialization. Hold a session
// only for an enumeration or a live sink; the next first owner sees hotplug.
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
// PortAudio must be initialized by the caller in its own process.
int namedOutput(const std::string& name, const std::string& backend);
OutputFormat openOutput(PaStream** stream, PaStreamParameters& output, int minimumWidth,
                        double graphRate, int frames, OutputRole role, PaStreamCallback* callback, void* context);

inline float cueSample(float focused, float focusGain, float master, float masterGain) noexcept {
    const float mixed = (std::isfinite(focused) ? focused * focusGain : 0.0f) + master * masterGain;
    return std::isfinite(mixed) ? std::clamp(mixed, -1.0f, 1.0f) : 0.0f;
}
} // namespace vcpi
