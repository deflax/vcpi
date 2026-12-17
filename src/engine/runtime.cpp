#include "runtime.hpp"
#include "cue.hpp"
#include "plugin_ownership.hpp"
#include <algorithm>
#include <chrono>
#include <cmath>
#include <exception>
#include <filesystem>
#include <limits>
#include <stdexcept>

namespace vcpi {
namespace {
using Clock = std::chrono::steady_clock;
std::atomic<std::uint64_t> nextRealtimeStart{0};
std::mutex sessionMutex;
unsigned activeSessions = 0;
void checkPa(PaError error, const char* operation) {
    if (error != paNoError) throw std::runtime_error(std::string(operation) + ": " + Pa_GetErrorText(error));
}
float finiteOrZero(float sample) noexcept {
    return std::isfinite(sample) ? sample : 0.0f;
}
float clampedSample(float sample) noexcept {
    return std::clamp(finiteOrZero(sample), -1.0f, 1.0f);
}
static double validateTrackDelay(double ms) {
    if (!(ms >= -1000.0 && ms <= 1000.0))
        throw std::invalid_argument("Track delay must be between -1000 and 1000 ms");
    return ms;
}
void validateOutputRate(double rate, double graphRate, int frames, OutputRole role) {
    validateAudio(rate, frames);
    if (role == OutputRole::master && rate != graphRate)
        throw std::invalid_argument("Master and direct outputs require the graph sample rate");
}
constexpr unsigned long cuePeriod(double graphRate, int frames, double rate, OutputRole role) {
    // Only the graph clock must leave time between successive render requests.
    // An independent ring reader can consume multiple graph blocks per frame.
    const auto period = static_cast<unsigned long>(frames * rate / graphRate);
    return role == OutputRole::cueReader ? std::max(1UL, period) : period;
}
static_assert(cuePeriod(192000, 4, 44100, OutputRole::cueClock) == 0);
static_assert(cuePeriod(192000, 4, 44100, OutputRole::cueReader) == 1);
// Both cue sinks negotiate the same rates. Offline rendering supplies the
// device's accepted rate instead of opening a PortAudio stream.
template<typename Accept>
std::optional<OutputFormat> selectOutputFormat(double graphRate, int frames, OutputRole role, Accept accept) {
    const OutputFormat native{graphRate, static_cast<unsigned long>(frames)};
    if (accept(native)) return native;
    if (role != OutputRole::master) {
        for (const double rate : {48000.0, 44100.0}) {
            if (rate == graphRate) continue;
            const OutputFormat alternate{rate, cuePeriod(graphRate, frames, rate, role)};
            if (alternate.period != 0 && accept(alternate)) return alternate;
        }
    }
    return std::nullopt;
}
}
PortAudioSession::PortAudioSession() {
    std::lock_guard<std::mutex> lock(sessionMutex);
    if (!activeSessions) checkPa(Pa_Initialize(), "Initialize PortAudio");
    ++activeSessions;
}
PaError PortAudioSession::close() noexcept {
    if (!active) return paNoError;
    std::lock_guard<std::mutex> lock(sessionMutex);
    active = false;
    return --activeSessions ? paNoError : Pa_Terminate();
}
int namedDevice(const std::string& name, const std::string& backend, DeviceChannels channels) {
    const auto count = Pa_GetDeviceCount();
    if (count < 0) checkPa(count, "Enumerate audio devices");
    int match = paNoDevice;
    for (int i = 0; i < count; ++i) {
        const auto* device = Pa_GetDeviceInfo(i);
        if (!device || !device->name || name != device->name) continue;
        if ((channels.playback && !device->maxOutputChannels) ||
            (channels.capture && !device->maxInputChannels)) continue;
        const auto* host = Pa_GetHostApiInfo(device->hostApi);
        if (!backend.empty() && (!host || !host->name || backend != host->name)) continue;
        if (match != paNoDevice) throw std::invalid_argument("Ambiguous audio device: " + name);
        match = i;
    }
    if (match == paNoDevice) throw std::invalid_argument("Audio device not found for requested direction: " + name);
    return match;
}
OutputFormat openDevice(PaStream** stream, int index, DeviceChannels& channels,
                        double graphRate, int frames, OutputRole role, PaStreamCallback* callback, void* context) {
    const auto* device = Pa_GetDeviceInfo(index);
    if (!device || channels.playback > device->maxOutputChannels)
        throw std::invalid_argument("Selected output channels are unavailable on this device");
    if (channels.capture > device->maxInputChannels)
        throw std::invalid_argument("Selected input channels are unavailable on this device");
    PaStreamParameters input{index, 0, paFloat32, device->defaultLowInputLatency, nullptr};
    PaStreamParameters output{index, 0, paFloat32, device->defaultLowOutputLatency, nullptr};
    const auto* in = channels.capture ? &input : nullptr;
    const auto* out = channels.playback ? &output : nullptr;
    // Capture readers only trim hardware drift, never a nominal rate change.
    // Even a cue-only output must run at the graph rate when sharing capture.
    if (in) role = OutputRole::master;
    const int maxInputs = in ? device->maxInputChannels : 0;
    const int maxOutputs = out ? device->maxOutputChannels : 0;
    // Some devices require the full interface width. Negotiate each direction
    // independently, passing nullptr (not a zero-channel parameter) if unused.
    PaError last = paInvalidChannelCount;
    auto format = selectOutputFormat(graphRate, frames, role, [&](OutputFormat candidate) {
        for (int playback = channels.playback; playback <= maxOutputs; ++playback) {
            output.channelCount = playback;
            for (int capture = channels.capture; capture <= maxInputs; ++capture) {
                input.channelCount = capture;
                last = Pa_IsFormatSupported(in, out, candidate.rate);
                if (last != paNoError) continue;
                PaStream* opened = nullptr;
                last = Pa_OpenStream(&opened, in, out, candidate.rate, candidate.period,
                                     paDitherOff | paClipOff, callback, context);
                if (last == paInvalidChannelCount) continue;
                if (last != paNoError) return false;
                *stream = opened;
                channels = {playback, capture};
                return true;
            }
        }
        return false;
    });
    if (!format && in)
        throw std::runtime_error(std::string("Open capture at graph sample rate: ") + Pa_GetErrorText(last));
    if (!format)
        throw std::runtime_error(std::string(role == OutputRole::master ? "Open output stream: " : "No compatible output format: ")
                                 + Pa_GetErrorText(last));
    const auto* info = Pa_GetStreamInfo(*stream);
    if (!info) throw std::runtime_error("Audio stream has no sample rate");
    if (in && info->sampleRate != graphRate)
        throw std::invalid_argument("Capture requires the graph sample rate");
    validateOutputRate(info->sampleRate, graphRate, frames, role);
    // The device's actual rate may differ from the one requested above.
    if (role != OutputRole::cueReader && format->period * graphRate > frames * info->sampleRate)
        throw std::invalid_argument("Output period exceeds one graph block");
    format->rate = info->sampleRate;
    return *format;
}
std::vector<DeviceInfo> devices() {
    PortAudioSession session;
    const auto count = Pa_GetDeviceCount();
    if (count < 0) checkPa(count, "PortAudio device enumeration");
    std::vector<DeviceInfo> result;
    result.reserve(static_cast<std::size_t>(count));
    for (int i = 0; i < count; ++i) {
        const auto* info = Pa_GetDeviceInfo(i);
        if (!info) continue;
        const auto* host = Pa_GetHostApiInfo(info->hostApi);
        result.push_back({info->name, info->maxOutputChannels, info->hostApi, i, info->maxInputChannels,
                          host && host->name ? host->name : ""});
    }
    return result;
}
Engine::Engine(double rate, int size)
    : sampleRate(rate), frames((validateAudio(rate, size), size)), peakBucketFrames(static_cast<int>(std::ceil(rate * 0.25))),
      left(frames), right(frames), trackLeft(frames), trackRight(frames),
      outputFormat{rate, static_cast<unsigned long>(frames)} {
    masterMidi.ensureSize(midiStorageBytes);
}
Engine::~Engine() {
    // Unknown callback ownership is a terminal process failure. Never destroy
    // this object underneath a backend thread whose exit was not established.
    if (failure.load(std::memory_order_acquire) == Failure::Ownership) std::terminate();
    try { shutdown(); }
    catch (...) { if (stream) std::terminate(); }
}
void Engine::checkOperational() const {
    switch (failure.load(std::memory_order_acquire)) {
        case Failure::Timeout: throw NativeTimeout("Native output failed after control timeout; owner restart required");
        case Failure::Ownership: throw NativeOwnershipFailure("Output callback ownership is unproven; terminate the audio owner");
        case Failure::None: break;
    }
    if (closed) throw std::runtime_error("Engine is shut down");
}
[[noreturn]] void Engine::ownershipFailure(PaError error, const char* operation) {
    failure.store(Failure::Ownership, std::memory_order_release);
    throw NativeOwnershipFailure(std::string(operation) + ": " + Pa_GetErrorText(error)
                                 + "; callback ownership unproven, terminate the audio owner");
}
void Engine::validateTrack(int index) {
    if (index < 0 || index >= static_cast<int>(trackCount)) throw std::invalid_argument("Track index must be 0..15");
}
std::size_t Engine::outputSlot(int role) {
    if (role == -2) return masterBus;
    if (role == -1) return cueBus;
    validateTrack(role);
    return static_cast<std::size_t>(role);
}
float Engine::validateGain(double gain) {
    if (!std::isfinite(gain) || gain < 0.0 || gain > static_cast<double>(std::numeric_limits<float>::max()))
        throw std::invalid_argument("Gain must be a finite nonnegative float");
    return static_cast<float>(gain);
}
Engine::Eq Engine::prepareEq(const EqGains& gains, const Eq& previous) const {
    // RBJ low shelf, peaking mid (Q = 0.7), and high shelf (slope = 1).
    constexpr std::array<double, 3> frequency{250.0, 1000.0, 4000.0};
    Eq eq = previous;
    for (std::size_t band = 0; band < eq.size(); ++band) {
        const auto db = gains[band];
        if (!(db >= -24.0 && db <= 6.0)) throw std::invalid_argument("EQ must be between -24 and +6 dB");
        if (db == eq[band].db) continue;
        if (db == 0.0) {
            eq[band] = {};
            continue;
        }
        const double w = juce::MathConstants<double>::twoPi * std::min(frequency[band], sampleRate * 0.45) / sampleRate;
        const double c = std::cos(w), s = std::sin(w), a = std::pow(10.0, db / 40.0);
        double b0, b1, b2, a0, a1, a2;
        if (band == 1) {
            const auto alpha = s / 1.4;
            b0 = 1.0 + alpha * a; b1 = -2.0 * c; b2 = 1.0 - alpha * a;
            a0 = 1.0 + alpha / a; a1 = b1;       a2 = 1.0 - alpha / a;
        } else {
            const double p = a + 1.0, m = a - 1.0, t = s * std::sqrt(2.0 * a);
            const double sign = band == 0 ? 1.0 : -1.0;
            b0 = a * (p - sign * m * c + t);
            b1 = 2.0 * sign * a * (m - sign * p * c);
            b2 = a * (p - sign * m * c - t);
            a0 = p + sign * m * c + t;
            a1 = -2.0 * sign * (m + sign * p * c);
            a2 = p + sign * m * c - t;
        }
        eq[band] = {db, b0 / a0, b1 / a0, b2 / a0, a1 / a0, a2 / a0};
    }
    return eq;
}
void Engine::EqMemory::clearTiny() noexcept {
    // Prevent lingering subnormal state (and recover from non-finite input).
    if (!std::isfinite(s1) || std::abs(s1) < 1e-30) s1 = 0;
    if (!std::isfinite(s2) || std::abs(s2) < 1e-30) s2 = 0;
}
void Engine::Track::applyEq(const Eq& next) noexcept {
    for (std::size_t band = 0; band < eq.size(); ++band) {
        if (eq[band].db == next[band].db) continue;
        if (next[band].db == 0.0) eqMemory[band] = {};
        eq[band] = next[band];
    }
}
void Engine::Track::filter(float* left, float* right, int frames) noexcept {
    for (std::size_t band = 0; band < eq.size(); ++band) {
        const auto& c = eq[band];
        if (c.db == 0.0) continue;
        auto& [l, r] = eqMemory[band];
        for (int frame = 0; frame < frames; ++frame) {
            left[frame] = l.process(left[frame], c);
            right[frame] = r.process(right[frame], c);
        }
        l.clearTiny();
        r.clearTiny();
    }
}
template<typename Process>
void Engine::PeakWindow::accumulate(int frames, int bucketFrames, Process process) noexcept {
    // Split even within a block. A transient survives its bucket plus the next.
    for (int first = 0; first < frames;) {
        const int count = std::min(frames - first, bucketFrames - elapsed);
        current = process(first, first + count, current);
        advance(count, bucketFrames);
        first += count;
    }
}
void Engine::PeakWindow::advance(int count, int bucketFrames) noexcept {
    elapsed += count;
    if (elapsed == bucketFrames) {
        previous = current;
        current = 0;
        elapsed = 0;
    }
}
void Engine::PeakWindow::push(float peak, int bucketFrames) noexcept {
    current = std::max(current, peak);
    advance(1, bucketFrames);
}
void Engine::PeakWindow::silence(int frames, int bucketFrames) noexcept {
    accumulate(frames, bucketFrames, [](int, int, float peak) { return peak; });
}
void Engine::PeakWindow::publish() noexcept {
    published.store(std::max(current, previous), std::memory_order_relaxed);
}
void Engine::PeakWindow::reset() noexcept {
    elapsed = 0;
    current = previous = 0;
    published.store(0, std::memory_order_relaxed);
}
void Engine::resetPeaks() noexcept {
    for (auto& track : tracks) {
        track.meter.reset();
        track.cueMeter.reset();
        track.directMeter.reset();
    }
    masterMeter.reset();
}
void Engine::resetSource(std::size_t index) noexcept {
    auto& track = tracks[index];
    track.delay.reset();
    track.filterInterrupted = true;
    resetOutput(index);
    if (track.transport && track.enabled) {
        // A finished mix can't have just one source removed retroactively.
        resetOutput(masterBus);
        if (cueMix > 0.0f || static_cast<int>(index) == cueIndex) resetOutput(cueBus);
    }
}
void Engine::resetOutput(std::size_t index) noexcept {
    outputDelays[index].reset();
    if (buses[index]) buses[index]->reset();
    if (index < trackCount) tracks[index].directMeter.reset();
    if (index == cueBus) {
        if (cueIndex >= 0) tracks[cueIndex].cueMeter.reset();
        std::fill(cueBlock.begin(), cueBlock.end(), 0.0f);
    }
}
void Engine::applyOutputChannels(const OutputRouting& routes) noexcept {
    auto update = [&](std::size_t index, StereoChannels& current, StereoChannels next) {
        if (current.left == next.left && current.right == next.right) return;
        resetOutput(index);
        current = next;
    };
    update(masterBus, outputRoutes.master, routes.master);
    update(cueBus, outputRoutes.cue, routes.cue);
    for (std::size_t i = 0; i < trackCount; ++i) update(i, outputRoutes.direct[i], routes.direct[i]);
}
void Engine::resetBuses() noexcept {
    for (std::size_t i = 0; i < buses.size(); ++i) resetOutput(i);
    for (auto& track : tracks) {
        track.delay.reset();
        track.filterInterrupted = true;
    }
}
void Engine::updateEligibility() noexcept {
    const bool hasSolo = std::any_of(tracks.begin(), tracks.end(), [](const Track& track) {
        return track.transport && track.enabled && track.solo;
    });
    for (auto& track : tracks) {
        const bool eligible = track.transport && track.enabled && !track.muted && (!hasSolo || track.solo);
        if (track.eligible && !eligible) track.meter.reset();
        track.eligible = eligible;
    }
}
void Engine::setSharedSignals(std::shared_ptr<std::uint64_t> signals) {
    std::lock_guard<std::mutex> control(controls);
    checkOperational();
    if (sharedSignals || stream) throw std::runtime_error("Bind output signals once before startup");
    static_assert(__atomic_always_lock_free(sizeof(std::uint64_t), nullptr));
    sharedSignals = std::move(signals);
}
void Engine::submitControl(const Command& command) {
    checkOperational();
    const auto write = commandWrite.load(std::memory_order_relaxed);
    const auto read = commandRead.load(std::memory_order_acquire);
    if (static_cast<std::uint32_t>(write - read) >= commandCapacity) throw MidiFull("Native engine control FIFO is full");
    const auto ticket = ++nextTicket;
    commands[write % commandCapacity] = command;
    commands[write % commandCapacity].ticket = ticket;
    commandWrite.store(write + 1, std::memory_order_release);
    if (!running.load(std::memory_order_acquire)) applyControls();
    const auto period = outputFormat.period / outputFormat.rate;
    const auto deadline = Clock::now() + std::chrono::duration<double>(std::max(5.0, 2 * period));
    while (acknowledged.load(std::memory_order_acquire) < ticket) {
        if (Clock::now() >= deadline) {
            failure.store(Failure::Timeout, std::memory_order_release);
            throw NativeTimeout("Native output control acknowledgement timed out");
        }
        std::this_thread::sleep_for(std::chrono::microseconds(100));
    }
    reconcileRetained();
}
void Engine::submitTrackControl(Command& command, const std::array<double, trackCount>& delays) {
    // Muting, soloing or disabling a loaded strip must not move the time
    // origin. Only attaching/detaching a source changes membership.
    const auto loaded = [&](std::size_t i) {
        return command.type == CommandType::Attach && static_cast<int>(i) == command.index
            ? command.transport != nullptr : retained[i] != nullptr;
    };
    double earliest = 0;
    for (std::size_t i = 0; i < trackCount; ++i)
        if (loaded(i)) earliest = std::min(earliest, delays[i]);
    for (std::size_t i = 0; i < trackCount; ++i) {
        const auto ms = loaded(i) ? delays[i] - earliest : 0.0;
        command.delayFrames[i] = static_cast<int>(std::lround(ms * sampleRate / 1000.0));
        tracks[i].delay.prepare(command.delayFrames[i]);
    }
    submitControl(command);
    trackDelaysMs = delays;
}
void Engine::applyControls() noexcept {
    // Disarm has priority over the input FIFO and control RPCs. The fence
    // also invalidates commands still in transit, but not a later reopening.
    const auto firstCue = sharedSignals ? __atomic_load_n(sharedSignals.get() + 1, __ATOMIC_RELAXED) : 0;
    if (cueIndex >= 0 && cueSequence < firstCue) {
        resetOutput(cueBus);
        cueIndex = -1;
    }
    auto read = commandRead.load(std::memory_order_relaxed);
    const auto write = commandWrite.load(std::memory_order_acquire);
    for (std::size_t processed = 0; read != write && processed < commandCapacity; ++processed, ++read) {
        const auto& command = commands[read % commandCapacity];
        if (failure.load(std::memory_order_acquire) != Failure::None) {
            // Once failed, pending controls are discarded, never applied late.
            // Keep their transport lifetimes until successful stream teardown.
            acknowledged.store(command.ticket, std::memory_order_release);
            continue;
        }
        if (command.type == CommandType::Attach || command.type == CommandType::Mixer) {
            for (std::size_t i = 0; i < trackCount; ++i) {
                const bool changed = tracks[i].delay.configure(command.delayFrames[i]);
                const bool replaced = command.type == CommandType::Attach
                    ? static_cast<int>(i) == command.index : tracks[i].enabled && !command.mixerTracks[i].enabled;
                if (changed || replaced) resetSource(i);
            }
        }
        switch (command.type) {
            case CommandType::Attach:
                tracks[command.index].transport = command.transport;
                tracks[command.index].enabled = command.enabled;
                tracks[command.index].failureReported = false;
                tracks[command.index].applyEq(command.attachEq);
                tracks[command.index].meter.reset();
                [[fallthrough]];
            case CommandType::Track:
                tracks[command.index].gain = command.gain;
                tracks[command.index].muted = command.muted;
                tracks[command.index].solo = command.solo;
                updateEligibility();
                break;
            case CommandType::MasterGain: masterGain = command.gain; break;
            case CommandType::Mixer:
                for (std::size_t i = 0; i < tracks.size(); ++i) {
                    tracks[i].enabled = command.mixerTracks[i].enabled;
                    tracks[i].gain = command.mixerTracks[i].gain;
                    tracks[i].muted = command.mixerTracks[i].muted;
                    tracks[i].solo = command.mixerTracks[i].solo;
                    tracks[i].applyEq(command.mixerTracks[i].eq);
                }
                masterGain = command.gain;
                updateEligibility();
                break;
            case CommandType::OutputBuses:
                if (command.disarmCue) {
                    resetOutput(cueBus);
                    cueIndex = -1;
                }
                for (std::size_t i = 0; i < buses.size(); ++i) {
                    auto* next = pendingBuses[i].get();
                    if (buses[i] == next) continue;
                    resetOutput(i);
                    if (next) next->reset();
                    buses[i] = next;
                }
                break;
            case CommandType::OutputDelays:
                for (std::size_t i = 0; i < outputDelays.size(); ++i)
                    if (outputDelays[i].configure(command.delayFrames[i])) resetOutput(i);
                break;
            case CommandType::CueRoute:
                if (command.cueSequence < firstCue) break;
                cueSequence = command.cueSequence;
                if ((cueIndex != command.index &&
                     (cueIndex < 0 || command.index < 0 || cueMix < 1.0f || command.cueMix < 1.0f)) ||
                    (cueGain != 0.0f && command.gain == 0.0f)) resetOutput(cueBus);
                else if (cueIndex >= 0 && (cueGain != command.gain || cueMix != command.cueMix))
                    tracks[cueIndex].cueMeter.reset();
                cueIndex = command.index;
                cueGain = command.gain;
                cueMix = command.cueMix;
                break;
            case CommandType::OutputChannels: applyOutputChannels(command.routes); break;
            case CommandType::Barrier: break;
        }
        // Release publishes completed raw-pointer replacement; no old callback
        // access remains when the control thread releases its retired mapping.
        acknowledged.store(command.ticket, std::memory_order_release);
    }
    commandRead.store(read, std::memory_order_release);
}
void Engine::reconcileRetained() {
    // Only called after ACK of the newest command, or after stream close. No
    // callback can modify track pointers until a subsequent control is published.
    std::array<std::shared_ptr<Transport>, trackCount> active{};
    for (std::size_t i = 0; i < tracks.size(); ++i) {
        const auto* pointer = tracks[i].transport;
        if (!pointer) continue;
        for (const auto& item : retained) if (item.get() == pointer) { active[i] = item; break; }
        if (!active[i])
            for (const auto& item : pendingRetirement) if (item.get() == pointer) { active[i] = item; break; }
    }
    retained.swap(active);
    pendingRetirement.clear();
}
void Engine::attach(int index, std::shared_ptr<Transport> transport, double gain, bool muted, bool solo,
                    const EqGains& eq, bool enabled, double delayMs) {
    validateTrack(index);
    const auto scalar = validateGain(gain);
    if (transport && transport->frameCount() != frames) throw std::invalid_argument("Transport block size differs from engine");
    std::lock_guard<std::mutex> control(controls);
    auto delays = trackDelaysMs;
    delays[index] = validateTrackDelay(delayMs);
    checkOperational();
    Command command{CommandType::Attach, index, transport.get(), scalar, muted, solo, enabled};
    command.attachEq = prepareEq(eq, tracks[index].eq);
    if (transport) {
        for (std::size_t i = 0; i < retained.size(); ++i)
            if (i != static_cast<std::size_t>(index) && retained[i] && retained[i]->filePath() == transport->filePath())
                throw std::invalid_argument("A transport can be attached to only one output track");
        pendingRetirement.push_back(transport);
    }
    submitTrackControl(command, delays);
}
void Engine::setTrack(int index, double gain, bool muted, bool solo) {
    validateTrack(index);
    const auto scalar = validateGain(gain);
    std::lock_guard<std::mutex> control(controls);
    submitControl({CommandType::Track, index, nullptr, scalar, muted, solo});
}
void Engine::setMasterGain(double gain) {
    const auto scalar = validateGain(gain);
    std::lock_guard<std::mutex> control(controls);
    submitControl({CommandType::MasterGain, 0, nullptr, scalar});
}
void Engine::setMixer(const std::array<MixerSettings, trackCount>& mixing, double gain) {
    Command command;
    command.type = CommandType::Mixer;
    command.gain = validateGain(gain);
    std::lock_guard<std::mutex> control(controls);
    checkOperational();
    std::array<double, trackCount> delays;
    // The previous command was acknowledged; render only reads coefficients.
    for (std::size_t i = 0; i < mixing.size(); ++i) {
        const auto& [trackGain, muted, solo, eq, enabled, delayMs] = mixing[i];
        delays[i] = validateTrackDelay(delayMs);
        command.mixerTracks[i] = {validateGain(trackGain), muted, solo, enabled, prepareEq(eq, tracks[i].eq)};
    }
    submitTrackControl(command, delays);
}
void Engine::setMasterEffects(const std::vector<std::shared_ptr<Plugin>>& chain) {
    validateEffects(chain, sampleRate, frames);
    std::lock_guard<std::mutex> control(controls);
    checkOperational();
    if (running.load(std::memory_order_acquire)) throw std::runtime_error("Stop output before changing master effects");
    masterEffects = chain;
}
void Engine::publishBuses(BusOwners&& next, bool disarmCue) {
    for (const auto& buffer : next)
        if (buffer) capture.requireSeparate(buffer->filePath());
    if (next[cueBus] && cueScratch.empty()) cueScratch.resize(static_cast<std::size_t>(frames) * 2);
    pendingBuses = std::move(next);
    Command command{CommandType::OutputBuses};
    command.disarmCue = disarmCue;
    submitControl(command);
    retainedBuses = std::move(pendingBuses);
}
void Engine::attachCue(std::shared_ptr<CueBuffer> buffer) {
    std::lock_guard<std::mutex> control(controls);
    checkOperational();
    auto next = retainedBuses;
    next[cueBus] = std::move(buffer);
    publishBuses(std::move(next), true);
    legacyCue = bool(retainedBuses[cueBus]);
}
void Engine::attachOutputBuses(const std::map<int, std::string>& paths) {
    std::lock_guard<std::mutex> control(controls);
    checkOperational();
    BusOwners next{};
    if (legacyCue) next[cueBus] = retainedBuses[cueBus];
    for (const auto& [role, path] : paths) {
        const auto slot = outputSlot(role);
        if (next[slot]) throw std::invalid_argument("Cue output is already attached");
        for (const auto& buffer : next)
            if (buffer && buffer->filePath() == path)
                throw std::invalid_argument("Output buses require distinct buffers");
        const auto& current = retainedBuses[slot];
        if (current && current->filePath() == path) next[slot] = current;
        else next[slot] = std::make_shared<CueBuffer>(path, frames, !std::filesystem::exists(path));
    }
    publishBuses(std::move(next), false);
}
void Engine::setOutputDelays(const std::map<int, double>& delays) {
    Command command{CommandType::OutputDelays};
    for (const auto& [role, ms] : delays) {
        if (!(ms >= 0.0 && ms <= 1000.0))
            throw std::invalid_argument("Output delay must be between 0 and 1000 ms");
        command.delayFrames[outputSlot(role)] = static_cast<int>(std::lround(ms * sampleRate / 1000.0));
    }
    std::lock_guard<std::mutex> control(controls);
    checkOperational();
    for (std::size_t i = 0; i < outputDelays.size(); ++i)
        outputDelays[i].prepare(command.delayFrames[i]);
    submitControl(command);
}
void Engine::setCue(int index, double gain, double mix, std::uint64_t sequence) {
    if (index != -1) validateTrack(index);
    if (!(gain >= 0.0 && gain <= 1.0))
        throw std::invalid_argument("Cue level must be between 0 and 1");
    if (!(mix >= 0.0 && mix <= 1.0))
        throw std::invalid_argument("Cue mix must be between 0 and 1");
    std::lock_guard<std::mutex> control(controls);
    if (sharedSignals && sequence < __atomic_load_n(sharedSignals.get() + 1, __ATOMIC_RELAXED)) return;
    Command command{CommandType::CueRoute};
    command.index = index;
    command.gain = static_cast<float>(gain);
    command.cueMix = static_cast<float>(mix);
    command.cueSequence = sequence;
    submitControl(command);
}
void Engine::barrier() {
    std::lock_guard<std::mutex> control(controls);
    submitControl({CommandType::Barrier});
}
void Engine::start(int deviceIndex, const std::string& deviceName, const std::string& backend, OutputRouting routes,
                   CaptureSources sources) {
    std::lock_guard<std::mutex> control(controls);
    checkOperational();
    if (running.load(std::memory_order_acquire)) throw std::runtime_error("Output already started");
    CaptureRouting nextCapture(std::move(sources));
    for (const auto& buffer : retainedBuses)
        if (buffer) nextCapture.requireSeparate(buffer->filePath());
    // With no playback routes an input can clock the graph on its own. An
    // output-only configuration still opens at least the legacy stereo pair.
    DeviceChannels channels{routes.minimumWidth(nextCapture.minimumWidth() ? 0 : 2), nextCapture.minimumWidth()};
    resetPeaks();
    PortAudioSession session;
    const auto selected = !deviceName.empty() ? namedDevice(deviceName, backend, channels) :
                          deviceIndex != -1 ? deviceIndex :
                          channels.playback ? Pa_GetDefaultOutputDevice() : Pa_GetDefaultInputDevice();
    const auto* device = Pa_GetDeviceInfo(selected);
    if (!device) throw std::invalid_argument("No compatible audio device");
    const auto* host = Pa_GetHostApiInfo(device->hostApi);
    try {
        prepareOutput(openDevice(&stream, selected, channels, sampleRate, frames,
                                 routes.role(), &Engine::callback, this));
    } catch (...) {
        if (stream) stopUnlocked();
        throw;
    }
    outputSession.emplace(std::move(session));
    deviceChannels = channels;
    capture = std::move(nextCapture);
    capture.reset();
    outputRoutes = routes;
    realtime.reset(true);
    realtimeStart = nextRealtimeStart.fetch_add(1, std::memory_order_relaxed) + 1;
    running.store(true, std::memory_order_release);
    const auto error = Pa_StartStream(stream);
    if (error != paNoError) {
        stopUnlocked();
        checkPa(error, "Start output stream");
    }
    outputIndex = selected;
    outputName = device->name;
    backendLabel = host ? host->name : "PortAudio";
}
void Engine::setOutputChannels(OutputRouting routes) {
    std::lock_guard<std::mutex> control(controls);
    checkOperational();
    if (!stream) throw std::runtime_error("Output is not running");
    if (routes.minimumWidth(0) > deviceChannels.playback) throw std::invalid_argument("Reopen output for additional channels");
    if (!cueBlock.empty() && !routes.cueOnly())
        throw std::invalid_argument("Master and direct outputs require the graph sample rate");
    Command command{CommandType::OutputChannels};
    command.routes = routes;
    submitControl(command);
}
void Engine::stopUnlocked() {
    if (failure.load(std::memory_order_acquire) == Failure::Ownership)
        throw NativeOwnershipFailure("Cannot retry a stream with unproven ownership; terminate the audio owner");
    PaError stopError = paNoError;
    if (stream) {
        stopError = Pa_StopStream(stream);
        if (stopError != paNoError && stopError != paStreamIsStopped) {
            const auto abortError = Pa_AbortStream(stream);
            if (abortError != paNoError && abortError != paStreamIsStopped)
                ownershipFailure(abortError, "Abort output stream after failed stop");
        }
        const auto closeError = Pa_CloseStream(stream);
        // PortAudio may remove a stream from its list even when Close fails.
        // Preserve all callback state and never retry this possibly invalid handle.
        if (closeError != paNoError) ownershipFailure(closeError, "Close output stream");
        stream = nullptr;
    }
    capture.reset();
    capture = {};
    deviceChannels = {};
    prepareOutput({sampleRate, static_cast<unsigned long>(frames)});
    outputSession.reset();
    running.store(false, std::memory_order_release);
    realtime.reset();
    applyControls();
    resetPeaks();
    if (failure.load(std::memory_order_acquire) == Failure::None) reconcileRetained();
    if (stopError != paNoError && stopError != paStreamIsStopped)
        checkPa(stopError, "Stop output stream (abort and close succeeded)");
}
void Engine::stop() { std::lock_guard<std::mutex> control(controls); stopUnlocked(); }
void Engine::shutdown() {
    std::lock_guard<std::mutex> control(controls);
    if (closed) return;
    stopUnlocked();
    buses.fill(nullptr);
    retainedBuses = {};
    pendingBuses = {};
    for (auto& track : tracks) track.transport = nullptr;
    for (auto& item : retained) item.reset();
    pendingRetirement.clear();
    masterEffects.clear();
    closed = true;
}
int Engine::callback(const void* input, void* output, unsigned long count, const PaStreamCallbackTimeInfo*, PaStreamCallbackFlags flags, void* context) noexcept {
    auto& engine = *static_cast<Engine*>(context);
#if defined(__linux__)
    // POD TLS avoids a syscall on subsequent callbacks. A backend replacement
    // thread still gets its own attempt; a stream restart gets a fresh token.
    static thread_local std::uint64_t promotedStart = 0;
    if (promotedStart != engine.realtimeStart) {
        engine.realtime.promote(outputRealtimePriority);
        promotedStart = engine.realtimeStart;
    }
#endif
    if (flags & paOutputUnderflow) engine.underruns.fetch_add(1, std::memory_order_relaxed);
    if (count != engine.outputFormat.period) {
        engine.applyControls();
        engine.resetPeaks();
        engine.resetBuses();
        engine.capture.reset();
        if (output) std::fill_n(static_cast<float*>(output), count * engine.deviceChannels.playback, 0.0f);
        engine.renderErrors.fetch_add(1, std::memory_order_relaxed);
        return paContinue;
    }
    engine.render(static_cast<float*>(output), engine.deviceChannels.playback, engine.outputRoutes,
                  static_cast<const float*>(input));
    return paContinue;
}
void Engine::prepareOutput(OutputFormat format) {
    resetBuses();
    if (format.rate == sampleRate && format.period == static_cast<unsigned long>(frames)) {
        cueBlock.clear();
    } else {
        cueBlock.assign(2 * (frames + 1), 0.0f);
        cuePosition = frames * format.rate;
    }
    outputFormat = format;
}
float Engine::renderCueOutput(float* output, int channels, StereoChannels pair) noexcept {
    const auto period = outputFormat.period;
    if (channels > 2) std::fill_n(output, period * channels, 0.0f);
    const double end = frames * outputFormat.rate;
    float peak = 0.0f;
    for (unsigned long i = 0; i < period; ++i, output += channels) {
        // Position in graph frames scaled by device Hz keeps integer-rate
        // clocks exact. Interpolate one frame behind, never fetching a second
        // graph block just for lookahead across a block boundary.
        while (cuePosition >= end) {
            cueBlock[0] = cueBlock[2 * frames];
            cueBlock[1] = cueBlock[2 * frames + 1];
            static constexpr OutputRouting cueRoutes{{}, {0, 1}};
            renderGraph(cueBlock.data() + 2, 2, cueRoutes);
            cuePosition -= end;
        }
        const double position = cuePosition / outputFormat.rate;
        const int frame = std::min(frames - 1, static_cast<int>(position));
        const float fraction = static_cast<float>(position - frame);
        const auto* a = cueBlock.data() + 2 * frame;
        const float l = a[0] + fraction * (a[2] - a[0]);
        const float r = a[1] + fraction * (a[3] - a[1]);
        output[pair.left] = l;
        output[pair.right] = r;
        peak = std::max(peak, std::max(std::abs(l), std::abs(r)));
        cuePosition += sampleRate;
    }
    return peak;
}
void Engine::render(float* output, int channels, const OutputRouting& routes, const float* input) noexcept {
    const auto started = Clock::now();
    applyControls();
    float peak = 0.0f;
    if (failure.load(std::memory_order_acquire) == Failure::None) {
        // Publish this period before renderGraph wakes any track workers.
        capture.write(input, outputFormat.period, deviceChannels.capture);
        peak = cueBlock.empty() ? renderGraph(output, channels, routes)
                                : renderCueOutput(output, channels, routes.cue);
    }
    // A control timeout during third-party DSP must never publish late audio.
    if (failure.load(std::memory_order_acquire) != Failure::None) {
        if (output) std::fill_n(output, outputFormat.period * channels, 0.0f);
        capture.reset();
        eligibleTracks.store(0, std::memory_order_relaxed);
        resetPeaks();
        resetBuses();
    } else {
        masterMeter.publish();
        detail::storePeak(outputPeakBits, peak);
    }
    recordTiming(static_cast<std::uint64_t>(std::chrono::duration_cast<std::chrono::nanoseconds>(Clock::now() - started).count()));
}
float Engine::renderGraph(float* output, int channels, const OutputRouting& routes) noexcept {
    const auto samples = static_cast<std::size_t>(frames) * channels;
    std::fill(left.begin(), left.end(), 0.0f);
    std::fill(right.begin(), right.end(), 0.0f);
    // On the ordinary stereo master path every sample is overwritten below.
    // Otherwise clear holes, disabled outputs, and the direct cue tap (which
    // may have no selected or healthy source this block).
    if (output && (channels != 2 || !routes.master.active())) std::fill_n(output, samples, 0.0f);
    float outputPeak = 0.0f;
    auto* const cueBuffer = buses[cueBus];
    const bool sendCue = (routes.cue.active() || cueBuffer) && cueIndex >= 0 && cueGain > 0.0f;
    auto* cued = sendCue && cueMix < 1.0f ? &tracks[cueIndex] : nullptr;
    const float focusGain = cueGain * (1.0f - cueMix), previewGain = cueGain * cueMix;
    const auto cueSample = [&](float l, float r, float masterL, float masterR) {
        // The per-track contribution ends before preview, clamping and the
        // shared phones delay, including on the focus-only ring fast path.
        const float focusL = finiteOrZero(l) * focusGain, focusR = finiteOrZero(r) * focusGain;
        if (cued) cued->cueMeter.push(std::max(std::abs(focusL), std::abs(focusR)), peakBucketFrames);
        return outputDelays[cueBus].push({clampedSample(focusL + masterL * previewGain),
                                          clampedSample(focusR + masterR * previewGain)});
    };
    const float* cueLeft = nullptr;
    const float* cueRight = nullptr;
    bool cueWritten = false;
    int eligible = 0;
    for (std::size_t i = 0; i < tracks.size(); ++i) {
        auto& track = tracks[i];
        if (!track.transport) continue;
        const auto failure = track.transport->shared().failureState.load(std::memory_order_acquire);
        if (!track.failureReported && failure >= TransportFailure::render) {
            if (failure == TransportFailure::render)
                renderErrors.fetch_add(1, std::memory_order_relaxed);
            track.failureReported = true;
            track.meter.reset();
            resetSource(i);
        }
        // A failed source remains a mixer strip (notably for solo exclusion),
        // but even a previously submitted block must not reach any bus.
        if (track.failureReported) continue;
        const bool received = track.transport->consumePrevious(trackLeft.data(), trackRight.data());
        track.transport->request();
        // Delay post-insert audio once, before the pre-EQ direct tap and
        // the master/cue split. Keep gaps on that same sample timeline.
        int first = 0, end = received ? frames : 0;
        if (track.enabled && track.delay.active()) {
            first = frames;
            end = 0;
            for (int frame = 0; frame < frames; ++frame) {
                const auto sample = track.delay.push(received ? TrackSample{trackLeft[frame], trackRight[frame], true}
                                                              : TrackSample{});
                trackLeft[frame] = sample.left;
                trackRight[frame] = sample.right;
                if (sample.valid) {
                    first = std::min(first, frame);
                    end = frame + 1;
                }
            }
        }
        const auto pair = routes.direct[i];
        auto* ring = buses[i];
        if (track.enabled && (pair.active() || ring)) {
            auto& delay = outputDelays[i];
            const auto directSample = [&](int frame) {
                // Meter exactly what leaves the calibrated direct send,
                // including a delayed tail when the next transport block misses.
                const auto sample = delay.push(end ? Stereo{clampedSample(trackLeft[frame]),
                                                            clampedSample(trackRight[frame])} : Stereo{});
                const float peak = std::max(std::abs(sample.left), std::abs(sample.right));
                track.directMeter.push(peak, peakBucketFrames);
                if (pair.active()) outputPeak = std::max(outputPeak, peak);
                return sample;
            };
            if (!pair.active()) {
                ring->writeFrames(frames, directSample);
            } else {
                if (end || delay.active()) {
                    for (int frame = 0; frame < frames; ++frame) {
                        auto* dest = output + static_cast<std::size_t>(frame) * channels;
                        const auto sample = directSample(frame);
                        dest[pair.left] = sample.left;
                        dest[pair.right] = sample.right;
                    }
                } else {
                    track.directMeter.silence(frames, peakBucketFrames);
                }
                if (ring) ring->writeMix(frames, output + pair.left, output + pair.right, channels);
            }
            track.directMeter.publish();
        }
        const bool cueThisTrack = &track == cued && track.enabled;
        if (track.eligible) ++eligible;
        if (!end || (!track.eligible && !cueThisTrack)) {
            track.filterInterrupted = true;
            if (track.eligible) {
                // A miss advances the meter's silence window, but feeding
                // zeros through the recursive EQ would emit its previous tail.
                track.meter.silence(frames, peakBucketFrames);
                track.meter.publish();
            }
            continue;
        }
        // A fixed delay straddles at most two transport blocks, so a
        // missing block can only trim a prefix or suffix of this one.
        if (track.filterInterrupted || first) track.eqMemory = {};
        track.filterInterrupted = end < frames;
        track.filter(trackLeft.data() + first, trackRight.data() + first, end - first);
        if (cueThisTrack && routes.cue.active()) {
            // Keep the post-EQ, pre-fader tap in its own destination channels
            // until the post-limiter master is available, without a ring hop.
            for (int frame = 0; frame < frames; ++frame) {
                auto* dest = output + static_cast<std::size_t>(frame) * channels;
                dest[routes.cue.left] = trackLeft[frame];
                dest[routes.cue.right] = trackRight[frame];
            }
        }
        if (cueThisTrack && cueBuffer && !routes.cue.active()) {
            if (cueMix == 0.0f) {
                cueBuffer->writeFrames(frames, [&](unsigned long frame) {
                    return cueSample(trackLeft[frame], trackRight[frame], 0, 0);
                });
                cueWritten = true;
            } else {
                // This track block would otherwise be overwritten by the
                // next strip, before the finished master mix is available.
                cueLeft = cueScratch.data();
                cueRight = cueScratch.data() + frames;
                std::copy_n(trackLeft.data(), frames, cueScratch.data());
                std::copy_n(trackRight.data(), frames, cueScratch.data() + frames);
            }
        }
        if (!track.eligible) continue;
        track.meter.accumulate(frames, peakBucketFrames, [&](int first, int end, float peak) {
            for (int frame = first; frame < end; ++frame) {
                const auto l = trackLeft[frame] * track.gain, r = trackRight[frame] * track.gain;
                // Reject a bad contribution or overflowing sum per channel,
                // preserving the other tracks before any master DSP sees it.
                const auto mixedL = left[frame] + l, mixedR = right[frame] + r;
                if (std::isfinite(mixedL)) left[frame] = mixedL;
                if (std::isfinite(mixedR)) right[frame] = mixedR;
                peak = detail::peakSample(detail::peakSample(peak, l), r);
            }
            return peak;
        });
        track.meter.publish();
    }
    eligibleTracks.store(eligible, std::memory_order_relaxed);
    masterMidi.clear();
    if (!masterEffects.empty()) {
        bool processed = false, failed = false;
        try {
            for (const auto& effect : masterEffects) {
                // A live edit owns just this insert. Pass its input through
                // for this block without waiting or dropping the rest of the chain.
                PluginOwnership ownership;
                if (!ownership.tryAcquire(effect.get())) continue;
                if (processed) {
                    // The mix is finite, but the preceding insert may not be.
                    for (int frame = 0; frame < frames; ++frame) {
                        left[frame] = finiteOrZero(left[frame]);
                        right[frame] = finiteOrZero(right[frame]);
                    }
                }
                if (effect->process(left.data(), right.data(), masterMidi)) {
                    failed = true;
                    break;
                }
                processed = true;
            }
        } catch (...) {
            failed = true;
        }
        if (failed) {
            renderErrors.fetch_add(1, std::memory_order_relaxed);
            masterMeter.reset();
            resetOutput(masterBus);
            if (cueMix > 0.0f) resetOutput(cueBus);
            std::fill(left.begin(), left.end(), 0.0f);
            std::fill(right.begin(), right.end(), 0.0f);
        }
    }
    const bool finishCue = sendCue && !cueWritten;
    const bool sendMaster = routes.master.active() || buses[masterBus];
    masterMeter.accumulate(frames, peakBucketFrames, [&](int first, int end, float peak) {
        for (int frame = first; frame < end; ++frame) {
            const auto l = left[frame] * masterGain, r = right[frame] * masterGain;
            const auto finiteLeft = finiteOrZero(l), finiteRight = finiteOrZero(r);
            peak = std::max(peak, std::max(std::abs(finiteLeft), std::abs(finiteRight)));
            const auto finalLeft = std::clamp(finiteLeft, -1.0f, 1.0f);
            const auto finalRight = std::clamp(finiteRight, -1.0f, 1.0f);
            auto* dest = output ? output + static_cast<std::size_t>(frame) * channels : nullptr;
            if (sendMaster) {
                const auto sample = outputDelays[masterBus].push({finalLeft, finalRight});
                if (routes.master.active()) {
                    dest[routes.master.left] = sample.left;
                    dest[routes.master.right] = sample.right;
                    outputPeak = std::max(outputPeak, std::max(std::abs(sample.left), std::abs(sample.right)));
                } else {
                    left[frame] = sample.left;
                    right[frame] = sample.right;
                }
            }
            if (finishCue) {
                // Preview the uncalibrated master; only the completed blend
                // goes through the phones' delay, before any resampling.
                const float l = routes.cue.active() ? dest[routes.cue.left] : cueLeft ? cueLeft[frame] : 0.0f;
                const float r = routes.cue.active() ? dest[routes.cue.right] : cueRight ? cueRight[frame] : 0.0f;
                const auto sample = cueSample(l, r, finalLeft, finalRight);
                if (routes.cue.active()) {
                    dest[routes.cue.left] = sample.left;
                    dest[routes.cue.right] = sample.right;
                    if (cueBlock.empty())
                        outputPeak = std::max(outputPeak, std::max(std::abs(sample.left), std::abs(sample.right)));
                } else {
                    cueScratch[frame] = sample.left;
                    cueScratch[frames + frame] = sample.right;
                }
            }
        }
        return peak;
    });
    if (cued) cued->cueMeter.publish();
    if ((buses[masterBus] || (finishCue && cueBuffer)) && failure.load(std::memory_order_acquire) == Failure::None) {
        const auto write = [&](CueBuffer* ring, StereoChannels pair, const float* l, const float* r) {
            if (pair.active()) ring->writeMix(frames, output + pair.left, output + pair.right, channels);
            else ring->writeMix(frames, l, r, 1);
        };
        if (buses[masterBus]) write(buses[masterBus], routes.master, left.data(), right.data());
        if (finishCue && cueBuffer) write(cueBuffer, routes.cue, cueScratch.data(), cueScratch.data() + frames);
    }
    return outputPeak;
}
void Engine::recordTiming(std::uint64_t elapsed) noexcept {
    const auto count = callbackCount.fetch_add(1, std::memory_order_relaxed) + 1;
    // The control thread may be blocked in a checkpoint transfer even with
    // the graph running. Publish directly to the supervisor's shared word.
    if (sharedSignals) __atomic_store_n(sharedSignals.get(), count, __ATOMIC_RELAXED);
    lastCallbackNs.store(elapsed, std::memory_order_relaxed);
    const auto peak = peakCallbackNs.load(std::memory_order_relaxed);
    if (elapsed > peak) peakCallbackNs.store(elapsed, std::memory_order_relaxed);
    if (static_cast<double>(elapsed) > outputFormat.period / outputFormat.rate * 1.0e9)
        deadlineMisses.fetch_add(1, std::memory_order_relaxed);
}
std::vector<float> Engine::renderBlock(OutputRouting routes, std::optional<double> outputRate) {
    std::lock_guard<std::mutex> control(controls);
    checkOperational();
    if (running.load(std::memory_order_acquire)) throw std::runtime_error("Offline rendering requires stopped output");
    const auto rate = outputRate.value_or(sampleRate);
    validateOutputRate(rate, sampleRate, frames, routes.role());
    const auto format = selectOutputFormat(sampleRate, frames, routes.role(),
                                           [rate](OutputFormat candidate) { return candidate.rate == rate; });
    if (!format) throw std::invalid_argument("Unsupported sample rate for selected output routes");
    if (rate != outputFormat.rate) prepareOutput(*format);
    applyOutputChannels(routes);
    const auto channels = routes.minimumWidth();
    std::vector<float> result(outputFormat.period * channels);
    render(result.data(), channels, routes);
    return result;
}
Engine::TrackPeaks Engine::trackPeaks() const noexcept {
    TrackPeaks result;
    for (std::size_t i = 0; i < tracks.size(); ++i)
        result[i] = tracks[i].meter.published.load(std::memory_order_relaxed);
    return result;
}
std::pair<Engine::TrackPeaks, Engine::TrackPeaks> Engine::routePeaks() const noexcept {
    std::pair<TrackPeaks, TrackPeaks> result{};
    if (failure.load(std::memory_order_acquire) != Failure::None) return result;
    for (std::size_t i = 0; i < tracks.size(); ++i) {
        result.first[i] = tracks[i].cueMeter.published.load(std::memory_order_relaxed);
        result.second[i] = tracks[i].directMeter.published.load(std::memory_order_relaxed);
    }
    return result;
}
float Engine::masterPeak() const noexcept {
    if (failure.load(std::memory_order_acquire) != Failure::None) return 0.0f;
    return masterMeter.published.load(std::memory_order_relaxed);
}
EngineStats Engine::stats() {
    std::lock_guard<std::mutex> control(controls);
    EngineStats result;
    // An unplugged stream can stop calling back without a stop request.
    // Report that loss, but leave callback ownership to stopUnlocked().
    result.streamOpen = stream != nullptr;
    result.running = running.load(std::memory_order_acquire) &&
                     failure.load(std::memory_order_acquire) != Failure::Ownership &&
                     Pa_IsStreamActive(stream) == 1;
    result.eligibleTracks = eligibleTracks.load(std::memory_order_relaxed);
    result.underruns = underruns.load(std::memory_order_relaxed);
    result.renderErrors = renderErrors.load(std::memory_order_relaxed);
    result.callbackCount = callbackCount.load(std::memory_order_relaxed);
    result.deadlineMisses = deadlineMisses.load(std::memory_order_relaxed);
    result.lastCallbackMs = lastCallbackNs.load(std::memory_order_relaxed) / 1.0e6;
    result.peakCallbackMs = peakCallbackNs.load(std::memory_order_relaxed) / 1.0e6;
    result.blockPeriodMs = outputFormat.period / outputFormat.rate * 1000.0;
    result.outputPeak = detail::loadPeak(outputPeakBits);
    result.backendLabel = backendLabel;
    result.outputName = outputName;
    result.outputIndex = outputIndex;
    result.outputChannels = deviceChannels.playback;
    result.inputChannels = deviceChannels.capture;
    result.realtime = realtime.stats(outputRealtimePriority);
    return result;
}
} // namespace vcpi
