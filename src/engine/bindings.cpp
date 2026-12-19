#include "runtime.hpp"
#include "cue.hpp"
#include <pybind11/numpy.h>
#include <pybind11/pybind11.h>
#include <pybind11/stl.h>
#include <chrono>
#include <type_traits>
#include <utility>

namespace py = pybind11;
namespace vcpi {
namespace {
// The last reference can belong to a Python wrapper (GIL held) or to a
// native owner already running without it. Keep destruction on that thread
// but let the parent watcher run during joins and third-party destructors.
template <typename T, typename... Args>
std::shared_ptr<T> makeAudioOwner(Args... args) {
    py::gil_scoped_release release;
    return {new T(std::forward<Args>(args)...), [](T* value) {
        if (PyGILState_Check()) {
            py::gil_scoped_release release;
            delete value;
        } else {
            delete value;
        }
    }};
}
py::object pythonScalar(const Scalar& value) {
    return std::visit([](const auto& item) -> py::object { return py::cast(item); }, value);
}
Scalar nativeScalar(const py::object& value) {
    if (py::isinstance<py::bool_>(value)) return value.cast<bool>();
    if (py::isinstance<py::str>(value)) return value.cast<std::string>();
    if (PyNumber_Check(value.ptr())) return value.cast<double>();
    throw std::invalid_argument("Parameter values must be numeric, bool or string");
}
py::dict metadataDict(const PluginMetadata& info) {
    py::dict result;
    result["name"] = info.name;
    result["descriptive_name"] = info.descriptiveName;
    result["manufacturer_name"] = info.manufacturer;
    result["category"] = info.category;
    result["version"] = info.version;
    result["identifier"] = info.identifier;
    result["reported_latency_samples"] = info.latency;
    result["path_to_plugin_file"] = info.path;
    result["info_type"] = info.infoType;
    result["input_channels"] = info.inputChannels;
    return result;
}
py::dict parameterDescriptor(const ParameterSnapshot& info) {
    py::dict descriptor;
    descriptor["range"] = py::make_tuple(info.low, info.high);
    descriptor["kind"] = info.kind;
    descriptor["label"] = info.label;
    descriptor["units"] = info.units;
    descriptor["valid_values"] = info.validValues;
    descriptor["raw_value"] = info.rawValue;
    descriptor["string_value"] = info.stringValue;
    descriptor["is_automatable"] = info.automatable;
    descriptor["is_boolean"] = info.boolean;
    descriptor["is_discrete"] = info.discrete;
    descriptor["value"] = pythonScalar(info.value);
    return descriptor;
}
py::dict parameterDict(const std::vector<ParameterSnapshot>& parameters) {
    py::dict result;
    for (const auto& info : parameters)
        result[py::str(info.key)] = parameterDescriptor(info);
    return result;
}
py::dict deckDict(const DeckStatus& info) {
    py::dict result;
    result["bank_id"] = info.bankId;
    result["track_id"] = info.trackId;
    result["track_title"] = info.trackTitle;
    result["index"] = info.trackSelect;
    result["requested_track_id"] = info.requestedTrackId;
    result["requested_index"] = info.requestedTrackSelect;
    result["requested_seek"] = py::cast(info.requestedSeek);
    result["request_id"] = info.requestId;
    result["state"] = info.state;
    result["loading"] = info.loading;
    result["ready"] = info.ready;
    result["buffering"] = info.buffering;
    result["ended"] = info.ended;
    result["play"] = info.play;
    result["position"] = info.position;
    result["duration"] = info.duration;
    result["cue"] = std::max(0.0, info.cue);
    result["cue_set"] = info.cue != unsetCue;
    result["pitch"] = info.pitch;
    result["pitch_base"] = info.pitchBase;
    result["grid_octave"] = info.gridOctave;
    result["nudge"] = info.nudge;
    result["phase_offset"] = info.phaseOffset;
    result["loop_bars"] = info.loopBars;
    result["active_loop_bars"] = info.activeLoopBars;
    result["loop_state"] = info.loopState;
    result["loop_start"] = py::cast(info.loopStartSeconds);
    result["loop_error"] = info.loopError;
    result["song_wraps"] = info.songWraps;
    result["armed_loop_wraps"] = info.armedLoopWraps;
    result["slice_count"] = info.sliceCount;
    result["bpm"] = info.bpm;
    result["beat_offset"] = info.beatOffset;
    result["beat_confidence"] = info.beatConfidence;
    result["sync"] = info.sync;
    result["sync_filter"] = info.syncFilter;
    result["sync_active"] = info.syncActive;
    result["sync_error"] = info.syncError;
    result["playback_speed"] = info.playbackSpeed;
    result["waveform"] = info.waveform ? py::object(py::bytes(*info.waveform)) : py::none();
    result["waveform_detail"] = info.waveformDetail
        ? py::object(py::make_tuple(py::bytes(info.waveformDetail->first), info.waveformDetail->second))
        : py::none();
    const auto markerTuple = [](const std::vector<double>& markers) {
        py::tuple result(markers.size());
        for (std::size_t i = 0; i < markers.size(); ++i) result[i] = py::float_(markers[i]);
        return result;
    };
    result["waveform_markers"] = markerTuple(info.waveformMarkers);
    result["waveform_overview_markers"] = info.waveformOverviewMarkers
        ? markerTuple(*info.waveformOverviewMarkers) : py::tuple();
    result["beat_phase_error"] = info.beatPhaseError;
    result["error"] = info.error;
    result["song_bpms"] = py::cast(info.songBpms);
    result["analyzing_track_id"] = info.analyzingTrackId;
    py::dict songs;
    for (const auto& entry : info.songStates) {
        const auto& state = entry.second;
        py::dict song;
        song["position"] = state.position;
        song["cue"] = std::max(0.0, state.cue);
        if (state.cue == 0) song["cue_set"] = true;
        song["pitch"] = state.pitch;
        song["pitch_base"] = state.pitchBase;
        song["grid_octave"] = state.gridOctave;
        song["sync"] = state.sync;
        song["phase_offset"] = state.phaseOffset;
        song["play"] = state.play;
        const auto& loop = state.loop;
        if (loop.state != loopOff || loop.bars != 16) {
            py::dict settings;
            settings["loop_state"] = loopStates[loop.state];
            settings["loop_bars"] = loop.bars;
            settings["active_loop_bars"] = loop.activeBars;
            settings["loop_start"] = loop.state >= looping ? py::cast(loop.start) : py::none();
            song["loop"] = std::move(settings);
        }
        songs[py::str(entry.first)] = std::move(song);
    }
    result["song_states"] = std::move(songs);
    return result;
}
py::dict realtimeDict(const RealtimeStats& info) {
    py::dict result;
    result["state"] = info.state;
    result["policy"] = info.policy;
    result["priority"] = info.priority;
    result["requested_priority"] = info.requestedPriority;
    result["requested_policy"] = info.requestedPolicy;
    result["error_domain"] = info.errorDomain;
    result["error_message"] = info.errorMessage;
    result["error"] = info.error;
    result["thread_id"] = info.threadId;
    return result;
}
py::dict transportDict(const TransportStats& info) {
    py::dict result;
    result["sequence"] = info.sequence;
    result["submitted"] = info.submitted;
    result["progress"] = info.progress;
    result["misses"] = info.misses;
    // The shared failure record is byte-bounded, even mid-codepoint.
    auto* failure = PyUnicode_DecodeUTF8(info.failure.data(), info.failure.size(), "replace");
    if (!failure) throw py::error_already_set();
    result["failure"] = py::reinterpret_steal<py::str>(failure);
    result["midi_pending"] = info.midiPending;
    result["midi_sent"] = info.midiSent;
    result["midi_consumed"] = info.midiConsumed;
    result["audio_peak"] = info.audioPeak;
    result["realtime"] = realtimeDict(info.realtime);
    result["renderer_pid"] = info.rendererPid;
    result["wakeup_mode"] = info.wakeupMode == WakeupMode::poll ? "poll" : "notify";
    result["timing_enabled"] = info.timingEnabled;
    py::dict timing;
    timing["coherent"] = info.timing.coherent;
    timing["count"] = info.timing.count;
    timing["wakeup_ns_sum"] = info.timing.wakeupNsSum;
    timing["render_ns_sum"] = info.timing.renderNsSum;
    timing["render_cpu_ns_sum"] = info.timing.renderCpuNsSum;
    timing["cpu_clock_errors"] = info.timing.cpuClockErrors;
    timing["wakeup_histogram"] = info.timing.wakeupHistogram;
    timing["render_histogram"] = info.timing.renderHistogram;
    timing["render_cpu_histogram"] = info.timing.renderCpuHistogram;
    result["timing"] = std::move(timing);
    return result;
}
py::dict engineDict(const EngineStats& info) {
    py::dict result;
    result["running"] = info.running;
    result["stream_open"] = info.streamOpen;
    result["eligible_tracks"] = info.eligibleTracks;
    result["underruns"] = info.underruns;
    result["render_errors"] = info.renderErrors;
    result["callback_count"] = info.callbackCount;
    result["last_callback_ms"] = info.lastCallbackMs;
    result["peak_callback_ms"] = info.peakCallbackMs;
    result["deadline_misses"] = info.deadlineMisses;
    result["block_period_ms"] = info.blockPeriodMs;
    result["backend_label"] = info.backendLabel;
    result["output_name"] = info.outputName.empty() ? py::object(py::none()) : py::object(py::str(info.outputName));
    result["output_index"] = info.outputIndex < 0 ? py::object(py::none()) : py::object(py::int_(info.outputIndex));
    result["output_channels"] = info.outputChannels;
    result["input_channels"] = info.inputChannels;
    result["output_peak"] = info.outputPeak;
    result["realtime"] = realtimeDict(info.realtime);
    return result;
}
py::array_t<float> audioArray(std::vector<float> samples, int channels = 2) {
    auto* storage = new std::vector<float>(std::move(samples));
    const auto frames = static_cast<py::ssize_t>(storage->size() / channels);
    py::capsule owner(storage, [](void* pointer) { delete static_cast<std::vector<float>*>(pointer); });
    return py::array_t<float>({frames, static_cast<py::ssize_t>(channels)},
                             {static_cast<py::ssize_t>(channels * sizeof(float)), static_cast<py::ssize_t>(sizeof(float))},
                             storage->data(), owner);
}
using StereoArray = py::array_t<float, py::array::c_style>;
std::size_t stereoFrames(const StereoArray& audio) {
    if (audio.ndim() != 2 || audio.shape(1) != 2 ||
        reinterpret_cast<std::uintptr_t>(audio.data()) % alignof(float))
        throw std::invalid_argument("Expected aligned stereo audio with shape (frames, 2)");
    return static_cast<std::size_t>(audio.shape(0));
}
}
PYBIND11_MODULE(_vcpi_native, module) {
    module.doc() = "Native vcpi control API; audio rendering never calls Python";
    py::register_exception<MidiFull>(module, "FifoFull", PyExc_BufferError);
    py::register_exception<NativeTimeout>(module, "NativeTimeout", PyExc_TimeoutError);
    py::register_exception<NativeOwnershipFailure>(module, "OwnershipError", PyExc_RuntimeError);
    py::class_<Plugin, std::shared_ptr<Plugin>>(module, "Plugin")
        .def(py::init(&makeAudioOwner<Plugin, const std::string&, double, int, const std::string&>),
             py::arg("path"), py::arg("sample_rate"), py::arg("frames"), py::arg("kind") = "instrument")
        .def("metadata", [](Plugin& plugin) {
            PluginMetadata result;
            { py::gil_scoped_release release; result = plugin.metadata(); }
            return metadataDict(result);
        })
        .def("parameters", [](Plugin& plugin) {
            std::vector<ParameterSnapshot> result;
            { py::gil_scoped_release release; result = plugin.parameters(); }
            return parameterDict(result);
        })
        .def("parameter", [](Plugin& plugin, const std::string& key) {
            ParameterSnapshot result;
            { py::gil_scoped_release release; result = plugin.parameterSnapshot(key); }
            return parameterDescriptor(result);
        }, py::arg("name"))
        .def("get_parameter", [](Plugin& plugin, const std::string& key) {
            Scalar result;
            { py::gil_scoped_release release; result = plugin.getParameter(key); }
            return pythonScalar(result);
        }, py::arg("name"))
        .def("set_parameter", [](Plugin& plugin, const std::string& key, const py::object& value) {
            const auto input = nativeScalar(value);
            Scalar result;
            { py::gil_scoped_release release; result = plugin.setParameter(key, input); }
            return pythonScalar(result);
        }, py::arg("name"), py::arg("value"))
        .def("deck_status", [](Plugin& plugin) {
            DeckStatus result;
            { py::gil_scoped_release release; result = plugin.deckStatus(); }
            return deckDict(result);
        })
        .def("deck_command", &Plugin::deckCommand, py::arg("action"), py::arg("value") = 0.0,
             py::arg("seek_scale") = 1.0, py::kw_only(), py::arg("expected_song_id") = py::none(),
             "Reject a command with False if its expected song changed or is switching.",
             py::call_guard<py::gil_scoped_release>())
        .def("set_deck_clock",
             [monotonic = py::object(py::module_::import("time").attr("monotonic"))](
                 Plugin& plugin, double bpm, double beat, double sampledAt) {
                 const double pythonNow = monotonic().cast<double>();
                 const double nativeNow = std::chrono::duration<double>(
                     std::chrono::steady_clock::now().time_since_epoch()).count();
                 const double nativeSampledAt = nativeNow - (pythonNow - sampledAt);
                 py::gil_scoped_release release;
                 plugin.setDeckClock(bpm, beat, nativeSampledAt);
             }, py::arg("bpm"), py::arg("beat"), py::arg("sampled_at"))
        .def("update_deck_catalog", &Plugin::updateDeckCatalog, py::arg("catalog"),
             py::call_guard<py::gil_scoped_release>())
        .def("reorder_deck", &Plugin::reorderDeck, py::arg("slots"),
             py::call_guard<py::gil_scoped_release>())
        .def("load_preset", &Plugin::loadPreset, py::arg("path"), py::call_guard<py::gil_scoped_release>())
        .def("get_state", [](Plugin& plugin) {
            juce::MemoryBlock result;
            { py::gil_scoped_release release; result = plugin.getState(); }
            return py::bytes(static_cast<const char*>(result.getData()), result.getSize());
        })
        .def("load_state", [](Plugin& plugin, const py::bytes& state) {
            const std::string data = state;
            py::gil_scoped_release release;
            plugin.loadState(data);
        }, py::arg("state"))
        .def("load_saved_state", [](Plugin& plugin, const py::bytes& state) {
            const std::string data = state;
            py::gil_scoped_release release;
            plugin.loadSavedState(data);
        }, py::arg("state"));
    py::class_<Transport, std::shared_ptr<Transport>>(module, "Transport")
        .def(py::init<const std::string&, int, bool>(), py::arg("path"), py::arg("frames"), py::arg("create"), py::call_guard<py::gil_scoped_release>())
        .def("set_timing_enabled", &Transport::setTimingEnabled, py::arg("enabled"))
        .def("set_failure", &Transport::setFailure, py::arg("error"), py::kw_only(),
             py::arg("render_error") = true)
        .def("send_midi", [](Transport& transport, const py::bytes& bytes) {
            const std::string message = bytes;
            py::gil_scoped_release release;
            transport.sendMidi(message);
        }, py::arg("message"))
        .def("stats", [](Transport& transport) {
            TransportStats result;
            { py::gil_scoped_release release; result = transport.stats(); }
            return transportDict(result);
        });
    py::class_<TrackRunner, std::shared_ptr<TrackRunner>>(module, "TrackRunner")
        .def(py::init(&makeAudioOwner<TrackRunner, std::shared_ptr<Transport>, std::shared_ptr<Plugin>, double, int>),
             py::arg("transport"), py::arg("plugin"), py::arg("sample_rate"), py::arg("frames"))
        .def("set_effects", &TrackRunner::setEffects, py::arg("effects"), py::call_guard<py::gil_scoped_release>())
        .def("attach_input", &TrackRunner::attachInput, py::arg("input"), py::call_guard<py::gil_scoped_release>())
        .def("barrier", &TrackRunner::barrier, py::call_guard<py::gil_scoped_release>())
        .def("wake", &TrackRunner::wake)
        .def("shutdown", &TrackRunner::shutdown, py::call_guard<py::gil_scoped_release>())
        .def("render_once", [](TrackRunner& runner) {
            std::vector<float> result;
            { py::gil_scoped_release release; result = runner.renderOnce(); }
            return audioArray(std::move(result));
        });
    py::class_<CueBuffer, std::shared_ptr<CueBuffer>>(module, "CueBuffer")
        .def(py::init<const std::string&, int, bool>(), py::arg("path"), py::arg("frames"),
             py::arg("create"), py::call_guard<py::gil_scoped_release>())
        .def("begin_recording", &CueBuffer::beginRecording, py::arg("skip_frames") = 0)
        .def("read_recording", [](CueBuffer& buffer, StereoArray output) {
            const auto frames = stereoFrames(output);
            return buffer.readRecording(output.mutable_data(), frames);
        }, py::arg("output").noconvert())
        .def("read_block", [](CueBuffer& buffer, int frames, int channels, double ratio, ChannelPair pair) {
            const auto mapped = StereoChannels::from(pair);
            if (frames < 1 || frames > 65536 || std::max(pair[0], pair[1]) > channels ||
                    !(ratio >= 1.0 / 96.0 && ratio <= 96.0))
                throw std::invalid_argument("Invalid cue read format");
            auto output = py::array_t<float>({frames, channels});
            auto* samples = output.mutable_data();
            {
                py::gil_scoped_release release;
                if (channels > 2) std::fill_n(samples, static_cast<std::size_t>(frames) * channels, 0.0f);
                buffer.read(samples, frames, channels, ratio, mapped);
            }
            return output;
        }, py::arg("frames"), py::arg("channels") = 2, py::arg("ratio") = 1.0,
           py::arg("pair") = py::make_tuple(1, 2),
           "Read from the cue buffer offline instead of opening a playback stream.");
    module.def("save_loop", [](const std::string& path, const StereoArray& samples, int sampleRate, double bpm) {
        const auto frames = stereoFrames(samples);
        const auto* data = samples.data();
        py::gil_scoped_release release;
        return saveLoop(path, data, frames, sampleRate, bpm);
    }, py::arg("path"), py::arg("samples").noconvert(), py::arg("sample_rate"), py::arg("bpm"));
    py::class_<MultiOutput>(module, "MultiOutput")
        .def(py::init<MultiOutput::Sources, double, int, CaptureSources>(), py::arg("sources"),
             py::arg("master_rate"), py::arg("frames"), py::arg("capture") = CaptureSources{})
        .def("start", &MultiOutput::start, py::arg("index"), py::arg("expected_name"),
             py::arg("hostapi_name") = "", py::call_guard<py::gil_scoped_release>())
        .def("stop", &MultiOutput::stop, py::call_guard<py::gil_scoped_release>())
        .def("capture_block", [](MultiOutput& device, py::array_t<float, py::array::c_style> input) {
            if (input.ndim() != 2 || input.shape(0) > 65536 || input.shape(1) > 65536)
                throw std::invalid_argument("Expected a two-dimensional capture block");
            auto* data = input.data();
            const auto frames = static_cast<int>(input.shape(0)), channels = static_cast<int>(input.shape(1));
            py::gil_scoped_release release;
            device.captureBlock(data, frames, channels);
        }, py::arg("input").noconvert(), "Feed one interleaved device capture block offline.")
        .def("render_block", [](MultiOutput& output) {
            std::pair<std::vector<float>, int> result;
            { py::gil_scoped_release release; result = output.renderBlock(); }
            return audioArray(std::move(result.first), result.second);
        }, "Read one period at the graph rate without opening a device.")
        .def("stats", [](MultiOutput& output) {
            CueOutputStats info;
            { py::gil_scoped_release release; info = output.stats(); }
            py::dict result;
            result["active"] = info.active;
            result["callbacks"] = info.callbacks;
            result["sample_rate"] = info.sampleRate;
            result["block_period_ms"] = info.blockPeriodMs;
            result["channels"] = info.channels;
            result["input_channels"] = info.inputChannels;
            return result;
        });
    py::class_<CueOutput, MultiOutput>(module, "CueOutput")
        .def(py::init<std::shared_ptr<CueBuffer>, double, int>(), py::arg("buffer"),
             py::arg("master_rate"), py::arg("frames"))
        .def("start", &CueOutput::start, py::arg("index"), py::arg("expected_name"),
             py::arg("channels") = py::make_tuple(1, 2), py::arg("hostapi_name") = "",
             py::call_guard<py::gil_scoped_release>());
    py::class_<Engine>(module, "Engine")
        .def(py::init<double, int>(), py::arg("sample_rate"), py::arg("frames"), py::call_guard<py::gil_scoped_release>())
        .def("set_shared_signals", [](Engine& engine, py::buffer signals) {
            auto view = signals.request(true);
            if (view.ndim != 1 || view.shape[0] != 2 || view.itemsize != sizeof(std::uint64_t) ||
                (view.format != "<Q" && view.format != "Q") ||
                view.strides[0] != sizeof(std::uint64_t) ||
                reinterpret_cast<std::uintptr_t>(view.ptr) % alignof(std::uint64_t))
                throw std::invalid_argument("Expected aligned shared output signal storage");
            // Pin the export, not just the exporter. Keep a local owner until
            // the GIL is restored even if the native bind rejects this buffer.
            auto owner = std::make_shared<py::buffer_info>(std::move(view));
            py::gil_scoped_release release;
            engine.setSharedSignals({owner, static_cast<std::uint64_t*>(owner->ptr)});
        })
        .def("attach", &Engine::attach, py::arg("index"), py::arg("transport"), py::arg("gain") = 1.0,
             py::arg("muted") = false, py::arg("solo") = false, py::arg("eq") = Engine::EqGains{},
             py::arg("enabled") = true, py::arg("delay_ms") = 0.0, py::call_guard<py::gil_scoped_release>())
        .def("set_track", &Engine::setTrack, py::arg("index"), py::arg("gain"), py::arg("muted"), py::arg("solo"), py::call_guard<py::gil_scoped_release>())
        .def("set_master_gain", &Engine::setMasterGain, py::arg("gain"), py::call_guard<py::gil_scoped_release>())
        .def("set_mixer", &Engine::setMixer, py::arg("tracks"), py::arg("master_gain"), py::call_guard<py::gil_scoped_release>())
        .def("set_master_effects", &Engine::setMasterEffects, py::arg("effects"), py::call_guard<py::gil_scoped_release>())
        .def("attach_cue", &Engine::attachCue, py::arg("buffer"), py::call_guard<py::gil_scoped_release>())
        .def("attach_output_buses", &Engine::attachOutputBuses, py::arg("paths"), py::call_guard<py::gil_scoped_release>())
        .def("set_output_delays", &Engine::setOutputDelays, py::arg("delays"), py::call_guard<py::gil_scoped_release>())
        .def("set_cue", &Engine::setCue, py::arg("index"), py::arg("gain"), py::arg("mix"),
             py::arg("sequence") = 0, py::call_guard<py::gil_scoped_release>())
        .def("start", [](Engine& engine, const py::object& device,
                         std::optional<ChannelPair> master, std::optional<ChannelPair> cue,
                         const std::optional<DirectChannels>& direct, CaptureSources capture) {
            int index = -1;
            std::string name, backend;
            if (py::isinstance<py::dict>(device)) {
                const auto selector = device.cast<py::dict>();
                name = selector["name"].cast<std::string>();
                backend = selector["hostapi_name"].cast<std::string>();
                if (name.empty() || backend.empty()) throw std::invalid_argument("Expected exact output name and backend");
            } else if (py::isinstance<py::str>(device)) {
                name = device.cast<std::string>();
                if (name.empty()) throw std::invalid_argument("Expected exact output name");
            } else if (!device.is_none()) index = device.cast<int>();
            py::gil_scoped_release release;
            engine.start(index, name, backend, OutputRouting::from(master, cue, direct), std::move(capture));
        }, py::arg("device") = py::none(), py::arg("master_channels") = py::make_tuple(1, 2),
           py::arg("cue_channels") = py::none(), py::arg("direct_channels") = py::none(),
           py::arg("capture") = CaptureSources{})
        .def("set_output_channels", [](Engine& engine, std::optional<ChannelPair> master,
                                       std::optional<ChannelPair> cue, const std::optional<DirectChannels>& direct) {
            engine.setOutputChannels(OutputRouting::from(master, cue, direct));
        }, py::arg("master_channels"), py::arg("cue_channels"), py::arg("direct_channels") = py::none(),
           py::call_guard<py::gil_scoped_release>())
        .def("stop", &Engine::stop, py::call_guard<py::gil_scoped_release>())
        .def("shutdown", &Engine::shutdown, py::call_guard<py::gil_scoped_release>())
        .def("barrier", &Engine::barrier, py::call_guard<py::gil_scoped_release>())
        .def("track_peaks", &Engine::trackPeaks, "Recent post-fader stereo sample peaks, before master processing.")
        .def("master_peak", &Engine::masterPeak, "Recent stereo sample peak after master processing and gain, before output clamping.")
        .def("stats", [](Engine& engine) {
            EngineStats result;
            { py::gil_scoped_release release; result = engine.stats(); }
            return engineDict(result);
        })
        .def("render_block", [](Engine& engine, std::optional<ChannelPair> master,
                                std::optional<ChannelPair> cue, std::optional<double> outputRate,
                                const std::optional<DirectChannels>& direct) {
            const auto routes = OutputRouting::from(master, cue, direct);
            std::vector<float> result;
            { py::gil_scoped_release release; result = engine.renderBlock(routes, outputRate); }
            return audioArray(std::move(result), routes.minimumWidth());
        }, py::arg("master_channels") = py::make_tuple(1, 2), py::arg("cue_channels") = py::none(),
           py::arg("output_rate") = py::none(), py::arg("direct_channels") = py::none(),
           "Render one output period offline; cue-only output may use a different device rate.");
    module.def("devices", [] {
        std::vector<DeviceInfo> result;
        { py::gil_scoped_release release; result = devices(); }
        py::list values;
        for (const auto& info : result) {
            py::dict item;
            item["name"] = info.name;
            item["max_input_channels"] = info.maxInputChannels;
            item["max_output_channels"] = info.maxOutputChannels;
            item["hostapi"] = info.hostapi;
            item["hostapi_name"] = info.hostapiName;
            item["index"] = info.index;
            values.append(std::move(item));
        }
        return values;
    });
    module.def("backend_info", [] {
        py::dict result;
        result["engine"] = "native C++17 / PortAudio";
        result["plugin_host"] = "JUCE " JUCE_STRINGIFY(JUCE_MAJOR_VERSION) "."
            JUCE_STRINGIFY(JUCE_MINOR_VERSION) "." JUCE_STRINGIFY(JUCE_BUILDNUMBER) " VST3";
        result["transport_version"] = transportVersion;
        return result;
    });
}
} // namespace vcpi
