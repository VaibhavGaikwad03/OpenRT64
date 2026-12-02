# SPDX-License-Identifier: MIT
cmake_minimum_required(VERSION 3.20.0)
find_package(Zephyr REQUIRED HINTS $ENV{ZEPHYR_BASE})
project(openrt64_control)

target_sources(app PRIVATE src/main.c ../../sdk/src/wire.c)
target_include_directories(app PRIVATE ../../sdk/include)
target_compile_options(app PRIVATE -Wall -Wextra -Werror)
