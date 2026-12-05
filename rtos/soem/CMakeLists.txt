# SPDX-License-Identifier: MIT
cmake_minimum_required(VERSION 3.20.0)
find_package(Zephyr REQUIRED HINTS $ENV{ZEPHYR_BASE})
project(openrt64_soem)

if(NOT EXISTS "${SOEM_SOURCE_DIR}/include/soem/ec_options.h.in")
  message(FATAL_ERROR "Pass -DSOEM_SOURCE_DIR pointing to the pinned SOEM v2.0.0 checkout")
endif()

# Mirror the pinned release's defaults for the SOEM core.
# SOEM's own CMake selects a platform file and has no Zephyr platform yet.
set(EC_BUFSIZE EC_MAXECATFRAME)
set(EC_MAXBUF 16)
set(EC_MAXEEPBITMAP 128)
set(EC_MAXEEPBUF "EC_MAXEEPBITMAP << 5")
set(EC_LOGGROUPOFFSET 16)
set(EC_MAXELIST 64)
set(EC_MAXNAME 40)
set(EC_MAXSLAVE 200)
set(EC_MAXGROUP 2)
set(EC_MAXIOSEGMENTS 64)
set(EC_MAXMBX 1486)
set(EC_MBXPOOLSIZE 32)
set(EC_MAXEEPDO 0x200)
set(EC_MAXSM 8)
set(EC_MAXFMMU 4)
set(EC_MAXLEN_ADAPTERNAME 128)
set(EC_MAX_MAPT 1)
set(EC_MAXODLIST 1024)
set(EC_MAXOELIST 256)
set(EC_SOE_MAXNAME 60)
set(EC_SOE_MAXMAPPING 64)
set(EC_TIMEOUTRET 2000)
set(EC_TIMEOUTRET3 "EC_TIMEOUTRET * 3")
set(EC_TIMEOUTSAFE 20000)
set(EC_TIMEOUTEEP 20000)
set(EC_TIMEOUTTXM 20000)
set(EC_TIMEOUTRXM 700000)
set(EC_TIMEOUTSTATE 2000000)
set(EC_DEFAULTRETRIES 3)
set(EC_PRIMARY_MAC_ARRAY "{0x0101, 0x0101, 0x0101}")
set(EC_SECONDARY_MAC_ARRAY "{0x0404, 0x0404, 0x0404}")
configure_file("${SOEM_SOURCE_DIR}/include/soem/ec_options.h.in"
               "${CMAKE_CURRENT_BINARY_DIR}/include/soem/ec_options.h" @ONLY)

target_include_directories(app PRIVATE src)
target_include_directories(app SYSTEM PRIVATE
  "${CMAKE_CURRENT_BINARY_DIR}/include"
  "${SOEM_SOURCE_DIR}/include"
  "${SOEM_SOURCE_DIR}/osal"
)
target_sources(app PRIVATE src/main.c src/nicdrv.c src/osal.c)
option(OPENRT64_SOEM_TIMING "Run scheduled PDO timing measurements" OFF)
option(OPENRT64_SOEM_SPIN_RELEASE "Use HPET busy wait for scheduled PDO releases" ON)
option(OPENRT64_SOEM_WARMUP "Qualify zero-output PDOs before each measured phase" OFF)
set(OPENRT64_SOEM_PERIOD_US 1000 CACHE STRING "Scheduled PDO period in microseconds")
target_compile_definitions(app PRIVATE
  OPENRT64_SOEM_TIMING=$<BOOL:${OPENRT64_SOEM_TIMING}>
  OPENRT64_SOEM_SPIN_RELEASE=$<BOOL:${OPENRT64_SOEM_SPIN_RELEASE}>
  OPENRT64_SOEM_WARMUP=$<BOOL:${OPENRT64_SOEM_WARMUP}>
  OPENRT64_SOEM_PERIOD_US=${OPENRT64_SOEM_PERIOD_US}
)
target_compile_options(app PRIVATE -Wall -Wextra -Werror)

# Compile the upstream core separately so application warning flags stay local.
add_library(soem_core STATIC
  "${SOEM_SOURCE_DIR}/src/ec_base.c"
  "${SOEM_SOURCE_DIR}/src/ec_coe.c"
  "${SOEM_SOURCE_DIR}/src/ec_config.c"
  "${SOEM_SOURCE_DIR}/src/ec_main.c"
  "${SOEM_SOURCE_DIR}/src/ec_soe.c"
)
target_include_directories(soem_core PRIVATE src "${CMAKE_CURRENT_BINARY_DIR}/include"
  "${SOEM_SOURCE_DIR}/include" "${SOEM_SOURCE_DIR}/osal")
target_link_libraries(soem_core PRIVATE zephyr_interface)
target_link_libraries(app PRIVATE soem_core)
