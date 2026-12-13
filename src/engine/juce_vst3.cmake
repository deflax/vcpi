# Patch build-local copies of the pinned JUCE 9.0.7 headless VST3 host.
set(processors "${juce_SOURCE_DIR}/modules/juce_audio_processors_headless")
set(juce_overlay "${CMAKE_CURRENT_BINARY_DIR}/vcpi_juce_overlay")
set(overlay "${juce_overlay}/juce_audio_processors_headless")
set(stage "${CMAKE_CURRENT_BINARY_DIR}/vcpi_juce_patch_staging")
set(vst3_patch "${CMAKE_CURRENT_LIST_DIR}/juce_vst3.patch")
set(vst3_sources format_types/juce_VST3Common.h format_types/juce_VST3PluginFormatImpl.h)
find_program(VCPI_PATCH_EXECUTABLE patch REQUIRED)
set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS "${vst3_patch}")
file(MAKE_DIRECTORY "${stage}/format_types" "${overlay}/format_types")
foreach(source IN LISTS vst3_sources)
    set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS "${processors}/${source}")
    # JUCE ships these files with CRLF; apply the LF patch to normalized copies.
    file(READ "${processors}/${source}" contents)
    file(WRITE "${stage}/${source}" "${contents}")
endforeach()
execute_process(
    COMMAND "${VCPI_PATCH_EXECUTABLE}" -f -F 0 -p1 -i "${vst3_patch}"
    WORKING_DIRECTORY "${stage}"
    RESULT_VARIABLE patch_result
    OUTPUT_VARIABLE patch_output
    ERROR_VARIABLE patch_error)
if(NOT patch_result STREQUAL "0")
    message(FATAL_ERROR "Cannot apply the vcpi JUCE VST3 patch:\n${patch_output}${patch_error}")
endif()
foreach(source IN LISTS vst3_sources)
    file(COPY_FILE "${stage}/${source}" "${overlay}/${source}" ONLY_IF_DIFFERENT)
endforeach()
file(REMOVE_RECURSE "${stage}")
