#include "cue.hpp"
#include "transport.hpp"
#include <algorithm>
#include <array>
#include <cerrno>
#include <cmath>
#include <cstring>
#include <exception>
#include <fcntl.h>
#include <new>
#include <stdexcept>
#include <sys/mman.h>
#include <sys/stat.h>
#include <unistd.h>

namespace vcpi {
namespace {
constexpr std::uint64_t cueMagic = 0x5643504943554531ULL; // VCPI CUE1
static_assert(std::atomic<std::uint64_t>::is_always_lock_free, "Cue transport requires lock-free 64-bit atomics");
struct Stereo { float left, right; };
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
float safeSample(float value) noexcept {
    return std::isfinite(value) ? std::clamp(value, -1.0f, 1.0f) : 0.0f;
}
Stereo unpack(std::uint64_t bits) noexcept {
    Stereo sample;
    std::memcpy(&sample, &bits, sizeof(sample));
    return sample;
}
void checkCuePa(PaError error, const char* operation) {
    if (error != paNoError) throw std::runtime_error(std::string(operation) + ": " + Pa_GetErrorText(error));
}
int selectDevice(int requested, const std::string& name) {
    const int count = Pa_GetDeviceCount();
    if (count < 0) checkCuePa(count, "Enumerate cue outputs");
    const auto matches = [&](int index) {
        const auto* device = Pa_GetDeviceInfo(index);
        return device && device->maxOutputChannels >= 2 && device->name && name == device->name;
    };
    if (requested < count && matches(requested)) return requested;
    int match = paNoDevice;
    for (int i = 0; i < count; ++i) {
        if (!matches(i)) continue;
        if (match != paNoDevice) throw std::invalid_argument("Ambiguous cue output device: " + name);
        match = i;
    }
    if (match == paNoDevice) throw std::invalid_argument("Cue output device not found: " + name);
    return match;
}
}

// No pointers or consumer-owned fields in the mapping. Position counters are
// absolute master-frame numbers; individual frames are atomic stereo pairs so
// even a producer lapping a suspended reader never races a non-atomic access.
struct alignas(64) CueBuffer::Header {
    std::uint64_t magic = cueMagic, frames, bytes;
    std::atomic<std::uint64_t> reserved{0}, committed{0}, resetFloor{0};
};
CueBuffer::CueBuffer(const std::string& path, int frames, bool create)
    : blockSize(frames), capacity(ringCapacity(frames)) {
    static_assert(alignof(Header) >= alignof(Slot));
    mappedBytes = sizeof(Header) + capacity * sizeof(Slot);
    const int fd = ::open(path.c_str(), O_CLOEXEC | (create ? O_RDWR | O_CREAT | O_EXCL : O_RDWR), 0600);
    if (fd < 0) throw fileError("Open cue buffer");
    void* mapping = MAP_FAILED;
    try {
        if (create && ::ftruncate(fd, static_cast<off_t>(mappedBytes)) != 0) throw fileError("Size cue buffer");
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
}
void CueBuffer::write(int frames, const float* left, const float* right, float cueGain,
                      const float* master, float masterGain) noexcept {
    if (frames <= 0) return;
    const auto begin = header->committed.load(std::memory_order_relaxed);
    const auto end = begin + static_cast<unsigned>(frames);
    header->reserved.store(end, std::memory_order_relaxed);
    // If a reader sees *any* overwritten slot, its trailing acquire fence must
    // also see this reservation, even before the whole write is committed.
    std::atomic_thread_fence(std::memory_order_release);
    for (int i = std::max(0, frames - static_cast<int>(capacity)); i < frames; ++i) {
        const auto channel = [=](const float* cue, int side) noexcept {
            const auto focused = cue && std::isfinite(cue[i]) ? cue[i] * cueGain : 0.0f;
            const auto mixed = master ? master[static_cast<std::size_t>(i) * 2 + side] * masterGain : 0.0f;
            return safeSample(focused + mixed);
        };
        const Stereo sample{channel(left, 0), channel(right, 1)};
        std::uint64_t bits;
        std::memcpy(&bits, &sample, sizeof(bits));
        slots[(begin + i) & (capacity - 1)].store(bits, std::memory_order_relaxed);
    }
    header->committed.store(end, std::memory_order_release);
}
void CueBuffer::read(float* out, unsigned long frames, int channels, double ratio) noexcept {
    if (!out || !frames || channels < 1) return;
    auto* const limit = out + static_cast<std::size_t>(frames) * channels;
    if (channels < 2 || !std::isfinite(ratio) || ratio < 1.0 / 96.0 || ratio > 96.0) {
        std::fill(out, limit, 0.0f);
        return;
    }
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
            std::fill(out, limit, 0.0f);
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
    auto* dest = out;
    for (; dest != limit && end - cursor >= 2; dest += channels) {
        const auto a = unpack(slots[cursor & (capacity - 1)].load(std::memory_order_relaxed));
        const auto b = unpack(slots[(cursor + 1) & (capacity - 1)].load(std::memory_order_relaxed));
        dest[0] = static_cast<float>(a.left + fraction * (b.left - a.left));
        dest[1] = static_cast<float>(a.right + fraction * (b.right - a.right));
        std::fill(dest + 2, dest + channels, 0.0f);
        fraction += step;
        const auto advance = static_cast<unsigned>(fraction);
        fraction -= advance;
        cursor += std::min<std::uint64_t>(advance, end - cursor);
    }
    std::atomic_thread_fence(std::memory_order_acquire);
    if (header->reserved.load(std::memory_order_relaxed) - first > capacity ||
        header->resetFloor.load(std::memory_order_acquire) != floor) {
        // The entire block is invalid, not just the portion after the reset.
        dest = out;
        primed = false;
    }
    if (dest != limit) {
        std::fill(dest, limit, 0.0f);
        primed = false;
    }
}

CueOutput::CueOutput(std::shared_ptr<CueBuffer> source, double rate, int block)
    : buffer(std::move(source)), masterRate(rate), frames(block) {
    validateAudio(rate, block);
    if (!buffer) throw std::invalid_argument("Cue output requires a cue buffer");
}
CueOutput::~CueOutput() {
    // Never release callback-visible storage after an unproven abort/close.
    try { stop(); } catch (...) { if (stream) std::terminate(); }
}
void CueOutput::checkOwnership() const {
    if (ownershipLost) throw NativeOwnershipFailure("Cue callback ownership unproven; terminate the cue process");
}
void CueOutput::start(int deviceIndex, const std::string& expectedName) {
    std::lock_guard<std::mutex> lock(controls);
    checkOwnership();
    if (stream) throw std::runtime_error("Cue output already started");
    if (deviceIndex < 0 || expectedName.empty()) throw std::invalid_argument("Cue requires an explicit output index and name");
    // This process owns its PA lifetime; every start enumerates freshly, never
    // reinitializing or terminating PortAudio in the master audio process.
    checkCuePa(Pa_Initialize(), "Initialize cue PortAudio");
    initialized = true;
    try {
        PaStreamParameters output{};
        output.device = selectDevice(deviceIndex, expectedName);
        const auto* device = Pa_GetDeviceInfo(output.device);
        output.sampleFormat = paFloat32;
        output.suggestedLatency = device->defaultLowOutputLatency;
        PaError last = paInvalidSampleRate;
        const std::array<double, 3> rates{masterRate, 48000.0, 44100.0};
        for (auto rate = rates.begin(); rate != rates.end(); ++rate) {
            if (std::find(rates.begin(), rate, *rate) != rate) continue;
            const auto period = static_cast<unsigned long>(std::max(1L, std::lround(frames * *rate / masterRate)));
            for (int count : {2, 4}) {
                if (count > device->maxOutputChannels) continue;
                output.channelCount = count;
                last = Pa_IsFormatSupported(nullptr, &output, *rate);
                if (last != paNoError) continue;
                PaStream* opened = nullptr;
                last = Pa_OpenStream(&opened, nullptr, &output, *rate, period, paDitherOff | paClipOff, &CueOutput::callback, this);
                if (last != paNoError) continue;
                stream = opened;
                const auto* info = Pa_GetStreamInfo(stream);
                if (!info || !std::isfinite(info->sampleRate) || info->sampleRate <= 0)
                    throw std::runtime_error("Cue stream has no valid sample rate");
                sampleRate = info->sampleRate;
                ratio = masterRate / sampleRate;
                channels = count;
                callbacks.store(0, std::memory_order_relaxed);
                checkCuePa(Pa_StartStream(stream), "Start cue output");
                return;
            }
        }
        checkCuePa(last, "No compatible cue output format");
    } catch (...) {
        stopUnlocked();
        throw;
    }
}
void CueOutput::stopUnlocked() {
    checkOwnership();
    if (stream) {
        const auto abort = Pa_AbortStream(stream); // Discard queued phones audio instead of draining it.
        if (abort != paNoError && abort != paStreamIsStopped) {
            ownershipLost = true;
            throw NativeOwnershipFailure(std::string("Abort cue output: ") + Pa_GetErrorText(abort));
        }
        const auto closed = Pa_CloseStream(stream);
        if (closed != paNoError) {
            ownershipLost = true;
            throw NativeOwnershipFailure(std::string("Close cue output: ") + Pa_GetErrorText(closed));
        }
        stream = nullptr;
    }
    channels = 0;
    sampleRate = 0;
    if (initialized) {
        initialized = false;
        checkCuePa(Pa_Terminate(), "Terminate cue PortAudio");
    }
}
void CueOutput::stop() { std::lock_guard<std::mutex> lock(controls); stopUnlocked(); }
CueOutputStats CueOutput::stats() {
    std::lock_guard<std::mutex> lock(controls);
    checkOwnership();
    const auto active = stream ? Pa_IsStreamActive(stream) : 0;
    if (active < 0) checkCuePa(active, "Query cue output");
    return {active == 1, callbacks.load(std::memory_order_relaxed), sampleRate, channels};
}
int CueOutput::callback(const void*, void* output, unsigned long frames, const PaStreamCallbackTimeInfo*,
                        PaStreamCallbackFlags, void* context) noexcept {
    auto& self = *static_cast<CueOutput*>(context);
    self.buffer->read(static_cast<float*>(output), frames, self.channels, self.ratio);
    self.callbacks.fetch_add(1, std::memory_order_relaxed);
    return paContinue;
}
} // namespace vcpi
