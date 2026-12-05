# SPDX-License-Identifier: MIT
set(driver_dir "${ZEPHYR_BASE}/drivers/ethernet")
set(driver "${driver_dir}/eth_e1000.c")
set(trace_dir "${CMAKE_CURRENT_BINARY_DIR}/e1000-tx-trace")
set(instrument "${CMAKE_CURRENT_LIST_DIR}/instrument_e1000.py")
set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS "${driver}" "${instrument}")

# Replace only this target's copy of the driver, keeping the Zephyr checkout intact.
file(MAKE_DIRECTORY "${trace_dir}")
execute_process(
  COMMAND "${Python3_EXECUTABLE}" "${instrument}" "${driver}" "${trace_dir}/eth_e1000.c"
  COMMAND_ERROR_IS_FATAL ANY
)
get_target_property(driver_sources drivers__ethernet SOURCES)
get_target_property(driver_source_dir drivers__ethernet SOURCE_DIR)
set(found_driver OFF)
foreach(source IN LISTS driver_sources)
  cmake_path(ABSOLUTE_PATH source BASE_DIRECTORY "${driver_source_dir}" NORMALIZE OUTPUT_VARIABLE absolute)
  if(absolute STREQUAL driver)
    list(REMOVE_ITEM driver_sources "${source}")
    set(found_driver ON)
    break()
  endif()
endforeach()
if(NOT found_driver)
  message(FATAL_ERROR "Cannot find ${driver} in Zephyr's Ethernet target sources: ${driver_sources}")
endif()
set_property(TARGET drivers__ethernet PROPERTY SOURCES "${driver_sources}")
target_sources(drivers__ethernet PRIVATE "${trace_dir}/eth_e1000.c")
target_include_directories(drivers__ethernet PRIVATE "${driver_dir}" "${CMAKE_CURRENT_SOURCE_DIR}/src")
