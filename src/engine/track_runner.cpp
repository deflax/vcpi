#include "runtime.hpp"
#include "cue.hpp"
#include "plugin_ownership.hpp"
#include <algorithm>
#include <chrono>
#include <cmath>
#include <cstdlib>
#include <cstring>
#include <exception>
#include <stdexcept>
#include <unistd.h>
#include <time.h>

namespace vcpi {
namespace {
using Clock = std::chrono::steady_clock;
// JUCE's VST3 input conversion stops after 2048 messages. Even a
// deck can pass the transport MIDI through to a VST3 insert.
constexpr std::uint32_t midiBlockLimit = 2048;
bool threadCpuNanoseconds(std::uint64_t& result) noexcept {
    timespec now{};
    if (::clock_gettime(CLOCK_THREAD_CPUTIME_ID, &now) != 0) return false;
    result = static_cast<std::uint64_t>(now.tv_sec) * 1000000000ULL
        + static_cast<std::uint64_t>(now.tv_nsec);
    return true;
}
struct GateRelease {
    Ownership& gate;
    ~GateRelease() { gate.release(); }
};
struct WakeAfterControl {
    Transport& transport;
    ~WakeAfterControl() { transport.notify(); }
};
void checkFailure(const Transport& transport) {
    const auto& shared = transport.shared();
    if (shared.failureState.load(std::memory_order_acquire) >= TransportFailure::render)
        throw std::runtime_error(shared.failure.data());
}
void appendMidi(juce::MidiBuffer& buffer, const MidiCell& cell) {
    // JUCE MidiBuffer's public raw storage: native int32 time,
    // uint16 length, bytes. Every event is time zero and already FIFO ordered.
    // Appending avoids MidiBuffer::addEvent's quadratic ordered-insertion scan.
    static_assert(JUCE_MAJOR_VERSION == 9 && JUCE_MINOR_VERSION == 0 && JUCE_BUILDNUMBER == 7,
                  "Recheck MidiBuffer raw encoding when upgrading JUCE");
    const std::int32_t time = 0;
    const auto length = static_cast<std::uint16_t>(cell.size);
    std::array<juce::uint8, sizeof(time) + sizeof(length)> prefix{};
    std::memcpy(prefix.data(), &time, sizeof(time));
    std::memcpy(prefix.data() + sizeof(time), &length, sizeof(length));
    buffer.data.addArray(prefix.data(), static_cast<int>(prefix.size()));
    buffer.data.addArray(cell.bytes.data(), static_cast<int>(cell.size));
}
} // namespace

TrackRunner::TrackRunner(std::shared_ptr<Transport> blocks, std::shared_ptr<Plugin> plugin, double rate, int size)
    : transport(std::move(blocks)), instrument(std::move(plugin)), sampleRate(rate),
      frames((validateAudio(rate, size), size)) {
    if (!transport || transport->frameCount() != size || !instrument || instrument->isEffect() || !instrument->compatible(rate, size))
        throw std::invalid_argument("TrackRunner requires a compatible instrument and transport");
    block.setSize(std::max(2, instrument->inputChannels()), frames, false, true);
#if defined(__APPLE__)
    // Read before spawning the render thread; changing the process environment
    // afterward must not change the mode of an existing runner.
    const auto* realtime = std::getenv("VCPI_MACOS_TRACK_REALTIME");
    if (realtime != nullptr) {
        if (std::strcmp(realtime, "0") == 0) macosTrackRealtime = false;
        else if (std::strcmp(realtime, "1") != 0)
            throw std::invalid_argument("VCPI_MACOS_TRACK_REALTIME must be 0 or 1");
    }
#endif
    midi.ensureSize(midiStorageBytes);
    std::uint32_t empty = 0;
    if (!transport->shared().rendererPid.compare_exchange_strong(empty, static_cast<std::uint32_t>(::getpid()), std::memory_order_acq_rel))
        throw std::invalid_argument("Transport already has a native renderer");
    observedMidi = transport->shared().midiRead.load(std::memory_order_acquire);
    transport->shared().realtime.reset(true);
    try {
        instrument->attachDeckTransport(*transport);
        thread = std::thread(&TrackRunner::run, this);
    } catch (...) {
        instrument->detachDeckTransport(*transport);
        transport->shared().realtime.reset();
        transport->shared().rendererPid.store(0, std::memory_order_release);
        throw;
    }
}
TrackRunner::~TrackRunner() { shutdown(); }
void TrackRunner::collectMidi(std::uint32_t end) {
    const auto available = static_cast<std::uint32_t>(end - observedMidi);
    // A barrier may have observed newer MIDI than the last output request.
    if (available > midiCapacity) return;
    // Stopped barriers can stage part or all of the next block. Neither a
    // second barrier nor the render request gets a fresh budget until DSP runs.
    const auto buffered = observedMidi - transport->shared().midiRead.load(std::memory_order_relaxed);
    const auto count = std::min(available, midiBlockLimit - buffered);
    for (std::uint32_t i = 0; i < count; ++i) {
        const auto& cell = transport->shared().midi[observedMidi % midiCapacity];
        appendMidi(midi, cell);
        ++observedMidi;
    }
}
const char* TrackRunner::process() {
    auto* const left = block.getWritePointer(0);
    auto* const right = block.getWritePointer(1);
    if (input) {
        input->readCapture(left, right, frames);
        if (instrument->inputChannels() == 1)
            for (int i = 0; i < frames; ++i) left[i] = 0.5f * left[i] + 0.5f * right[i];
        for (int channel = 2; channel < block.getNumChannels(); ++channel)
            block.clear(channel, 0, frames);
    } else {
        block.clear();
    }
    if (const auto* error = instrument->process(left, right, midi, input ? &block : nullptr)) return error;
    for (const auto& effect : effects) {
        // Clear bad input before it can poison an insert's feedback state.
        for (int frame = 0; frame < frames; ++frame) {
            if (!std::isfinite(left[frame])) left[frame] = 0.0f;
            if (!std::isfinite(right[frame])) right[frame] = 0.0f;
        }
        if (const auto* error = effect->process(left, right, midi)) return error;
    }
    midi.clear();
    // Release only this block's prefix. The remaining FIFO cells stay reserved.
    transport->shared().midiRead.store(observedMidi, std::memory_order_release);
    return nullptr;
}
void TrackRunner::run() noexcept {
    // Complete promotion (including a nonterminal denial) before any barrier ACK.
#if defined(__APPLE__)
    if (macosTrackRealtime) {
        transport->shared().realtime.promote(trackRealtimePriority, frames / sampleRate);
    } else {
        transport->shared().realtime.leaveUnchanged();
    }
#else
    transport->shared().realtime.promote(trackRealtimePriority, frames / sampleRate);
#endif
    const bool polling = transport->shared().wakeupMode == WakeupMode::poll;
    bool shouldWait = !polling;
    while (!stopping.load(std::memory_order_acquire)) {
        try {
            // Notifications remain durable/coalesced. Polling checks for work
            // first and sleeps only after an iteration could make no progress.
            if (shouldWait) transport->waitForWork();
            shouldWait = true;
            if (stopping.load(std::memory_order_acquire)) break;
            if (!gate.tryAcquire()) continue;
            GateRelease release{gate};
            const auto ticket = flushTicket.load(std::memory_order_acquire);
            if (ticket != flushedTicket.load(std::memory_order_relaxed)) {
                collectMidi(flushEnd.load(std::memory_order_acquire));
                flushedTicket.store(ticket, std::memory_order_release);
                shouldWait = !polling;
            }
            PluginOwnership pluginLocks;
            if (pluginLocks.tryAcquire(instrument.get(), effects)) {
                std::uint64_t sequence = 0, timingState = 0, requestedNs = 0;
                std::uint32_t end = 0;
                if (transport->takeRequest(sequence, end, timingState, requestedNs) && sequence > renderedSequence) {
                    collectMidi(end);
                    const bool timed = requestedNs != 0 && transport->timingActive(timingState);
                    const auto startedNs = timed ? monotonicNanoseconds() : 0;
                    std::uint64_t cpuStartedNs = 0, cpuFinishedNs = 0;
                    const bool cpuStarted = timed && threadCpuNanoseconds(cpuStartedNs);
                    if (const auto* error = process()) {
                        transport->setFailure(error);
                        stopping.store(true, std::memory_order_release);
                        break;
                    }
                    const bool cpuFinished = timed && threadCpuNanoseconds(cpuFinishedNs);
                    const auto finishedNs = timed ? monotonicNanoseconds() : 0;
                    if (timed) {
                        const bool cpuValid = cpuStarted && cpuFinished && cpuFinishedNs >= cpuStartedNs;
                        transport->recordTiming(timingState, requestedNs, startedNs, finishedNs,
                                                cpuValid, cpuValid ? cpuFinishedNs - cpuStartedNs : 0);
                    }
                    transport->submit(sequence, block.getReadPointer(0), block.getReadPointer(1));
                    renderedSequence = sequence;
                    shouldWait = !polling;
                }
            }
        } catch (const std::exception& error) {
            transport->setFailure(error.what());
            stopping.store(true, std::memory_order_release);
        } catch (...) {
            transport->setFailure("Unknown native track render failure");
            stopping.store(true, std::memory_order_release);
        }
    }
    transport->shared().realtime.exited();
}
void TrackRunner::barrier() {
    std::lock_guard<std::mutex> control(controls);
    checkFailure(*transport);
    if (stopping.load(std::memory_order_acquire)) throw std::runtime_error("TrackRunner is shut down");
    const auto sequence = transport->shared().sequence.load(std::memory_order_acquire);
    const auto end = transport->shared().midiWrite.load(std::memory_order_acquire);
    flushEnd.store(end, std::memory_order_release);
    const auto ticket = flushTicket.fetch_add(1, std::memory_order_release) + 1;
    transport->notify();
    const auto deadline = Clock::now() + std::chrono::seconds(5);
    while (flushedTicket.load(std::memory_order_acquire) < ticket || transport->shared().submitted.load(std::memory_order_acquire) < sequence) {
        checkFailure(*transport);
        if (stopping.load(std::memory_order_acquire)) throw std::runtime_error("TrackRunner stopped before barrier");
        if (Clock::now() >= deadline) {
            transport->setFailure("Native track barrier timed out");
            stopping.store(true, std::memory_order_release);
            transport->notify();
            throw NativeTimeout("Native track barrier timed out");
        }
        std::this_thread::sleep_for(std::chrono::microseconds(100));
    }
}
void TrackRunner::setEffects(const std::vector<std::shared_ptr<Plugin>>& chain) {
    std::lock_guard<std::mutex> control(controls);
    checkFailure(*transport);
    if (stopping.load(std::memory_order_acquire)) throw std::runtime_error("TrackRunner is shut down");
    validateEffects(chain, sampleRate, frames, instrument.get());
    WakeAfterControl wake{*transport};
    ControlOwnership ownership(gate);
    effects = chain;
}
void TrackRunner::attachInput(std::shared_ptr<CueBuffer> source) {
    std::lock_guard<std::mutex> control(controls);
    checkFailure(*transport);
    if (stopping.load(std::memory_order_acquire)) throw std::runtime_error("TrackRunner is shut down");
    if (!instrument->inputChannels()) return;
    WakeAfterControl wake{*transport};
    ControlOwnership ownership(gate);
    input.swap(source); // Release the retired mapping after leaving the gate.
}
std::vector<float> TrackRunner::renderOnce() {
    std::lock_guard<std::mutex> control(controls);
    checkFailure(*transport);
    if (stopping.load(std::memory_order_acquire)) throw std::runtime_error("TrackRunner is shut down");
    WakeAfterControl wake{*transport};
    ControlOwnership ownership(gate);
    PluginOwnership pluginLocks;
    pluginLocks.acquire(instrument.get(), effects);
    collectMidi(transport->shared().midiWrite.load(std::memory_order_acquire));
    if (const auto* error = process()) throw std::runtime_error(error);
    std::vector<float> result(static_cast<std::size_t>(frames) * 2);
    const auto* left = block.getReadPointer(0);
    const auto* right = block.getReadPointer(1);
    float peak = 0.0f;
    for (int frame = 0; frame < frames; ++frame) {
        result[static_cast<std::size_t>(frame) * 2] = left[frame];
        result[static_cast<std::size_t>(frame) * 2 + 1] = right[frame];
        peak = detail::peakSample(detail::peakSample(peak, left[frame]), right[frame]);
    }
    detail::storePeak(transport->shared().audioPeakBits, peak);
    transport->shared().progress.fetch_add(1, std::memory_order_relaxed);
    return result;
}
void TrackRunner::shutdown() {
    std::lock_guard<std::mutex> control(controls);
    if (!thread.joinable()) return; // A successor may already own the shared renderer claim.
    stopping.store(true, std::memory_order_release);
    transport->notify();
    thread.join();
    instrument->detachDeckTransport(*transport);
    transport->shared().rendererPid.store(0, std::memory_order_release);
    // A retired runner can outlive its owner. Drop the chain while shutdown
    // is still supervised, after the render thread has stopped using it.
    effects.clear();
    input.reset();
    instrument.reset();
}
} // namespace vcpi
