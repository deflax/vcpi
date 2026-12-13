#include "runtime.hpp"
#include "cue.hpp"
#include "plugin_ownership.hpp"
#include <algorithm>
#include <chrono>
#include <cmath>
#include <exception>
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
void validateOutputRate(double rate, double graphRate, int frames, OutputRole role) {
    validateAudio(rate, frames);
    if (role == OutputRole::master && rate != graphRate)
        throw std::invalid_argument("Master output requires the graph sample rate");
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
int namedOutput(const std::string& name, const std::string& backend) {
    const auto count = Pa_GetDeviceCount();
    if (count < 0) checkPa(count, "Enumerate output devices");
    int match = paNoDevice;
    for (int i = 0; i < count; ++i) {
        const auto* device = Pa_GetDeviceInfo(i);
        if (!device || device->maxOutputChannels < 1 || !device->name || name != device->name) continue;
        const auto* host = Pa_GetHostApiInfo(device->hostApi);
        if (!backend.empty() && (!host || !host->name || backend != host->name)) continue;
        if (match != paNoDevice) throw std::invalid_argument("Ambiguous output device: " + name);
        match = i;
    }
    if (match == paNoDevice) throw std::invalid_argument("Output device not found: " + name);
    return match;
}
OutputFormat openOutput(PaStream** stream, PaStreamParameters& output, int minimumWidth,
                        double graphRate, int frames, OutputRole role, PaStreamCallback* callback, void* context) {
    const auto* device = Pa_GetDeviceInfo(output.device);
    if (!device || minimumWidth > device->maxOutputChannels)
        throw std::invalid_argument("Selected output channels are unavailable on this device");
    output.sampleFormat = paFloat32;
    output.suggestedLatency = device->defaultLowOutputLatency;
    // Some devices require the full interface width. Prefer the narrowest
    // supported format that includes every requested channel.
    PaError last = paInvalidChannelCount;
    auto format = selectOutputFormat(graphRate, frames, role, [&](OutputFormat candidate) {
        for (int count = minimumWidth; count <= device->maxOutputChannels; ++count) {
            output.channelCount = count;
            last = Pa_IsFormatSupported(nullptr, &output, candidate.rate);
            if (last != paNoError) continue;
            PaStream* opened = nullptr;
            last = Pa_OpenStream(&opened, nullptr, &output, candidate.rate, candidate.period,
                                 paDitherOff | paClipOff, callback, context);
            if (last == paInvalidChannelCount) continue;
            if (last != paNoError) return false;
            *stream = opened;
            return true;
        }
        return false;
    });
    if (!format)
        throw std::runtime_error(std::string(role == OutputRole::master ? "Open output stream: " : "No compatible cue output format: ")
                                 + Pa_GetErrorText(last));
    const auto* info = Pa_GetStreamInfo(*stream);
    if (!info) throw std::runtime_error("Output stream has no sample rate");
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
        elapsed += count;
        if (elapsed == bucketFrames) {
            previous = current;
            current = 0;
            elapsed = 0;
        }
        first += count;
    }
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
    for (auto& track : tracks) track.meter.reset();
    masterMeter.reset();
}
void Engine::resetCue() noexcept {
    if (cueBuffer) cueBuffer->reset();
    std::fill(cueBlock.begin(), cueBlock.end(), 0.0f);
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
void Engine::applyControls() noexcept {
    // Disarm has priority over the input FIFO and control RPCs. The fence
    // also invalidates commands still in transit, but not a later reopening.
    const auto firstCue = sharedSignals ? __atomic_load_n(sharedSignals.get() + 1, __ATOMIC_RELAXED) : 0;
    if (cueIndex >= 0 && cueSequence < firstCue) {
        resetCue();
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
        switch (command.type) {
            case CommandType::Attach:
                if (cueIndex == command.index && cueMix < 1.0f) resetCue();
                tracks[command.index].transport = command.transport;
                tracks[command.index].enabled = command.enabled;
                tracks[command.index].failureReported = false;
                tracks[command.index].eqMemory = {};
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
                    if (tracks[i].enabled && !command.mixerTracks[i].enabled &&
                        (cueMix > 0.0f || static_cast<int>(i) == cueIndex)) resetCue();
                    tracks[i].enabled = command.mixerTracks[i].enabled;
                    tracks[i].gain = command.mixerTracks[i].gain;
                    tracks[i].muted = command.mixerTracks[i].muted;
                    tracks[i].solo = command.mixerTracks[i].solo;
                    tracks[i].applyEq(command.mixerTracks[i].eq);
                }
                masterGain = command.gain;
                updateEligibility();
                break;
            case CommandType::CueBuffer:
                resetCue();
                cueBuffer = command.cue;
                cueIndex = -1;
                break;
            case CommandType::CueRoute:
                if (command.cueSequence < firstCue) break;
                cueSequence = command.cueSequence;
                if ((cueIndex != command.index &&
                     (cueIndex < 0 || command.index < 0 || cueMix < 1.0f || command.cueMix < 1.0f)) ||
                    (cueGain != 0.0f && command.gain == 0.0f)) resetCue();
                cueIndex = command.index;
                cueGain = command.gain;
                cueMix = command.cueMix;
                break;
            case CommandType::OutputChannels: outputRoutes = command.routes; break;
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
                    const EqGains& eq, bool enabled) {
    validateTrack(index);
    const auto scalar = validateGain(gain);
    if (transport && transport->frameCount() != frames) throw std::invalid_argument("Transport block size differs from engine");
    std::lock_guard<std::mutex> control(controls);
    checkOperational();
    Command command{CommandType::Attach, index, transport.get(), scalar, muted, solo, enabled};
    command.attachEq = prepareEq(eq, tracks[index].eq);
    if (transport) {
        for (std::size_t i = 0; i < retained.size(); ++i)
            if (i != static_cast<std::size_t>(index) && retained[i] && retained[i]->filePath() == transport->filePath())
                throw std::invalid_argument("A transport can be attached to only one output track");
        pendingRetirement.push_back(transport);
    }
    submitControl(command);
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
    // The previous command was acknowledged; render only reads coefficients.
    for (std::size_t i = 0; i < mixing.size(); ++i) {
        const auto& [trackGain, muted, solo, eq, enabled] = mixing[i];
        command.mixerTracks[i] = {validateGain(trackGain), muted, solo, enabled, prepareEq(eq, tracks[i].eq)};
    }
    submitControl(command);
}
void Engine::setMasterEffects(const std::vector<std::shared_ptr<Plugin>>& chain) {
    validateEffects(chain, sampleRate, frames);
    std::lock_guard<std::mutex> control(controls);
    checkOperational();
    if (running.load(std::memory_order_acquire)) throw std::runtime_error("Stop output before changing master effects");
    masterEffects = chain;
}
void Engine::attachCue(std::shared_ptr<CueBuffer> buffer) {
    std::lock_guard<std::mutex> control(controls);
    checkOperational();
    if (buffer && cueScratch.empty()) cueScratch.resize(static_cast<std::size_t>(frames) * 2);
    pendingCue = std::move(buffer);
    Command command{CommandType::CueBuffer};
    command.cue = pendingCue.get();
    submitControl(command);
    retainedCue = std::move(pendingCue);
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
void Engine::start(int deviceIndex, const std::string& deviceName, const std::string& backend, OutputRouting routes) {
    std::lock_guard<std::mutex> control(controls);
    checkOperational();
    if (running.load(std::memory_order_acquire)) throw std::runtime_error("Output already started");
    masterMeter.reset();
    PortAudioSession session;
    const auto selected = !deviceName.empty() ? namedOutput(deviceName, backend) :
                          deviceIndex == -1 ? Pa_GetDefaultOutputDevice() : deviceIndex;
    const auto* device = Pa_GetDeviceInfo(selected);
    if (!device) throw std::invalid_argument("No compatible output device");
    const auto* host = Pa_GetHostApiInfo(device->hostApi);
    PaStreamParameters output{};
    output.device = selected;
    try {
        prepareOutput(openOutput(&stream, output, routes.minimumWidth(), sampleRate, frames,
                                 routes.role(), &Engine::callback, this));
    } catch (...) {
        if (stream) stopUnlocked();
        throw;
    }
    outputSession.emplace(std::move(session));
    outputChannels = output.channelCount;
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
    if (routes.minimumWidth() > outputChannels) throw std::invalid_argument("Reopen output for additional channels");
    if (!cueBlock.empty() && !routes.cueOnly())
        throw std::invalid_argument("Master output requires the graph sample rate");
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
    outputChannels = 0;
    prepareOutput({sampleRate, static_cast<unsigned long>(frames)});
    outputSession.reset();
    running.store(false, std::memory_order_release);
    realtime.reset();
    applyControls();
    resetPeaks();
    resetCue();
    if (failure.load(std::memory_order_acquire) == Failure::None) reconcileRetained();
    if (stopError != paNoError && stopError != paStreamIsStopped)
        checkPa(stopError, "Stop output stream (abort and close succeeded)");
}
void Engine::stop() { std::lock_guard<std::mutex> control(controls); stopUnlocked(); }
void Engine::shutdown() {
    std::lock_guard<std::mutex> control(controls);
    if (closed) return;
    stopUnlocked();
    cueBuffer = nullptr;
    retainedCue.reset();
    pendingCue.reset();
    for (auto& track : tracks) track.transport = nullptr;
    for (auto& item : retained) item.reset();
    pendingRetirement.clear();
    masterEffects.clear();
    closed = true;
}
int Engine::callback(const void*, void* output, unsigned long count, const PaStreamCallbackTimeInfo*, PaStreamCallbackFlags flags, void* context) noexcept {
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
        engine.resetCue();
        std::fill_n(static_cast<float*>(output), static_cast<std::size_t>(count) * engine.outputChannels, 0.0f);
        engine.renderErrors.fetch_add(1, std::memory_order_relaxed);
        return paContinue;
    }
    engine.render(static_cast<float*>(output), engine.outputChannels, engine.outputRoutes);
    return paContinue;
}
void Engine::prepareOutput(OutputFormat format) {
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
            renderGraph(cueBlock.data() + 2, 2, {{}, {0, 1}});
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
void Engine::render(float* output, int channels, const OutputRouting& routes) noexcept {
    const auto started = Clock::now();
    applyControls();
    float peak = 0.0f;
    if (failure.load(std::memory_order_acquire) == Failure::None) {
        peak = cueBlock.empty() ? renderGraph(output, channels, routes)
                                : renderCueOutput(output, channels, routes.cue);
    }
    // A control timeout during third-party DSP must never publish late audio.
    if (failure.load(std::memory_order_acquire) != Failure::None) {
        std::fill_n(output, outputFormat.period * channels, 0.0f);
        eligibleTracks.store(0, std::memory_order_relaxed);
        resetPeaks();
        resetCue();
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
    if (channels != 2 || !routes.master.active()) std::fill_n(output, samples, 0.0f);
    const bool sendCue = (routes.cue.active() || cueBuffer) && cueIndex >= 0 && cueGain > 0.0f;
    const auto* cued = sendCue && cueMix < 1.0f ? &tracks[cueIndex] : nullptr;
    const float* cueLeft = nullptr;
    const float* cueRight = nullptr;
    bool cueWritten = false;
    int eligible = 0;
    for (auto& track : tracks) {
        if (!track.transport) continue;
        const auto failure = track.transport->shared().failureState.load(std::memory_order_acquire);
        if (!track.failureReported && failure >= TransportFailure::render) {
            if (failure == TransportFailure::render)
                renderErrors.fetch_add(1, std::memory_order_relaxed);
            track.failureReported = true;
            track.meter.reset();
            if (&track == cued) resetCue();
        }
        // A failed source remains a mixer strip (notably for solo exclusion),
        // but even a previously submitted block must not reach either bus.
        if (track.failureReported) continue;
        const bool received = track.transport->consumePrevious(trackLeft.data(), trackRight.data());
        track.transport->request();
        const bool cueThisTrack = &track == cued && track.enabled;
        if (track.eligible) ++eligible;
        if (!received || (!track.eligible && !cueThisTrack)) {
            track.filterInterrupted = true;
            if (track.eligible) {
                // A miss advances the meter's silence window, but feeding
                // zeros through the recursive EQ would emit its previous tail.
                track.meter.accumulate(frames, peakBucketFrames, [](int, int, float peak) { return peak; });
                track.meter.publish();
            }
            continue;
        }
        if (track.filterInterrupted) {
            track.eqMemory = {};
            track.filterInterrupted = false;
        }
        track.filter(trackLeft.data(), trackRight.data(), frames);
        if (cueThisTrack && routes.cue.active()) {
            // Keep the post-EQ, pre-fader tap in its own destination channels
            // until the post-limiter master is available, without a ring hop.
            for (int frame = 0; frame < frames; ++frame) {
                auto* dest = output + static_cast<std::size_t>(frame) * channels;
                dest[routes.cue.left] = trackLeft[frame];
                dest[routes.cue.right] = trackRight[frame];
            }
        }
        if (cueThisTrack && cueBuffer) {
            if (cueMix == 0.0f) {
                cueBuffer->write(frames, trackLeft.data(), trackRight.data(), cueGain, {}, 0.0f);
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
        PluginOwnership ownership;
        if (!ownership.tryAcquire(nullptr, masterEffects)) {
            // Contention drops this entire block just like a DSP exception.
            renderErrors.fetch_add(1, std::memory_order_relaxed);
            masterMeter.reset();
            std::fill(left.begin(), left.end(), 0.0f);
            std::fill(right.begin(), right.end(), 0.0f);
        } else {
            try {
                for (std::size_t i = 0; i < masterEffects.size(); ++i) {
                    if (i != 0) {
                        // The mix is finite, but the preceding insert may not be.
                        for (int frame = 0; frame < frames; ++frame) {
                            left[frame] = finiteOrZero(left[frame]);
                            right[frame] = finiteOrZero(right[frame]);
                        }
                    }
                    masterEffects[i]->process(left.data(), right.data(), masterMidi);
                }
            } catch (...) {
                renderErrors.fetch_add(1, std::memory_order_relaxed);
                masterMeter.reset();
                std::fill(left.begin(), left.end(), 0.0f);
                std::fill(right.begin(), right.end(), 0.0f);
            }
        }
    }
    float outputPeak = 0.0f;
    const float focusGain = cueGain * (1.0f - cueMix), previewGain = cueGain * cueMix;
    const bool directCue = sendCue && routes.cue.active();
    const bool ringNeedsMaster = sendCue && cueBuffer && cueMix > 0.0f;
    masterMeter.accumulate(frames, peakBucketFrames, [&](int first, int end, float peak) {
        for (int frame = first; frame < end; ++frame) {
            const auto l = left[frame] * masterGain, r = right[frame] * masterGain;
            const auto finiteLeft = finiteOrZero(l), finiteRight = finiteOrZero(r);
            peak = std::max(peak, std::max(std::abs(finiteLeft), std::abs(finiteRight)));
            const auto finalLeft = std::clamp(finiteLeft, -1.0f, 1.0f);
            const auto finalRight = std::clamp(finiteRight, -1.0f, 1.0f);
            auto* dest = output + static_cast<std::size_t>(frame) * channels;
            if (routes.master.active()) {
                dest[routes.master.left] = finalLeft;
                dest[routes.master.right] = finalRight;
                outputPeak = std::max(outputPeak, std::max(std::abs(finalLeft), std::abs(finalRight)));
            } else if (ringNeedsMaster) {
                // Silent clock feeding a separate cue sink: the master still
                // exists for preview, but must never reach this device.
                left[frame] = finalLeft;
                right[frame] = finalRight;
            }
            if (directCue) {
                const auto cueL = cueSample(dest[routes.cue.left], focusGain, finalLeft, previewGain);
                const auto cueR = cueSample(dest[routes.cue.right], focusGain, finalRight, previewGain);
                dest[routes.cue.left] = cueL;
                dest[routes.cue.right] = cueR;
                if (cueBlock.empty()) outputPeak = std::max(outputPeak, std::max(std::abs(cueL), std::abs(cueR)));
            }
        }
        return peak;
    });
    if (sendCue && cueBuffer && !cueWritten && failure.load(std::memory_order_acquire) == Failure::None) {
        CueBuffer::MasterView master{};
        if (ringNeedsMaster) {
            if (routes.master.active())
                master = {output + routes.master.left, output + routes.master.right, static_cast<std::size_t>(channels)};
            else master = {left.data(), right.data(), 1};
        }
        cueBuffer->write(frames, cueLeft, cueRight, focusGain, master, previewGain);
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
    const auto channels = routes.minimumWidth();
    std::vector<float> result(outputFormat.period * channels);
    render(result.data(), channels, routes);
    return result;
}
std::array<float, Engine::trackCount> Engine::trackPeaks() const noexcept {
    std::array<float, trackCount> result;
    for (std::size_t i = 0; i < tracks.size(); ++i)
        result[i] = tracks[i].meter.published.load(std::memory_order_relaxed);
    return result;
}
float Engine::masterPeak() const noexcept {
    if (failure.load(std::memory_order_acquire) != Failure::None) return 0.0f;
    return masterMeter.published.load(std::memory_order_relaxed);
}
EngineStats Engine::stats() {
    std::lock_guard<std::mutex> control(controls);
    EngineStats result;
    result.running = running.load(std::memory_order_acquire);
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
    result.outputChannels = outputChannels;
    result.realtime = realtime.stats(outputRealtimePriority);
    return result;
}
} // namespace vcpi
