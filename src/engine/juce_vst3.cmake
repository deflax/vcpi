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

# Use the same bound as MidiEventList::toEventList, not the transport FIFO size.
string(REGEX MATCH "enum \\{ maxNumEvents = ([0-9]+) \\};" limit "${header}")
if(NOT limit)
    message(FATAL_ERROR "JUCE VST3 event limit changed; review input event preallocation")
endif()
set(capacity "${CMAKE_MATCH_1}")
string(REPLACE "    MidiEventList() = default;"
    "    MidiEventList() = default;\n    explicit MidiEventList (int capacity) { events.ensureStorageAllocated (capacity); }"
    patched_header "${header}")
string(REPLACE "midiInputs  = addVSTComSmartPtrOwner (new MidiEventList);"
    "midiInputs  = addVSTComSmartPtrOwner (new MidiEventList (${capacity}));"
    patched_host "${implementation}")
if(patched_header STREQUAL header OR patched_host STREQUAL implementation)
    message(FATAL_ERROR "JUCE VST3 host changed; review input event preallocation")
endif()
file(CONFIGURE OUTPUT "${overlay}/${common}" CONTENT "${patched_header}" @ONLY)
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
