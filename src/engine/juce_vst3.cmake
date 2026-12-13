# JUCE 8.0.6 VST3 host adaptations.
# Patch build-local copies so cached and externally supplied sources stay clean.
set(processors "${juce_SOURCE_DIR}/modules/juce_audio_processors")
set(overlay "${CMAKE_CURRENT_BINARY_DIR}/vcpi_juce_processors")
file(MAKE_DIRECTORY "${overlay}/format_types")
set(common format_types/juce_VST3Common.h)
set(host format_types/juce_VST3PluginFormat.cpp)
set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS "${processors}/${common}" "${processors}/${host}")
file(READ "${processors}/${common}" header)
file(READ "${processors}/${host}" implementation)

function(vcpi_patch_vst3 source needle replacement)
    string(REPLACE "${needle}" "${replacement}" patched "${${source}}")
    if(patched STREQUAL ${source})
        message(FATAL_ERROR "JUCE VST3 host changed; cannot patch: ${needle}")
    endif()
    set(${source} "${patched}" PARENT_SCOPE)
endfunction()

# JUCE's void setter drops the component result. Abort before synchronising
# the optional controller; Plugin::applyState reactivates DSP on exceptions.
string(PREPEND implementation "#include <stdexcept>\n")
vcpi_patch_vst3(implementation
    [=[            if (componentStream != nullptr && holder->component != nullptr)
                holder->component->setState (componentStream.get());]=]
    [=[            if (componentStream == nullptr || holder->component == nullptr
                || holder->component->setState (componentStream.get()) != kResultOk)
                throw std::runtime_error ("VST3 rejected component state");]=])

# setupIO probes 44.1 kHz/1024 during discovery. Only the selected setup in
# prepareToPlay is binding. Keep failures local to the instance: JUCE can
# also prepare from a plug-in restart callback, where we must not throw.
vcpi_patch_vst3(implementation
    [=[        warnOnFailure (processor->setupProcessing (setup));

        holder->initialise();]=]
    [=[        if (processor->setupProcessing (setup) != kResultOk)
            return rejectSetup ("VST3 rejected setupProcessing");

        holder->initialise();]=])
vcpi_patch_vst3(implementation
    [=[        warnOnFailure (processor->setBusArrangements (inData,  static_cast<int32> (inArrangements .size()),
                                                      outData, static_cast<int32> (outArrangements.size())));]=]
    [=[        if (processor->setBusArrangements (inData,  static_cast<int32> (inArrangements .size()),
                                           outData, static_cast<int32> (outArrangements.size())) != kResultOk)
            return rejectSetup ("VST3 rejected setBusArrangements");]=])
vcpi_patch_vst3(implementation
    [=[            warnOnFailure (holder->component->activateBus (Vst::kAudio, Vst::kInput,  i, getBus (true,  i)->isEnabled() ? 1 : 0));]=]
    [=[            if (holder->component->activateBus (Vst::kAudio, Vst::kInput, i, getBus (true, i)->isEnabled()) != kResultOk)
                return rejectSetup ("VST3 rejected input bus activation");]=])
vcpi_patch_vst3(implementation
    [=[            warnOnFailure (holder->component->activateBus (Vst::kAudio, Vst::kOutput, i, getBus (false, i)->isEnabled() ? 1 : 0));]=]
    [=[            if (holder->component->activateBus (Vst::kAudio, Vst::kOutput, i, getBus (false, i)->isEnabled()) != kResultOk)
                return rejectSetup ("VST3 rejected output bus activation");]=])
vcpi_patch_vst3(implementation "static void setStateForAllEventBuses" "static bool setStateForAllEventBuses")
vcpi_patch_vst3(implementation
    [=[    for (Steinberg::int32 i = numBuses; --i >= 0;)
        warnOnFailure (component->activateBus (Vst::kEvent, direction, i, state));]=]
    [=[    bool ok = true;
    for (Steinberg::int32 i = numBuses; --i >= 0;)
        if (component->activateBus (Vst::kEvent, direction, i, state) != kResultOk)
            ok = false;
    return ok;]=])
