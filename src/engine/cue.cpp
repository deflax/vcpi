#include "cue.hpp"
#include "mapping_storage.hpp"
#include "transport.hpp"
#include <juce_core/juce_core.h>
#include <algorithm>
#include <array>
#include <cerrno>
#include <cmath>
#include <cstring>
#include <exception>
#include <fcntl.h>
#include <limits>
#include <new>
#include <stdexcept>
#include <sys/mman.h>
#include <sys/stat.h>
#include <unistd.h>

namespace vcpi {
namespace {
constexpr std::uint64_t cueMagic = 0x5643504943554532ULL; // VCPI CUE2
static_assert(std::atomic<std::uint64_t>::is_always_lock_free, "Cue transport requires lock-free 64-bit atomics");
static_assert(sizeof(Stereo) == sizeof(std::uint64_t));
std::uint64_t ringCapacity(int frames) {
    if (frames < 1 || frames > 65536) throw std::invalid_argument("Invalid cue block size");
    // Power of two for cheap indexing. A small minimum also accommodates the
    // minimum one-frame sink callback when master and sink rates differ greatly.
    std::uint64_t size = 512;
    while (size < 8 * static_cast<unsigned>(frames)) size *= 2;
    return size;
}
std::runtime_error fileError(const char* operation) {
    return std::runtime_error(std::string(operation) + ": " + std::strerror(errno));
}
Stereo unpack(std::uint64_t bits) noexcept {
    Stereo sample;
    std::memcpy(&sample, &bits, sizeof(sample));
    return sample;
}
void checkCuePa(PaError error, const char* operation) {
    if (error != paNoError) throw std::runtime_error(std::string(operation) + ": " + Pa_GetErrorText(error));
}
}

// No pointers or consumer-owned fields in the mapping. Position counters are
// absolute producer-frame numbers; individual frames are atomic stereo pairs so
// even a producer lapping a suspended reader never races a non-atomic access.
struct alignas(64) CueBuffer::Header {
    std::uint64_t magic = cueMagic, frames, bytes;
    std::atomic<std::uint64_t> reserved{0}, committed{0}, resetFloor{0};
    std::atomic<std::uint64_t> generation{0};
};
CueBuffer::CueBuffer(const std::string& filePath, int frames, bool create)
    : path(filePath), blockSize(frames), capacity(ringCapacity(frames)) {
    static_assert(alignof(Header) >= alignof(Slot));
    mappedBytes = sizeof(Header) + capacity * sizeof(Slot);
    const int fd = ::open(path.c_str(), O_CLOEXEC | (create ? O_RDWR | O_CREAT | O_EXCL : O_RDWR), 0600);
    if (fd < 0) throw fileError("Open cue buffer");
    void* mapping = MAP_FAILED;
    try {
        if (create) reserveMapping(fd, static_cast<off_t>(mappedBytes), "Reserve cue buffer");
        struct stat status{};
        if (::fstat(fd, &status) != 0) throw fileError("Stat cue buffer");
        if (!S_ISREG(status.st_mode) || status.st_size != static_cast<off_t>(mappedBytes))
            throw std::invalid_argument("Cue buffer layout/size mismatch");
        mapping = ::mmap(nullptr, mappedBytes, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
        if (mapping == MAP_FAILED) throw fileError("Map cue buffer");
        auto* audio = static_cast<unsigned char*>(mapping) + sizeof(Header);
        if (create) {
            header = new (mapping) Header{};
            header->frames = frames;
            header->bytes = mappedBytes;
            slots = new (audio) Slot[capacity];
            for (std::uint64_t i = 0; i < capacity; ++i) slots[i].store(0, std::memory_order_relaxed);
        } else {
            // Caller hands off the path only after the creator constructor returns.
            header = static_cast<Header*>(mapping);
            if (header->magic != cueMagic || header->frames != static_cast<unsigned>(frames) || header->bytes != mappedBytes)
                throw std::invalid_argument("Incompatible cue buffer header");
            slots = reinterpret_cast<Slot*>(audio);
            const volatile auto* pages = static_cast<unsigned char*>(mapping);
            for (std::size_t i = 0; i < mappedBytes; i += 4096) (void)pages[i];
        }
    } catch (...) {
        if (mapping != MAP_FAILED) ::munmap(mapping, mappedBytes);
        ::close(fd);
        if (create) ::unlink(path.c_str());
        throw;
    }
    ::close(fd);
}
CueBuffer::~CueBuffer() { ::munmap(header, mappedBytes); }
void CueBuffer::reset() noexcept {
    header->resetFloor.store(header->committed.load(std::memory_order_relaxed), std::memory_order_release);
    // Even successive resets at the same producer position break a take.
    header->generation.fetch_add(1, std::memory_order_release);
}
template<typename SampleAt>
void CueBuffer::writeFrames(unsigned long frames, SampleAt sampleAt) noexcept {
    if (!frames) return;
    const auto begin = header->committed.load(std::memory_order_relaxed);
    const auto end = begin + frames;
    header->reserved.store(end, std::memory_order_relaxed);
    // If a reader sees *any* overwritten slot, its trailing acquire fence must
    // also see this reservation, even before the whole write is committed.
    std::atomic_thread_fence(std::memory_order_release);
    for (unsigned long i = frames > capacity ? frames - capacity : 0; i < frames; ++i) {
        const auto sample = sampleAt(i);
        std::uint64_t bits;
        std::memcpy(&bits, &sample, sizeof(bits));
        slots[(begin + i) & (capacity - 1)].store(bits, std::memory_order_relaxed);
    }
    header->committed.store(end, std::memory_order_release);
}
void CueBuffer::writeMix(int frames, const float* left, const float* right, int stride) noexcept {
    writeFrames(frames, [&](unsigned long i) { return Stereo{left[i * stride], right[i * stride]}; });
}
void CueBuffer::writeTrack(int frames, const float* left, const float* right, float gain, AudioDelay<Stereo>& delay) noexcept {
    writeFrames(frames, [&](unsigned long i) {
        return delay.push(left ? Stereo{cueSample(left[i], gain, 0, 0), cueSample(right[i], gain, 0, 0)} : Stereo{});
    });
}
void CueBuffer::writeCapture(const float* input, unsigned long frames, int channels, StereoChannels pair) noexcept {
    writeFrames(frames, [&](unsigned long i) {
        if (!input) return Stereo{};
        const auto* frame = input + i * channels;
        const auto l = frame[pair.left], r = frame[pair.right];
        return Stereo{std::isfinite(l) ? l : 0.0f, std::isfinite(r) ? r : 0.0f};
    });
}
void CueBuffer::read(float* out, unsigned long frames, int channels, double ratio, StereoChannels pair) noexcept {
    // All formats are validated before use. Never silence unrelated pairs,
    // even on startup, reset or underrun of this individual ring.
    readStereo(out + pair.left, out + pair.right, frames, channels, ratio);
}
void CueBuffer::readCapture(float* left, float* right, unsigned long frames) noexcept {
    readStereo(left, right, frames, 1, 1.0);
}
void CueBuffer::beginRecording(std::int64_t skipFrames) {
    if (skipFrames < 0) throw std::invalid_argument("Recording skip must be nonnegative");
    const auto generation = header->generation.load(std::memory_order_acquire);
    recording = Recording{header->committed.load(std::memory_order_acquire) + skipFrames, generation};
}
std::size_t CueBuffer::readRecording(float* output, std::size_t frames) {
    if (!recording) throw std::logic_error("Recording has not started");
    const auto first = recording->cursor;
    const auto end = header->committed.load(std::memory_order_acquire);
    const auto available = end > first ? end - first : 0;
    if (available > capacity) throw std::runtime_error("Recording buffer overrun");
    const auto count = std::min<std::size_t>(frames, available);
    for (std::size_t i = 0; i < count; ++i) {
        const auto bits = slots[(first + i) & (capacity - 1)].load(std::memory_order_relaxed);
        std::memcpy(output + 2 * i, &bits, sizeof(bits));
    }
    // Pair with writeFrames' reservation fence, including writes still in flight.
    std::atomic_thread_fence(std::memory_order_acquire);
    const auto reserved = header->reserved.load(std::memory_order_relaxed);
    if (reserved > first && reserved - first > capacity) throw std::runtime_error("Recording buffer overrun");
    if (header->generation.load(std::memory_order_acquire) != recording->generation)
        throw std::runtime_error("Recording input reset");
    recording->cursor += count;
    return count;
}
void CueBuffer::readStereo(float* left, float* right, unsigned long frames, int stride, double ratio) noexcept {
    const auto silenceFrom = [&](unsigned long i) {
        for (; i < frames; ++i) left[i * stride] = right[i * stride] = 0.0f;
    };
    const auto floor = header->resetFloor.load(std::memory_order_acquire);
    const auto end = header->committed.load(std::memory_order_acquire);
    if (floor != observedReset) {
        observedReset = cursor = floor;
        primed = false;
    }
    const auto target = 3 * static_cast<std::uint64_t>(std::max(blockSize, static_cast<int>(std::ceil(ratio))));
    const auto available = end - cursor;
    if (available > std::min(capacity, 2 * target + blockSize)) primed = false;
    if (!primed) {
        if (available < target) {
            silenceFrom(0);
            return;
        }
        // Return to live material after underrun, startup or a stalled sink.
        cursor = end - target;
        filteredError = fraction = 0;
        primed = true;
    }
    const auto first = cursor;
    const double error = (static_cast<double>(end - cursor) - fraction) / target - 1.0;
    // Filter block-arrival jitter before applying a proportional clock trim.
    // An occupancy offset, not a series of dropped/duplicated frames, absorbs
    // steady oscillator error. The nominal ratio handles 44.1/48 kHz directly.
    filteredError += std::min(1.0, frames * ratio / (64.0 * blockSize)) * (error - filteredError);
    const double step = ratio * (1.0 + std::clamp(0.02 * filteredError, -0.01, 0.01));
    unsigned long i = 0;
    for (; i < frames && end - cursor >= 2; ++i) {
        const auto a = unpack(slots[cursor & (capacity - 1)].load(std::memory_order_relaxed));
        const auto b = unpack(slots[(cursor + 1) & (capacity - 1)].load(std::memory_order_relaxed));
        left[i * stride] = static_cast<float>(a.left + fraction * (static_cast<double>(b.left) - a.left));
        right[i * stride] = static_cast<float>(a.right + fraction * (static_cast<double>(b.right) - a.right));
        fraction += step;
        const auto advance = static_cast<unsigned>(fraction);
        fraction -= advance;
        cursor += std::min<std::uint64_t>(advance, end - cursor);
    }
    std::atomic_thread_fence(std::memory_order_acquire);
    if (header->reserved.load(std::memory_order_relaxed) - first > capacity ||
        header->resetFloor.load(std::memory_order_acquire) != floor) {
        // The entire block is invalid, not just the portion after the reset.
        i = 0;
    }
    if (i != frames) {
        silenceFrom(i);
        primed = false;
    }
}

namespace {
// The deck tempo tracker needs at least 16 supported beats *after* warmup.
// For a four-bar take the clock already supplies the period; only fit phase.
std::size_t firstLoopBeat(const float* samples, std::size_t frames, double period) {
    constexpr int divisions = 128, radius = 3;
    if (period < divisions || period >= frames) return 0;
    struct Phase {
        double sum = 0, strongest = 0;
        std::size_t first = 0, hits = 0;
    };
    std::array<Phase, divisions> phases{};
    const auto power = [&](std::size_t i) {
        const double left = samples[2 * i], right = samples[2 * i + 1];
        return left * left + right * right;
    };
    // About 4 ms per bin at 120 BPM. Use stereo power, not a mono sum:
    // out-of-phase microphones must not cancel an attack.
    std::array<double, 3> prior{};
    std::size_t begin = 0, nextAttack = 0;
    for (std::size_t bin = 0; begin < frames; ++bin) {
        const auto end = std::min<std::size_t>(frames, std::llround((bin + 1) * period / divisions));
        double energy = 0;
        for (auto i = begin; i < end; ++i) energy += power(i);
        energy /= end - begin;
        const double background = (prior[0] + prior[1] + prior[2]) / prior.size();
        prior[bin % prior.size()] = energy;
        if (bin >= nextAttack && energy > std::max(1e-8, 2 * background)) {
            // Locate the actual leading edge, not the quantized bin boundary.
            auto onset = begin;
            const double edge = background + 0.04 * (energy - background);
            while (onset < end && power(onset) <= edge) ++onset;
            const double strength = std::sqrt(energy - background);
            for (int delta = -radius; delta <= radius; ++delta) {
                auto& phase = phases[(bin + divisions + delta) % divisions];
                if (!phase.hits++) phase.first = onset;
                const double vote = strength * (radius + 1 - std::abs(delta));
                phase.sum += vote;
                phase.strongest = std::max(phase.strongest, vote);
            }
            // Adjacent rises in one attack cannot support one another.
            nextAttack = bin + 2 * radius + 1;
        }
        begin = end;
    }
    double best = 0, total = 0;
    std::size_t first = 0;
    for (const auto& phase : phases) {
        // A loud isolated pickup must never win over repeated quieter beats.
        const auto score = phase.sum - phase.strongest;
        total += score;
        if (phase.hits >= (frames >= 8 * period ? 3u : 2u) && score > best) {
            first = phase.first;
            best = score;
        }
    }
    return best > 2 * total / divisions ? first : 0;
}

void writeAudio(int fd, const void* data, std::size_t bytes) {
    auto* p = static_cast<const char*>(data);
    while (bytes) {
        const auto n = ::write(fd, p, bytes);
        if (n < 0 && errno == EINTR) continue;
        if (n < 0) throw fileError("Write loop WAV");
        if (!n) throw std::runtime_error("Short write to loop WAV");
        p += n;
        bytes -= n;
    }
}
} // namespace

std::size_t saveLoop(const std::string& path, const float* samples, std::size_t frames,
                     int sampleRate, double bpm) {
    validateAudio(sampleRate, 1);
    if (!std::isfinite(bpm) || bpm <= 0) throw std::invalid_argument("Invalid loop BPM");
    if (path.find('\0') != std::string::npos) throw std::invalid_argument("Invalid loop path");
    // Interleaved float32 is already WAV payload on our little-endian hosts.
    // Emit both spans directly, preserving every frame without a rotated copy.
    static_assert(JUCE_LITTLE_ENDIAN && std::numeric_limits<float>::is_iec559);
    constexpr int frameBytes = 2 * sizeof(float);
    char header[58]; // RIFF/WAVE, WAVEFORMATEX, fact, data
    if (!frames || frames > (std::numeric_limits<int>::max() - sizeof(header)) / frameBytes)
        throw std::invalid_argument("Invalid loop recording length");
    const auto first = firstLoopBeat(samples, frames, 60.0 * sampleRate / bpm);
    const auto bytes = static_cast<int>(frames * frameBytes);
    juce::MemoryOutputStream wav(header, sizeof(header));
    wav.write("RIFF", 4);
    wav.writeInt(bytes + sizeof(header) - 8);
    wav.write("WAVEfmt ", 8);
    wav.writeInt(18);
    wav.writeShort(3); // WAVE_FORMAT_IEEE_FLOAT
    wav.writeShort(2);
    wav.writeInt(sampleRate);
    wav.writeInt(sampleRate * frameBytes);
    wav.writeShort(frameBytes);
    wav.writeShort(32);
    wav.writeShort(0);
    wav.write("fact", 4);
    wav.writeInt(4);
    wav.writeInt(static_cast<int>(frames));
    wav.write("data", 4);
    wav.writeInt(bytes);

    const int fd = ::open(path.c_str(), O_WRONLY | O_CLOEXEC | O_CREAT | O_EXCL, 0600);
    if (fd < 0) throw fileError("Create loop WAV");
    try {
        writeAudio(fd, header, sizeof(header));
        writeAudio(fd, samples + first * 2, (frames - first) * frameBytes);
        writeAudio(fd, samples, first * frameBytes);
    } catch (...) {
        ::close(fd);
        ::unlink(path.c_str());
        throw;
    }
    if (::close(fd) != 0) {
        const auto error = fileError("Close loop WAV");
        ::unlink(path.c_str());
        throw error;
    }
    return first;
}

CaptureRouting::CaptureRouting(CaptureSources routes) : sources(std::move(routes)) {
    // Physical channels may fan out to any number of independent rings. Each
    // ring still has exactly one producer, including across playback buses.
    for (auto item = sources.begin(); item != sources.end(); ++item) {
        const auto& [buffer, pair] = *item;
        if (!buffer) throw std::invalid_argument("Capture requires a buffer");
        width = std::max(width, StereoChannels::from(pair).width());
        for (auto other = sources.begin(); other != item; ++other)
            if (other->first->filePath() == buffer->filePath())
                throw std::invalid_argument("Capture routes require distinct buffers");
    }
}
void CaptureRouting::requireSeparate(const std::string& path) const {
    for (const auto& source : sources)
        if (source.first->filePath() == path)
            throw std::invalid_argument("Capture and playback require distinct buffers");
}
void CaptureRouting::reset() const noexcept {
    for (const auto& source : sources) source.first->reset();
}
void CaptureRouting::write(const float* input, unsigned long frames, int channels) const noexcept {
    for (const auto& [buffer, pair] : sources)
        buffer->writeCapture(input, frames, channels, StereoChannels::offsets(pair));
}

MultiOutput::MultiOutput(Sources sources, double rate, int block, CaptureSources routes)
    : capture(std::move(routes)), masterRate(rate), frames(block) {
    validateAudio(rate, block);
    if (sources.empty() && !capture.minimumWidth()) throw std::invalid_argument("Output requires at least one buffer");
    inputs.reserve(sources.size());
    for (auto& [buffer, channels] : sources) {
        if (!buffer) throw std::invalid_argument("Output requires a buffer");
        capture.requireSeparate(buffer->filePath());
        const auto mapped = StereoChannels::from(channels);
        for (const auto& input : inputs) {
            mapped.requireSeparate(input.pair);
            if (buffer == input.buffer) throw std::invalid_argument("Output buffer used twice");
        }
        inputs.push_back({std::move(buffer), mapped});
        minimumWidth = std::max(minimumWidth, mapped.width());
    }
}
MultiOutput::~MultiOutput() {
    // Never release callback-visible storage after an unproven abort/close.
    try { stop(); } catch (...) { if (stream) std::terminate(); }
}
void MultiOutput::checkOwnership() const {
    if (ownershipLost) throw NativeOwnershipFailure("Callback ownership unproven; terminate the output process");
}
void MultiOutput::start(int, const std::string& expectedName, const std::string& backend) {
    startDevice(expectedName, backend, std::nullopt);
}
void MultiOutput::startDevice(const std::string& expectedName, const std::string& backend,
                              std::optional<ChannelPair> singlePair) {
    std::lock_guard<std::mutex> lock(controls);
    checkOwnership();
    if (stream) throw std::runtime_error("Output already started");
    if (expectedName.empty()) throw std::invalid_argument("Expected an exact device name");
    if (singlePair) {
        inputs.front().pair = StereoChannels::from(*singlePair);
        minimumWidth = inputs.front().pair.width();
    }
    // This process owns its PA lifetime; every start enumerates freshly, never
    // reinitializing or terminating PortAudio in the master audio process.
    outputSession.emplace();
    try {
        channels = {minimumWidth, capture.minimumWidth()};
        const auto index = namedDevice(expectedName, backend, channels);
        const auto format = openDevice(&stream, index, channels, masterRate, frames,
                                       OutputRole::cueReader, &MultiOutput::callback, this);
        sampleRate = format.rate;
        blockPeriodMs = format.period * 1000.0 / sampleRate;
        ratio = masterRate / sampleRate;
        capture.reset();
        callbacks.store(0, std::memory_order_relaxed);
        checkCuePa(Pa_StartStream(stream), "Start secondary output");
    } catch (...) {
        stopUnlocked();
        throw;
    }
}
void MultiOutput::stopUnlocked() {
    checkOwnership();
    if (stream) {
        const auto abort = Pa_AbortStream(stream); // Discard queued audio instead of draining it.
        if (abort != paNoError && abort != paStreamIsStopped) {
            ownershipLost = true;
            throw NativeOwnershipFailure(std::string("Abort secondary output: ") + Pa_GetErrorText(abort));
        }
        const auto closed = Pa_CloseStream(stream);
        if (closed != paNoError) {
            ownershipLost = true;
            throw NativeOwnershipFailure(std::string("Close secondary output: ") + Pa_GetErrorText(closed));
        }
        stream = nullptr;
    }
    capture.reset();
    channels = {};
    sampleRate = 0;
    blockPeriodMs = 0;
    if (outputSession) {
        const auto error = outputSession->close();
        outputSession.reset();
        checkCuePa(error, "Terminate secondary PortAudio");
    }
}
void MultiOutput::stop() { std::lock_guard<std::mutex> lock(controls); stopUnlocked(); }
CueOutputStats MultiOutput::stats() {
    std::lock_guard<std::mutex> lock(controls);
    checkOwnership();
    const auto active = stream ? Pa_IsStreamActive(stream) : 0;
    if (active < 0) checkCuePa(active, "Query secondary output");
    return {active == 1, callbacks.load(std::memory_order_relaxed), sampleRate,
            channels.playback, channels.capture, blockPeriodMs};
}
void MultiOutput::read(float* output, unsigned long count, int width, double step) noexcept {
    if (width > 2) std::fill_n(output, count * width, 0.0f);
    for (const auto& input : inputs) input.buffer->read(output, count, width, step, input.pair);
}
std::pair<std::vector<float>, int> MultiOutput::renderBlock() {
    std::lock_guard<std::mutex> lock(controls);
    checkOwnership();
    if (stream) throw std::runtime_error("Offline rendering requires stopped output");
    if (!minimumWidth) throw std::invalid_argument("No playback channels configured");
    std::vector<float> result(static_cast<std::size_t>(frames) * minimumWidth);
    read(result.data(), frames, minimumWidth, 1.0);
    return {std::move(result), minimumWidth};
}
void MultiOutput::captureBlock(const float* input, int count, int width) {
    std::lock_guard<std::mutex> lock(controls);
    checkOwnership();
    if (stream) throw std::runtime_error("Offline capture requires stopped stream");
    if (!capture.minimumWidth() || count != frames || width < capture.minimumWidth())
        throw std::invalid_argument("Invalid capture block format");
    capture.write(input, count, width);
}
int MultiOutput::callback(const void* input, void* output, unsigned long frames, const PaStreamCallbackTimeInfo*,
                          PaStreamCallbackFlags, void* context) noexcept {
    auto& self = *static_cast<MultiOutput*>(context);
    self.capture.write(static_cast<const float*>(input), frames, self.channels.capture);
    if (self.channels.playback)
        self.read(static_cast<float*>(output), frames, self.channels.playback, self.ratio);
    self.callbacks.fetch_add(1, std::memory_order_relaxed);
    return paContinue;
}
} // namespace vcpi
