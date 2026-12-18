#include "plugin.hpp"
#include "pd_state.hpp"
#include <algorithm>
#include <cctype>
#include <charconv>
#include <chrono>
#include <cmath>
#include <limits>
#include <set>
#include <stdexcept>
#include <string_view>
#include <thread>

namespace juce {
// Provided by the build-local VST3 host adaptation, for VST3 instances only.
bool hasMainVST3Input(AudioPluginInstance&);
const char* processVST3Block(AudioPluginInstance&, AudioBuffer<float>&, MidiBuffer&, AudioBuffer<float>* = nullptr);
}

namespace vcpi {
static_assert(std::atomic<std::uint32_t>::is_always_lock_free, "Native ownership requires lock-free atomics");
void Ownership::acquire() {
    while (!tryAcquire()) std::this_thread::sleep_for(std::chrono::microseconds(100));
}
void validateAudio(double rate, int frames) {
    if (!std::isfinite(rate) || rate < 8000.0 || rate > 768000.0 || frames < 1 || frames > 65536)
        throw std::invalid_argument("Invalid audio sample rate or block size");
}
void validateEffects(const std::vector<std::shared_ptr<Plugin>>& effects, double rate, int frames, const Plugin* instrument) {
    if (effects.size() > maxEffects) throw std::invalid_argument("Too many insert effects (maximum 64)");
    std::set<const Plugin*> unique;
    if (instrument) unique.insert(instrument);
    for (const auto& item : effects) {
        if (!item || !item->isEffect() || !item->compatible(rate, frames))
            throw std::invalid_argument("Insert must be an effect prepared at the same sample rate and block size");
        if (!unique.insert(item.get()).second) throw std::invalid_argument("A plugin instance cannot occur twice in a chain");
    }
}
namespace {
std::string parameterKey(const std::string& label) {
    std::string result;
    const auto compatible = juce::String::fromUTF8(label.c_str())
        .replace("#", "_sharp").replace(juce::String::fromUTF8("\xe2\x99\xaf"), "_sharp")
        .replace(juce::String::fromUTF8("\xe2\x99\xad"), "_flat").toStdString();
    for (const auto character : compatible) {
        const auto c = static_cast<unsigned char>(character);
        if (std::isalnum(c) && c < 128) result.push_back(static_cast<char>(std::tolower(c)));
        else if (!result.empty() && result.back() != '_') result.push_back('_');
    }
    while (!result.empty() && result.back() == '_') result.pop_back();
    return result.empty() ? "parameter" : result;
}
// Preserve the former control API's display units and typed choices, even
// when a controller (such as Surge XT) does not advertise VST3 stepCount.
bool numericText(const std::string& text, const std::string&, double& result) {
    try {
        std::size_t count = 0;
        result = std::stod(text, &count);
        if (std::isnan(result)) return false;
        const auto suffix = juce::String(text.substr(count)).trim().toLowerCase();
        if (suffix == "khz") { result *= 1000.0; return true; }
        return suffix.isEmpty() || suffix == "hz" || suffix == "ms" || suffix == "db"
            || suffix == "%" || suffix == "sec" || suffix == "seconds" || suffix == "dbtp"
            || suffix == "x" || suffix == "*" || suffix == "," || suffix == ".";
    } catch (...) { return false; }
}
bool trueText(const std::string& text) {
    const auto value = juce::String(text).trim().toLowerCase();
    return value == "on" || value == "yes" || value == "true" || value == "enabled";
}
constexpr std::size_t nativeStateLimit = 128 * 1024 * 1024; // vcpi.state_transport.NATIVE_STATE_LIMIT
enum class StateKind { raw, saved };

// MemoryBlock::fromBase64Encoding allocates the declared size before reading
// any payload, and accepts missing data. Check JUCE's own (not RFC 4648)
// representation without allocating a second copy of the decoded state.
bool validStateRecord(const juce::XmlElement& record, bool allowEmpty) {
    const auto* text = record.getFirstChildElement();
    if (!text || !text->isTextElement() || text->getNextElement()
        || record.getNextElementWithTagName(record.getTagName()))
        return false;
    std::string_view encoded(text->getText().toRawUTF8());
    if (encoded.empty() || encoded.front() == '0') return allowEmpty && encoded == "0.";
    std::size_t bytes = 0;
    const auto end = encoded.data() + encoded.size();
    const auto length = std::from_chars(encoded.data(), end, bytes);
    if (length.ec != std::errc() || length.ptr == end || *length.ptr != '.' || bytes > nativeStateLimit)
        return false;
    encoded.remove_prefix(static_cast<std::size_t>(length.ptr - encoded.data()) + 1);
    if (encoded.size() != (bytes * 8 + 5) / 6) return false;
    if (!std::all_of(encoded.begin(), encoded.end(), [](char c) {
        return (c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z')
            || (c >= '0' && c <= '9') || c == '.' || c == '+';
    })) return false;
    // JUCE encodes low bits first. Unused high bits of the last sextet are zero.
    const auto tailBits = bytes * 8 % 6;
    return tailBits == 0 || std::string_view(".ABCDEFGHIJKLMNO").find(encoded.back()) < (1u << tailBits);
}
void validateState(const void* data, std::size_t size, StateKind kind) {
    if (size == 0 || size > nativeStateLimit)
        throw std::invalid_argument("Invalid VST3 saved state size");
    const auto xml = juce::AudioProcessor::getXmlFromBinary(data, static_cast<int>(size));
    if (!xml || !xml->hasTagName("VST3PluginState"))
        throw std::invalid_argument("Invalid JUCE VST3 saved state");
    const auto* component = xml->getChildByName("IComponent");
    if (!component || !validStateRecord(*component, kind == StateKind::raw))
        throw std::invalid_argument("VST3 saved state has no valid component state");
    if (const auto* controller = xml->getChildByName("IEditController")) {
        if (!validStateRecord(*controller, true))
            throw std::invalid_argument("VST3 saved state has invalid controller state");
    }
}
}
Plugin::Plugin(const std::string& path, double rate, int size, const std::string& kind)
    : sampleRate(rate), frames(size) {
   #if JUCE_MAC
    // Keep Cocoa/message handling available without making this audio owner a Dock app.
    juce::Process::setDockIconVisible(false);
   #endif
    validateAudio(rate, size);
    if (kind != "instrument" && kind != "effect" && kind != "deck")
        throw std::invalid_argument("Plugin kind must be instrument, effect or deck");
    if (kind == "deck") {
        deck = std::make_unique<Deck>(path, rate, size);
        description.path = deck->bankPath();
        description.name = deck->bankId();
        description.descriptiveName = description.name;
        description.manufacturer = "vcpi";
        description.category = "Deck";
        description.version = "1";
        description.identifier = "deck:" + deck->bankId();
        description.infoType = "Deck";
        return;
    }
    const juce::File file(juce::String::fromUTF8(path.c_str()));
    if (!file.exists()) throw std::runtime_error("Plugin file not found: " + path);
    description.path = file.getFullPathName().toStdString();
    effect = kind == "effect";
    juce::VST3PluginFormatHeadless format;
    juce::OwnedArray<juce::PluginDescription> types;
    format.findAllTypesForFile(types, file.getFullPathName());
    const juce::PluginDescription* selected = nullptr;
    for (const auto* type : types)
        if (type->isInstrument != effect) { selected = type; break; }
    if (!selected) throw std::invalid_argument("VST3 contains no compatible " + kind + ": " + path);
    juce::String error;
    instance = format.createInstanceFromDescription(*selected, rate, size, error);
    if (!instance) throw std::runtime_error("VST3 loading failed: " + error.toStdString());
    // Never use a sidechain for capture. Some instruments expose a main
    // input but leave it inactive until the host requests a layout.
    using Channels = juce::AudioChannelSet;
    auto layout = instance->getBusesLayout();
    if (layout.outputBuses.isEmpty()) throw std::invalid_argument("VST3 has no audio output bus");
    const bool mainInput = !layout.inputBuses.isEmpty() && (effect || juce::hasMainVST3Input(*instance));
    const auto stereo = Channels::stereo();
    const auto defaultInput = layout.inputBuses.isEmpty() ? Channels::disabled() : layout.inputBuses[0];
    const auto defaultOutput = layout.outputBuses[0];
    for (int i = 1; i < layout.inputBuses.size(); ++i) layout.inputBuses.set(i, Channels::disabled());
    for (int i = 1; i < layout.outputBuses.size(); ++i) layout.outputBuses.set(i, Channels::disabled());
    const auto applyLayout = [&](const Channels& input, const Channels& output) {
        if (!layout.inputBuses.isEmpty()) layout.inputBuses.set(0, input);
        layout.outputBuses.set(0, output);
        return instance->checkBusesLayoutSupported(layout) && instance->setBusesLayout(layout);
    };
    if (effect) {
        if (!applyLayout(stereo, stereo)) applyLayout(defaultInput, defaultOutput);
    } else {
        const auto tryInput = [&](const Channels& input) {
            return applyLayout(input, stereo)
                || (defaultOutput != stereo && !defaultOutput.isDisabled() && applyLayout(input, defaultOutput));
        };
        bool configured = false;
        if (mainInput) {
            const auto nativeInput = instance->getBus(true, 0)->getLastEnabledLayout();
            configured = tryInput(stereo);
            if (!configured && !nativeInput.isDisabled() && nativeInput != stereo)
                configured = tryInput(nativeInput);
            if (!configured && nativeInput != Channels::mono())
                configured = tryInput(Channels::mono());
        }
        if (!configured) tryInput(Channels::disabled());
    }
    if (instance->getMainBusNumOutputChannels() < 1)
        throw std::invalid_argument("VST3 has no audio output bus");
    const auto channels = std::max({2, instance->getTotalNumInputChannels(), instance->getTotalNumOutputChannels()});
    if (channels > 64) throw std::invalid_argument("VST3 exceeds 64 audio channels");
    instance->setProcessingPrecision(juce::AudioProcessor::singlePrecision);
    instance->setPlayConfigDetails(instance->getTotalNumInputChannels(), instance->getTotalNumOutputChannels(), rate, size);
    instance->setNonRealtime(false);
    instance->prepareToPlay(rate, size);
    if (mainInput && instance->getTotalNumInputChannels() == instance->getMainBusNumInputChannels())
        description.inputChannels = instance->getMainBusNumInputChannels();
    audio.setSize(channels, size, false, true, false);
    juce::MidiBuffer midi;
    midi.ensureSize(midiStorageBytes);
    for (int block = 0; block < 2; ++block) {
        midi.clear();
        processControlBlock(midi);
    }
    description.name = selected->name.toStdString();
    description.descriptiveName = selected->descriptiveName.toStdString();
    description.manufacturer = selected->manufacturerName.toStdString();
    description.category = selected->category.toStdString();
    description.version = selected->version.toStdString();
    description.identifier = selected->createIdentifierString().toStdString();
    description.infoType = effect ? "Effect" : "Instrument";
    discoverParameters();
}
Plugin::~Plugin() = default;
void Plugin::processControlBlock(juce::MidiBuffer& midi) {
    audio.clear();
    if (const auto* error = juce::processVST3Block(*instance, audio, midi))
        throw std::runtime_error(error);
    parametersPending = false;
}
void Plugin::discoverParameters() {
    parameterInfos.clear();
    parameterIndex.clear();
    for (auto* item : instance->getParameters()) {
        ParameterInfo info;
        info.parameter = item;
        auto& descriptor = info.descriptor;
        descriptor.label = item->getName(256).toStdString();
        descriptor.units = item->getLabel().trim().toStdString();
        const auto base = parameterKey(descriptor.label +
            (descriptor.units.empty() || descriptor.units.front() == ':' ? "" : " " + descriptor.units));
        descriptor.key = base;
        for (int suffix = 2; parameterIndex.count(descriptor.key); ++suffix) descriptor.key = base + "_" + std::to_string(suffix);
        descriptor.discrete = item->isDiscrete();
        descriptor.automatable = item->isAutomatable();
        descriptor.low = std::numeric_limits<double>::infinity();
        descriptor.high = -std::numeric_limits<double>::infinity();
        bool allNumeric = true;
        // Numeric display curves use endpoint/midpoint probes. Exhaustively
        // querying thousands of parameters stalls real controllers at startup.
        for (int step = 0; step <= 2; ++step) {
            double value = 0.0;
            if (numericText(item->getText(static_cast<float>(step) / 2.0f, 256).toStdString(), descriptor.units, value)) {
                descriptor.low = std::min(descriptor.low, value);
                descriptor.high = std::max(descriptor.high, value);
            } else {
                allNumeric = false;
                break;
            }
        }
        if (allNumeric) {
            descriptor.kind = "float";
            info.physical = true;
        } else {
            std::map<std::string, std::size_t> choices;
            std::string previous;
            float rangeStart = 0.0f;
            auto finishRange = [&](const std::string& text) {
                // Use an actually observed point, not the midpoint between
                // probes: continuous text controls can change inside that gap.
                const float raw = rangeStart;
                const auto inserted = choices.emplace(text, descriptor.validValues.size());
                if (inserted.second) {
                    descriptor.validValues.push_back(text);
                    info.enumRawValues.push_back(raw);
                } else info.enumRawValues[inserted.first->second] = raw;
            };
            for (int step = 0; step <= 1000; ++step) {
                const float raw = static_cast<float>(step) / 1000.0f;
                const auto text = item->getText(raw, 256).toStdString();
                if (step == 0) previous = text;
                else if (text != previous) {
                    finishRange(previous);
                    previous = text;
                    rangeStart = raw;
                }
            }
            finishRange(previous);
            descriptor.low = 0.0;
            descriptor.high = 1.0;
            descriptor.discrete = true;
            if (descriptor.validValues.size() == 2 &&
                (trueText(descriptor.validValues[0]) || trueText(descriptor.validValues[1]))) {
                descriptor.kind = "bool";
                descriptor.boolean = true;
                const std::size_t truth = trueText(descriptor.validValues[0]) ? 0 : 1;
                info.trueRaw = info.enumRawValues[truth];
                info.falseRaw = info.enumRawValues[1 - truth];
            } else descriptor.kind = "enum";
        }
        parameterIndex.emplace(descriptor.key, parameterInfos.size());
        parameterInfos.push_back(std::move(info));
    }
}
ParameterSnapshot Plugin::snapshot(const ParameterInfo& info) const {
    auto result = info.descriptor;
    result.rawValue = info.parameter->getValue();
    result.stringValue = info.parameter->getText(static_cast<float>(result.rawValue), 256).toStdString();
    if (result.boolean) result.value = trueText(result.stringValue);
    else if (result.kind == "enum") result.value = result.stringValue;
    else {
        double physical = 0.0;
        result.value = info.physical && numericText(result.stringValue, result.units, physical) ? physical : result.rawValue;
    }
    return result;
}
Plugin::ParameterInfo& Plugin::parameter(const std::string& key) {
    const auto found = parameterIndex.find(key);
    if (found == parameterIndex.end()) throw std::invalid_argument("Unknown parameter: " + key);
    return parameterInfos[found->second];
}
PluginMetadata Plugin::metadata() {
    std::lock_guard<std::mutex> deckLock(deckMutex);
    ControlOwnership lock(ownership);
    auto result = description;
    if (instance) result.latency = instance->getLatencySamples();
    return result;
}
std::vector<ParameterSnapshot> Plugin::parameters() {
    if (deck) {
        std::lock_guard<std::mutex> lock(deckMutex);
        return {deckParameter("index"), deckParameter("seek"), deckParameter("nudge"),
                deckParameter("play"), deckParameter("pitch"), deckParameter("sync"),
                deckParameter("phase_offset"), deckParameter("loop"), deckParameter("loop_bars")};
    }
    ControlOwnership lock(ownership);
    std::vector<ParameterSnapshot> result;
    result.reserve(parameterInfos.size());
    for (const auto& info : parameterInfos) result.push_back(snapshot(info));
    return result;
}
ParameterSnapshot Plugin::parameterSnapshot(const std::string& key) {
    if (deck) {
        std::lock_guard<std::mutex> lock(deckMutex);
        return deckParameter(key);
    }
    ControlOwnership lock(ownership);
    return snapshot(parameter(key));
}
Scalar Plugin::parameterValue(const ParameterInfo& info) const {
    const double raw = info.parameter->getValue();
    if (info.descriptor.boolean) return trueText(info.parameter->getText(static_cast<float>(raw), 256).toStdString());
    if (info.descriptor.kind != "enum" && !info.physical) return raw;
    const auto text = info.parameter->getText(static_cast<float>(raw), 256).toStdString();
    if (info.descriptor.kind == "enum") return text;
    double physical = 0.0;
    return numericText(text, info.descriptor.units, physical) ? physical : raw;
}
Scalar Plugin::getParameter(const std::string& key) {
    if (deck) {
        std::lock_guard<std::mutex> lock(deckMutex);
        const auto value = deck->parameter(key);
        return key == "play" || key == "sync" || key == "loop" ? Scalar(value != 0) : Scalar(value);
    }
    ControlOwnership lock(ownership);
    return parameterValue(parameter(key));
}
Scalar Plugin::setParameter(const std::string& key, const Scalar& value) {
    if (deck) {
        std::lock_guard<std::mutex> deckLock(deckMutex);
        ControlOwnership lock(ownership);
        const auto* number = std::get_if<double>(&value);
        const auto* boolean = std::get_if<bool>(&value);
        if (!number && !boolean) throw std::invalid_argument("Deck parameters require numeric or boolean values");
        const auto result = deck->setParameter(key, number ? *number : (*boolean ? 1.0 : 0.0));
        return key == "play" || key == "sync" || key == "loop" ? Scalar(result != 0) : Scalar(result);
    }
    ControlOwnership lock(ownership);
    auto& info = parameter(key);
    float normalized = 0.0f;
    if (info.descriptor.boolean) {
        if (const auto* boolean = std::get_if<bool>(&value)) normalized = *boolean ? info.trueRaw : info.falseRaw;
        else if (const auto* number = std::get_if<double>(&value)) normalized = *number != 0.0 ? info.trueRaw : info.falseRaw;
        else throw std::invalid_argument("Boolean parameter requires bool or numeric value");
    } else if (info.descriptor.kind == "enum") {
        const auto* text = std::get_if<std::string>(&value);
        if (!text) throw std::invalid_argument("Enum parameter requires a string");
        normalized = info.parameter->getValueForText(juce::String(*text));
        if (!std::isfinite(normalized) ||
            info.parameter->getText(normalized, 256).toStdString() != *text) {
            // Display sampling cannot enumerate every continuously formatted
            // string. The live value is also an exact, controller-owned mapping.
            const float current = info.parameter->getValue();
            if (info.parameter->getText(current, 256).toStdString() == *text)
                normalized = current;
            else {
                const auto found = std::find(info.descriptor.validValues.begin(), info.descriptor.validValues.end(), *text);
                if (found == info.descriptor.validValues.end())
                    throw std::invalid_argument("Invalid enum value for " + key);
                normalized = info.enumRawValues[static_cast<std::size_t>(found - info.descriptor.validValues.begin())];
            }
        }
    } else {
        const auto* number = std::get_if<double>(&value);
        if (!number || std::isnan(*number)) throw std::invalid_argument("Numeric parameter requires a number");
        if (info.physical) {
            const auto requested = std::clamp(*number, info.descriptor.low, info.descriptor.high);
            normalized = info.parameter->getValueForText(juce::String(requested, 12));
            auto displayed = [&](float raw) {
                double actual = 0.0;
                numericText(info.parameter->getText(raw, 256).toStdString(), info.descriptor.units, actual);
                return actual;
            };
            const double actual = std::isfinite(normalized) ? displayed(normalized) : std::numeric_limits<double>::quiet_NaN();
            const bool converted = actual == requested ||
                (std::isfinite(actual) && std::isfinite(requested) &&
                 std::abs(actual - requested) <= std::max(1e-6, std::abs(requested) * 1e-6));
            if (!converted) {
                float low = 0.0f, high = 1.0f;
                const double first = displayed(low), last = displayed(high);
                const bool ascending = first <= last;
                normalized = requested == last ? 1.0f : 0.0f;
                if (requested != first && requested != last) {
                    double bestError = std::numeric_limits<double>::infinity();
                    for (int iteration = 0; iteration < 24; ++iteration) {
                        const float raw = (low + high) * 0.5f;
                        const double current = displayed(raw);
                        if (current == requested) { normalized = raw; break; }
                        const double error = std::abs(current - requested);
                        if (error < bestError) { bestError = error; normalized = raw; }
                        if ((current < requested) == ascending) low = raw;
                        else high = raw;
                    }
                }
            }
        } else normalized = static_cast<float>(*number);
    }
    if (!std::isfinite(normalized)) throw std::invalid_argument("Plugin could not parse parameter value");
    info.parameter->setValueNotifyingHost(std::clamp(normalized, 0.0f, 1.0f));
    parametersPending = true;
    return parameterValue(info);
}
void Plugin::loadPreset(const std::string& path) {
    if (deck) throw std::invalid_argument("Deck sources do not support plugin presets");
    ControlOwnership lock(ownership);
    const juce::File file{juce::String(path)};
    if (file.hasFileExtension("pd") && file.getSize() > static_cast<juce::int64>(pd_state::maxPdPatchBytes))
        throw std::invalid_argument("Pure Data patch exceeds the 16 MiB import limit");
    juce::MemoryBlock data;
    if (!file.loadFileAsData(data)) throw std::runtime_error("Cannot read preset: " + path);
    if (data.getSize() == 0) throw std::invalid_argument("Empty preset file");
    if (file.hasFileExtension("vstpreset")) {
        auto* client = instance->getVST3Client();
        if (!client || !client->setPreset(data))
            throw std::runtime_error("VST3 rejected preset: " + path);
    } else if (file.hasFileExtension("vcv")) {
        // Cardinal stores standard-base64 project data in DPF's "patch"
        // field. Raw .vcv bytes are not a JUCE VST3 state envelope.
        juce::MemoryBlock current;
        instance->getStateInformation(current);
        auto xml = juce::AudioProcessor::getXmlFromBinary(
            current.getData(), static_cast<int>(current.getSize()));
        auto* component = xml ? xml->getChildByName("IComponent") : nullptr;
        juce::MemoryBlock componentData;
        if (!component || !componentData.fromBase64Encoding(component->getAllSubText()))
            throw std::runtime_error("Cardinal has no readable VST3 component state");
        std::string state(static_cast<const char*>(componentData.getData()), componentData.getSize());
        std::size_t patchStart = std::string::npos, patchEnd = std::string::npos;
        bool inStates = false;
        // Preserve the other fields, including host parameter values.
        for (std::size_t pos = 0; pos < state.size();) {
            const auto keyEnd = state.find('\0', pos);
            if (keyEnd == std::string::npos) break;
            const auto key = state.substr(pos, keyEnd - pos);
            pos = keyEnd + 1;
            if (key == "__dpf_state_begin__") { inStates = true; continue; }
            if (key == "__dpf_state_end__") break;
            const auto valueEnd = state.find('\0', pos);
            if (valueEnd == std::string::npos) break;
            if (inStates && key == "patch") {
                patchStart = pos;
                patchEnd = valueEnd;
                break;
            }
            pos = valueEnd + 1;
        }
        if (patchStart == std::string::npos)
            throw std::runtime_error("Plugin does not expose Cardinal's DPF patch state");
        const auto encoded = juce::Base64::toBase64(data.getData(), data.getSize()).toStdString();
        state.replace(patchStart, patchEnd - patchStart, encoded);
        component->deleteAllTextElements();
        component->addTextElement(juce::MemoryBlock(state.data(), state.size()).toBase64Encoding());
        // Do not replay stale controller state over the updated component.
        if (auto* controller = xml->getChildByName("IEditController"))
            xml->removeChildElement(controller, true);
        juce::AudioProcessor::copyXmlToBinary(*xml, current);
        if (current.getSize() > static_cast<std::size_t>(std::numeric_limits<int>::max()))
            throw std::invalid_argument("Preset is too large");
        applyState(std::string(static_cast<const char*>(current.getData()), current.getSize()));
        return; // applyState already refreshes parameter metadata.
    } else if (file.hasFileExtension("pd")) {
        if (!juce::String(description.name).equalsIgnoreCase("plugdata")
            || !juce::String(description.manufacturer).equalsIgnoreCase("plugdata"))
            throw std::invalid_argument("Pure Data patches require the plugdata VST3 instrument");
        const auto content = pd_state::pdPatchText(data);
        // Commit pending control edits before taking the live state template,
        // just as getState does; importing a patch must not reset parameters.
        if (parametersPending) {
            juce::MidiBuffer midi;
            processControlBlock(midi);
        }
        juce::MemoryBlock current;
        instance->getStateInformation(current);
        const auto imported = pd_state::importPdState(current, content,
            file.getLinkedTarget().getFullPathName());
        applyState(std::string(static_cast<const char*>(imported.getData()), imported.getSize()));
        return;
    } else {
        validateState(data.getData(), data.getSize(), StateKind::raw);
        instance->setStateInformation(data.getData(), static_cast<int>(data.getSize()));
    }
    discoverParameters();
}
juce::MemoryBlock Plugin::getState() {
    if (deck) throw std::invalid_argument("Deck sources use explicit session fields, not plugin state chunks");
    ControlOwnership lock(ownership);
    // Commit acknowledged edits before serialization. Some VST3s ignore
    // parameter flushes with zero samples, so pending edits need one block.
    // Ordinary captures don't advance DSP.
    if (parametersPending) {
        juce::MidiBuffer midi;
        processControlBlock(midi);
    }
    juce::MemoryBlock data;
    instance->getStateInformation(data);
    // JUCE always emits an XML envelope, even if the VST3 returned no state.
    // A nonempty envelope alone is not a restorable instrument.
    validateState(data.getData(), data.getSize(), StateKind::saved);
    return data;
}
void Plugin::loadState(const std::string& data) {
    if (deck) throw std::invalid_argument("Deck sources use explicit session fields, not plugin state chunks");
    ControlOwnership lock(ownership);
    validateState(data.data(), data.size(), StateKind::raw);
    applyState(data);
}
void Plugin::loadSavedState(const std::string& data) {
    if (deck) throw std::invalid_argument("Deck sources use explicit session fields, not plugin state chunks");
    ControlOwnership lock(ownership);
    validateState(data.data(), data.size(), StateKind::saved);
    applyState(data);
}
void Plugin::applyState(const std::string& data) {
    // Some instruments defer streamed state while processing is active.
    // Deactivate under ownership so their state is applied before restarting.
    instance->releaseResources();
    try {
        instance->setStateInformation(data.data(), static_cast<int>(data.size()));
    } catch (...) {
        instance->prepareToPlay(sampleRate, frames);
        throw;
    }
    instance->prepareToPlay(sampleRate, frames);
    // Alternate DSP and message dispatch so patch creation and its deferred
    // parameter-info notifications finish before publishing metadata.
    juce::MidiBuffer midi;
    for (int block = 0; block < 2; ++block) {
        midi.clear();
        processControlBlock(midi);
        juce::MessageManager::getInstance()->runDispatchLoopUntil(1);
    }
    // JUCE's state getter flushes queued controller updates from preroll.
    // Drain them before accepting new edits, or a later capture can overwrite
    // those edits with startup defaults. Never reload the component to do this:
    // closing a restored patch can enqueue destruction of its parameters.
    juce::MemoryBlock settledState;
    instance->getStateInformation(settledState);
    discoverParameters();
}
ParameterSnapshot Plugin::deckParameter(const std::string& key) const {
    ParameterSnapshot result;
    result.key = result.label = key;
    result.automatable = true;
    const auto seekStatus = key == "seek" ? deck->status() : DeckStatus{};
    result.rawValue = key == "seek" ? seekStatus.position : deck->parameter(key);
    result.value = result.rawValue;
    result.stringValue = juce::String(result.rawValue).toStdString();
    result.kind = "float";
    if (key == "index") {
        result.kind = "int";
        result.low = deck->trackCount() == 0 ? 0 : 1;
        result.high = deck->trackCount();
        result.discrete = true;
    } else if (key == "seek") {
        result.high = seekStatus.duration;
        result.units = "s";
    } else if (key == "play" || key == "sync" || key == "loop") {
        result.kind = "bool";
        result.boolean = result.discrete = true;
        result.value = result.rawValue != 0;
        result.stringValue = result.rawValue != 0 ? "true" : "false";
    } else if (key == "pitch") {
        result.low = -16;
        result.high = 16;
        result.units = "%";
    } else if (key == "nudge") {
        result.low = -1;
        result.high = 1;
    } else if (key == "phase_offset") {
        result.low = -0.5;
        result.high = 0.5;
        result.units = "beats";
    } else if (key == "loop_bars") {
        result.low = 1.0 / 32;
        result.high = 32;
        result.units = "bars";
        result.discrete = true;
        result.validValues = {"1/32", "1/16", "1/8", "1/4", "1/2", "1", "2", "4", "8", "16", "32"};
    }
    result.rawValue = result.high > result.low ? (result.rawValue - result.low) / (result.high - result.low) : 0.0;
    return result;
}
DeckStatus Plugin::deckStatus() const {
    if (!deck) throw std::invalid_argument("Source is not a deck");
    std::lock_guard<std::mutex> lock(deckMutex);
    return deck->status();
}
std::optional<bool> Plugin::deckCommand(const std::string& action, double value, double seekScale,
                                        const std::optional<std::string>& expectedSongId) {
    if (!deck) throw std::invalid_argument("Source is not a deck");
    std::lock_guard<std::mutex> deckLock(deckMutex);
    ControlOwnership lock(ownership);
    return deck->command(action, value, seekScale, expectedSongId);
}
void Plugin::setDeckClock(double bpm, double beat, double sampledAtSeconds) {
    if (!deck) throw std::invalid_argument("Source is not a deck");
    std::lock_guard<std::mutex> deckLock(deckMutex);
    ControlOwnership lock(ownership);
    deck->setClock(bpm, beat, sampledAtSeconds);
}
void Plugin::attachDeckTransport(Transport& transport) {
    if (!deck) return;
    std::lock_guard<std::mutex> lock(deckMutex);
    deckTransports.push_back(&transport);
}
void Plugin::detachDeckTransport(Transport& transport) {
    if (!deck) return;
    std::lock_guard<std::mutex> lock(deckMutex);
    deckTransports.erase(std::remove(deckTransports.begin(), deckTransports.end(), &transport), deckTransports.end());
}
void Plugin::updateDeckCatalog(const std::string& catalog) {
    if (!deck) throw std::invalid_argument("Source is not a deck");
    std::lock_guard<std::mutex> lock(deckMutex);
    deck->updateCatalog(catalog, ownership, deckTransports);
    description.path = deck->bankPath();
    description.name = deck->bankId();
    description.descriptiveName = description.name;
    description.identifier = "deck:" + deck->bankId();
}
void Plugin::reorderDeck(const std::vector<int>& slots) {
    if (!deck) throw std::invalid_argument("Source is not a deck");
    std::lock_guard<std::mutex> lock(deckMutex);
    deck->reorder(slots);
}
const char* Plugin::process(float* left, float* right, juce::MidiBuffer& midi,
                            juce::AudioBuffer<float>* sourceInput) {
    if (deck) { deck->render(left, right); return nullptr; }
    audio.clear();
    if (effect) {
        if (instance->getTotalNumInputChannels() == 1) {
            auto* mono = audio.getWritePointer(0);
            for (int i = 0; i < frames; ++i) mono[i] = 0.5f * left[i] + 0.5f * right[i];
        } else {
            audio.copyFrom(0, 0, left, frames);
            audio.copyFrom(1, 0, right, frames);
        }
    }
    // Captured samples live in the runner's scratch block, never in the
    // cleared output. An instrument that leaves a channel unwritten is silent.
    if (const auto* error = juce::processVST3Block(*instance, audio, midi, sourceInput)) return error;
    parametersPending = false;
    std::copy_n(audio.getReadPointer(0), frames, left);
    std::copy_n(audio.getReadPointer(instance->getMainBusNumOutputChannels() == 1 ? 0 : 1), frames, right);
    return nullptr;
}
} // namespace vcpi
