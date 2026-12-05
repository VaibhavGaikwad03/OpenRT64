# SPDX-License-Identifier: MIT
function(add_tx_trace_source target relative_source)
  set(original "${ZEPHYR_BASE}/${relative_source}")
  get_filename_component(source_parent "${original}" DIRECTORY)
  get_filename_component(filename "${original}" NAME)
  set(trace_dir "${CMAKE_CURRENT_BINARY_DIR}/tx-trace")
  set(instrument "${CMAKE_CURRENT_FUNCTION_LIST_DIR}/instrument_tx.py")
  set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS "${original}" "${instrument}")

  file(MAKE_DIRECTORY "${trace_dir}")
  execute_process(
    COMMAND "${Python3_EXECUTABLE}" "${instrument}" "${original}" "${trace_dir}/${filename}" ${ARGN}
    COMMAND_ERROR_IS_FATAL ANY
  )

  # Replace the target's source with the generated copy in this build only.
  get_target_property(target_sources ${target} SOURCES)
  get_target_property(target_dir ${target} SOURCE_DIR)
  foreach(source IN LISTS target_sources)
    cmake_path(ABSOLUTE_PATH source BASE_DIRECTORY "${target_dir}" NORMALIZE OUTPUT_VARIABLE absolute)
    if(absolute STREQUAL original)
      list(REMOVE_ITEM target_sources "${source}")
      set_property(TARGET ${target} PROPERTY SOURCES "${target_sources}")
      target_sources(${target} PRIVATE "${trace_dir}/${filename}")
      target_include_directories(${target} PRIVATE "${source_parent}" "${CMAKE_CURRENT_SOURCE_DIR}/src")
      return()
    endif()
  endforeach()
  message(FATAL_ERROR "Cannot find ${original} in ${target}: ${target_sources}")
endfunction()