vcpi_patch_vst3(implementation
    [=[    void setStateForAllMidiBuses (bool newState)
    {
        setStateForAllEventBuses (holder->component.get(), newState, Direction::input);
        setStateForAllEventBuses (holder->component.get(), newState, Direction::output);]=]
    [=[    bool setStateForAllMidiBuses (bool newState)
    {
        const auto inputs = setStateForAllEventBuses (holder->component.get(), newState, Direction::input);
        const auto outputs = setStateForAllEventBuses (holder->component.get(), newState, Direction::output);
        return inputs && outputs;]=])
vcpi_patch_vst3(implementation
    [=[        setStateForAllMidiBuses (true);

        warnOnFailure (holder->component->setActive (true));
        warnOnFailureIfImplemented (processor->setProcessing (true));

        isActive = true;]=]
    [=[        activate();
    }

    const char* setupError = nullptr;

    void rejectSetup (const char* error)
    {
        setupError = error;
        if (isActive)
            deactivate();
        else
            setStateForAllMidiBuses (false);
    }

    void activate()
    {
        if (! setStateForAllMidiBuses (true))
            return rejectSetup ("VST3 rejected MIDI bus activation");
        if (holder->component->setActive (true) != kResultOk)
            return rejectSetup ("VST3 rejected setActive");

        // JUCE's deactivate() must now run even if setProcessing fails.
        isActive = true;
        const auto result = processor->setProcessing (true);
        if (result != kResultOk && result != kNotImplemented)
            return rejectSetup ("VST3 rejected setProcessing");
        setupError = nullptr;]=])
vcpi_patch_vst3(implementation
    [=[            processor->setProcessing (false);
            holder->component->setActive (false);

            holder->component->setActive (true);
            processor->setProcessing (true);]=]
    [=[            if (isActive)
            {
                deactivate();
                activate();
            }]=])

# JUCE's processBlock is void. Return static diagnostics to our float host
# under the same process lock, without throwing or allocating in a callback.
vcpi_patch_vst3(implementation
    [=[    void processBlock (AudioBuffer<float>& buffer, MidiBuffer& midiMessages) override
    {]=]
    [=[    void processBlock (AudioBuffer<float>& buffer, MidiBuffer& midiMessages) override
    {
        processChecked (buffer, midiMessages);
    }

    const char* processChecked (AudioBuffer<float>& buffer, MidiBuffer& midiMessages)
    {]=])
vcpi_patch_vst3(implementation
    [=[        if (isActive && processor != nullptr)
            processAudio (buffer, midiMessages, Vst::kSample32, false);]=]
    [=[        if (! isActive || processor == nullptr)
            return setupError != nullptr ? setupError : "VST3 processor inactive";
        return processAudio (buffer, midiMessages, Vst::kSample32, false);]=])
vcpi_patch_vst3(implementation "    void processAudio (AudioBuffer<FloatType>&"
    "    const char* processAudio (AudioBuffer<FloatType>&")
vcpi_patch_vst3(implementation "        processor->process (data);"
    [=[        if (processor->process (data) != kResultOk)
            return "VST3 process failed";]=])
vcpi_patch_vst3(implementation "        MidiEventList::toMidiBuffer (midiMessages, *midiOutputs);"
    [=[        MidiEventList::toMidiBuffer (midiMessages, *midiOutputs);
        return nullptr;]=])
vcpi_patch_vst3(implementation "} // namespace juce"
    [=[const char* processVST3Block (AudioPluginInstance& plugin, AudioBuffer<float>& buffer, MidiBuffer& midi)
{
    return static_cast<VST3PluginInstance&> (plugin).processChecked (buffer, midi);
}
} // namespace juce]=])

# Use the same bound as MidiEventList::toEventList, not the transport FIFO size.
string(REGEX MATCH "enum \\{ maxNumEvents = ([0-9]+) \\};" limit "${header}")
if(NOT limit)
    message(FATAL_ERROR "JUCE VST3 event limit changed; review event preallocation")
endif()
set(capacity "${CMAKE_MATCH_1}")
set(plugin_header "${CMAKE_CURRENT_LIST_DIR}/plugin.hpp")
set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS "${plugin_header}")
file(READ "${plugin_header}" plugin_declarations)
if(NOT plugin_declarations MATCHES "constexpr std::size_t midiMaxBytes = ([0-9]+);")
    message(FATAL_ERROR "Cannot determine vcpi MIDI message size")
endif()
set(max_bytes "${CMAKE_MATCH_1}")

# Both lists retain storage across clearQuick(). An output SysEx may point
# into the input buffer that JUCE clears and reuses immediately after process.
# Give each output event a bounded slot so even a passthrough is safe.
string(REPLACE "    MidiEventList() = default;"
    "    explicit MidiEventList (bool output = false)
    {
        events.ensureStorageAllocated (${capacity});
        if (output)
            outputData.malloc (${capacity} * ${max_bytes});
    }"
    patched_header "${header}")
string(REPLACE "midiOutputs = addVSTComSmartPtrOwner (new MidiEventList);"
    "midiOutputs = addVSTComSmartPtrOwner (new MidiEventList (true));"
    patched_host "${implementation}")
if(patched_header STREQUAL header OR patched_host STREQUAL implementation)
    message(FATAL_ERROR "JUCE VST3 host changed; review event preallocation")
endif()
vcpi_patch_vst3(patched_header
    "    Array<Steinberg::Vst::Event, CriticalSection> events;"
    "    HeapBlock<uint8, true> outputData;
    Array<Steinberg::Vst::Event, CriticalSection> events;")
vcpi_patch_vst3(patched_header "        events.add (e);"
    "        if (events.size() >= ${capacity})
            return Steinberg::kResultFalse;

        if (outputData.getData() != nullptr && e.type == Steinberg::Vst::Event::kDataEvent)
        {
            const auto& d = e.data;
            if (d.type != Steinberg::Vst::DataEvent::kMidiSysEx || d.bytes == nullptr
                || d.size < 2 || d.size > ${max_bytes} || d.bytes[0] != 0xf0 || d.bytes[d.size - 1] != 0xf7)
                return Steinberg::kResultFalse;

            auto* slot = outputData.getData() + events.size() * ${max_bytes};
            std::memcpy (slot, d.bytes, d.size);
            auto stored = e;
            stored.data.bytes = slot;
            events.add (stored);
        }
        else
            events.add (e);")

# Only SysEx can exceed three bytes. Borrow the input for the duration of
# process(), and write validated output bytes straight to the reserved buffer.
# Both metadata.getMessage() and createSysExMessage() can allocate.
vcpi_patch_vst3(patched_header "        const auto msg = metadata.getMessage();"
    [=[        if (metadata.numBytes > 3)
        {
            if (metadata.data[0] == 0xf0)
            {
                Steinberg::Vst::Event e{};
                e.type = Steinberg::Vst::Event::kDataEvent;
                e.sampleOffset = metadata.samplePosition;
                e.data.type = Steinberg::Vst::DataEvent::kMidiSysEx;
                e.data.bytes = metadata.data;
                e.data.size = (uint32) metadata.numBytes;
                result.addEvent (e);
            }
            return;
        }

        const auto msg = metadata.getMessage();]=])
vcpi_patch_vst3(patched_header "            if (const auto message = toMidiMessage (e))"
    [=[            if (e.type == Steinberg::Vst::Event::kDataEvent)
                result.addEvent (e.data.bytes, (int) e.data.size, e.sampleOffset);
            else if (const auto message = toMidiMessage (e))]=])
file(CONFIGURE OUTPUT "${overlay}/${common}" CONTENT "${patched_header}" @ONLY)

# The headless owners don't run JUCE's timer loop between commands. Service
# renderer updates on ordinary owner reads and *before* committing a new edit.
# Avoid a full parameter scan per access when no renderer work is queued.
vcpi_patch_vst3(patched_host "            cache.set (index, value);"
    [=[        {
            cache.set (index, value);
            pending.store (true, std::memory_order_release);
        }]=])
vcpi_patch_vst3(patched_host "    void flush()\n    {"
    [=[    std::atomic<bool> pending { false };

    void flushForParameterAccess()
    {
        if (pending.load (std::memory_order_acquire) && MessageManager::getInstance()->isThisTheMessageThread())
            flush();
    }

    void flush()
    {
        pending.store (false, std::memory_order_relaxed);]=])
vcpi_patch_vst3(patched_host "            return pluginInstance.cachedParamValues.get (vstParamIndex);"
    [=[            pluginInstance.parameterDispatcher.flushForParameterAccess();
            return pluginInstance.cachedParamValues.get (vstParamIndex);]=])
vcpi_patch_vst3(patched_host "            pluginInstance.cachedParamValues.set (vstParamIndex, newValue);"
    [=[            pluginInstance.parameterDispatcher.flushForParameterAccess();
            pluginInstance.cachedParamValues.set (vstParamIndex, newValue);]=])
file(CONFIGURE OUTPUT "${overlay}/${host}" CONTENT "${patched_host}" @ONLY)

# JUCE's single translation unit uses quoted relative includes. Mirror just
# that include chain, falling back to the original module for everything else.
set(unit juce_audio_processors.cpp)
configure_file("${processors}/${unit}" "${overlay}/${unit}" COPYONLY)
if(APPLE)
    set(unit juce_audio_processors.mm)
    configure_file("${processors}/${unit}" "${overlay}/${unit}" COPYONLY)
endif()
list(REMOVE_ITEM juce_sources "${processors}/${unit}")
list(APPEND juce_sources "${overlay}/${unit}")
set_source_files_properties("${overlay}/${unit}" PROPERTIES
    INCLUDE_DIRECTORIES "${processors};${processors}/format_types")
