# SPDX-License-Identifier: MIT
cmake_minimum_required(VERSION 3.28)
project(openrt64_soem_probe LANGUAGES C)

if(NOT CMAKE_SYSTEM_NAME STREQUAL "Linux" OR NOT IS_DIRECTORY "${SOEM_SOURCE_DIR}")
  message(FATAL_ERROR "Use Linux and pass -DSOEM_SOURCE_DIR=/path/to/SOEM-v2.0.0")
endif()

add_subdirectory("${SOEM_SOURCE_DIR}" vendor)
add_executable(soem-probe probe.c)
target_link_libraries(soem-probe PRIVATE soem)
target_compile_options(soem-probe PRIVATE -Wall -Wextra -Werror)
