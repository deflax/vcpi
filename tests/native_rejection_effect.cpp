// Stereo VST3 with a reproducible rejection point selected by block size.
// This goes through discovery, bus negotiation and the real JUCE processor.
#define INIT_CLASS_IID
#include <pluginterfaces/base/funknownimpl.h>
#include <pluginterfaces/vst/ivstaudioprocessor.h>
#include <pluginterfaces/vst/ivsteditcontroller.h>
#include <algorithm>
#include <cstring>

using namespace Steinberg;
using namespace Steinberg::Vst;
namespace {
constexpr TUID cid = INLINE_UID(0x5C23C6B1, 0x7EF848BA, 0x81DF4EA4, 0xAC10E40D);
constexpr TUID instrumentId = INLINE_UID(0x5C23C6B1, 0x7EF848BA, 0x81DF4EA4, 0xAC10E40E);
int active = 0;
void (*editHook)() = nullptr;

struct RejectionEffect final : U::Implements<U::Directly<IComponent, IAudioProcessor, IEditController>> {
    explicit RejectionEffect(bool source) : instrument(source) {}
    const bool instrument;
    int frames = 0, calls = 0;
    ParamValue boost = 0;
    tresult initialize(FUnknown*) override { return kResultOk; }
    tresult terminate() override { return kResultOk; }
    tresult getControllerClassId(TUID) override { return kResultFalse; }
    tresult setIoMode(IoMode) override { return kNotImplemented; }
    int32 getBusCount(MediaType type, BusDirection dir) override {
        return type == kAudio || (type == kEvent && dir == kInput) ? 1 : 0;
    }
    tresult getBusInfo(MediaType type, BusDirection dir, int32 index, BusInfo& bus) override {
        if (index != 0 || !getBusCount(type, dir)) return kInvalidArgument;
        bus = {};
        bus.mediaType = type;
        bus.direction = dir;
        bus.channelCount = type == kAudio ? 2 : 16;
        bus.name[0] = dir == kInput ? 'I' : 'O';
        bus.busType = kMain;
        // The instrument's audio input must be explicitly activated by the host.
        bus.flags = instrument && type == kAudio && dir == kInput ? 0 : BusInfo::kDefaultActive;
        return kResultOk;
    }
    tresult getRoutingInfo(RoutingInfo&, RoutingInfo&) override { return kNotImplemented; }
    tresult activateBus(MediaType type, BusDirection, int32, TBool enable) override {
        if (enable && frames == (type == kAudio ? 67 : 69)) return kResultFalse;
        return kResultOk;
    }
    tresult setActive(TBool enable) override {
        if (enable && frames == 62) return kResultFalse;
        active += enable ? 1 : -1;
        return kResultOk;
    }
    tresult setBusArrangements(SpeakerArrangement* in, int32 ins, SpeakerArrangement* out, int32 outs) override {
        return frames != 68 && ins == 1 && outs == 1 && *in == SpeakerArr::kStereo && *out == SpeakerArr::kStereo
            ? kResultOk : kResultFalse;
    }
    tresult getBusArrangement(BusDirection, int32, SpeakerArrangement& value) override {
        value = SpeakerArr::kStereo;
        return kResultOk;
    }
    tresult canProcessSampleSize(int32 size) override { return size == kSample32 ? kResultOk : kResultFalse; }
    uint32 getLatencySamples() override { return 0; }
    uint32 getTailSamples() override { return 0; }
    tresult setupProcessing(ProcessSetup& setup) override {
        frames = setup.maxSamplesPerBlock;
        // Reject JUCE's provisional rate too. Our actual session uses 48 kHz.
        return frames == 61 || setup.sampleRate != 48000 ? kResultFalse : kResultOk;
    }
    tresult setProcessing(TBool enable) override {
        if (frames == 66) return kNotImplemented;
        return enable && frames == 63 ? kResultFalse : kResultOk;
    }
    tresult process(ProcessData& data) override {
        if (instrument) {
            // With Boost off, succeed without writing any output. With it on,
            // deliberately wire the input through, like an adc~ -> dac~ patch.
            if (boost && data.inputs[0].channelBuffers32[0]
                && data.inputs[0].channelBuffers32[0] != data.outputs[0].channelBuffers32[0])
                for (int channel = 0; channel < 2; ++channel)
                    std::copy_n(data.inputs[0].channelBuffers32[channel], data.numSamples,
                                data.outputs[0].channelBuffers32[channel]);
            return kResultOk;
        }
        for (int channel = 0; channel < data.outputs[0].numChannels; ++channel) {
            auto* output = data.outputs[0].channelBuffers32[channel];
            if (frames == 70) {
                // Every available insert contributes to the final sample.
                const auto* input = data.inputs[0].channelBuffers32[channel];
                for (int i = 0; i < data.numSamples; ++i)
                    output[i] = input[i] + (boost ? 0.5f : 0.25f);
            } else {
                std::fill_n(output, data.numSamples, 0.25f);
            }
        }
        ++calls;
        return (frames == 64 && calls == 2) || (frames == 65 && calls == 3) ? kInternalError : kResultOk;
    }
    tresult setState(IBStream*) override { return kNotImplemented; }
    tresult getState(IBStream*) override { return kNotImplemented; }
    tresult setComponentState(IBStream*) override { return kNotImplemented; }
    int32 getParameterCount() override { return 1; }
    tresult getParameterInfo(int32 index, ParameterInfo& info) override {
        if (index != 0) return kInvalidArgument;
        info = {};
        std::copy_n(u"Boost", 6, info.title);
        info.stepCount = 1;
        info.flags = ParameterInfo::kCanAutomate;
        return kResultOk;
    }
    tresult getParamStringByValue(ParamID, ParamValue value, String128 text) override {
        if (value >= 0.5) std::copy_n(u"On", 3, text);
        else std::copy_n(u"Off", 4, text);
        return kResultOk;
    }
    tresult getParamValueByString(ParamID, TChar*, ParamValue&) override { return kInvalidArgument; }
    ParamValue normalizedParamToPlain(ParamID, ParamValue v) override { return v; }
    ParamValue plainParamToNormalized(ParamID, ParamValue v) override { return v; }
    ParamValue getParamNormalized(ParamID) override { return boost; }
    tresult setParamNormalized(ParamID, ParamValue value) override {
        if (editHook) editHook();
        boost = value;
        return kResultOk;
    }
    tresult setComponentHandler(IComponentHandler*) override { return kResultOk; }
    IPlugView* createView(FIDString) override { return nullptr; }
};

struct Factory final : U::Implements<U::Directly<IPluginFactory2>, U::Indirectly<IPluginFactory>> {
    tresult getFactoryInfo(PFactoryInfo* info) override {
        *info = PFactoryInfo("vcpi", "", "", 0);
        return kResultOk;
    }
    int32 countClasses() override { return 2; }
    tresult getClassInfo(int32 index, PClassInfo* info) override {
        if (index < 0 || index >= countClasses()) return kInvalidArgument;
        *info = PClassInfo(index ? instrumentId : cid, PClassInfo::kManyInstances, kVstAudioEffectClass,
                           index ? "CaptureInstrument" : "RejectionEffect");
        return kResultOk;
    }
    tresult getClassInfo2(int32 index, PClassInfo2* info) override {
        PClassInfo basic;
        if (getClassInfo(index, &basic) != kResultOk) return kInvalidArgument;
        *info = PClassInfo2(basic.cid, basic.cardinality, basic.category, basic.name, 0,
                            index ? "Instrument" : "Fx", "vcpi", "1", "");
        return kResultOk;
    }
    tresult createInstance(FIDString id, FIDString interfaceId, void** result) override {
        const bool instrument = std::memcmp(id, instrumentId, sizeof(instrumentId)) == 0;
        if (!instrument && std::memcmp(id, cid, sizeof(cid))) return kInvalidArgument;
        auto* effect = new RejectionEffect(instrument);
        const auto status = effect->queryInterface(interfaceId, result);
        effect->release();
        return status;
    }
};
} // namespace

extern "C" SMTG_EXPORT_SYMBOL IPluginFactory* GetPluginFactory() { return new Factory; }
extern "C" SMTG_EXPORT_SYMBOL int activeComponents() { return active; }
extern "C" SMTG_EXPORT_SYMBOL void setEditHook(void (*hook)()) { editHook = hook; }
#if defined(__APPLE__)
extern "C" SMTG_EXPORT_SYMBOL bool bundleEntry(void*) { return true; }
extern "C" SMTG_EXPORT_SYMBOL bool bundleExit() { return true; }
#endif
