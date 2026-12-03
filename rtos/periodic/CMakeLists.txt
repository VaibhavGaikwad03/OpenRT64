# SPDX-License-Identifier: MIT
cmake_minimum_required(VERSION 3.20.0)
find_package(Zephyr REQUIRED HINTS $ENV{ZEPHYR_BASE})
project(openrt64_periodic)

if(NOT CONFIG_BOARD_QEMU_X86_64 OR CONFIG_QEMU_UEFI_BOOT)
  message(FATAL_ERROR "The OpenRT64 periodic lab requires the QEMU x86-64 multiboot target.")
endif()

target_sources(app PRIVATE src/main.c src/services_test.c ../src/watchdog.c
  ../../sdk/src/channel.c ../../sdk/src/ring.c ../../sdk/src/wire.c)
target_include_directories(app PRIVATE ../include ../../sdk/include)
target_compile_options(app PRIVATE -Wall -Wextra -Werror)
set(OPENRT64_PERIOD_US 1000 CACHE STRING "Periodic test release interval in microseconds")
target_compile_definitions(app PRIVATE OPENRT64_PERIOD_US=${OPENRT64_PERIOD_US})
