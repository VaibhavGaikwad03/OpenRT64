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
option(OPENRT64_SOEM_TX_TRACE "Trace e1000 transmit stages in the QEMU timing guest" OFF)
option(OPENRT64_SOEM_TX_TSC "Use the x86 timestamp counter for transmit checkpoints" OFF)
option(OPENRT64_SOEM_TX_SOCKET "Trace packet allocation and copy before e1000 transmit" OFF)
option(OPENRT64_SOEM_TX_NO_WAIT "Use fail-fast allocation for nonblocking raw packet sends" OFF)
option(OPENRT64_SOEM_TX_POOL_TEST "Exhaust the transmit pools in the QEMU timing guest" OFF)
option(OPENRT64_SOEM_RX_TRACE "Trace e1000 receive stages in the QEMU timing guest" OFF)
option(OPENRT64_SOEM_WIRE_TRACE "Record scheduled PDOs at the guest receive descriptor" OFF)
option(OPENRT64_SOEM_RX_PATH_TRACE "Follow each scheduled PDO through the guest receive path" OFF)
option(OPENRT64_SOEM_RX_POLL_TRACE "Record the SOEM receive wait and socket polling window" OFF)
set(OPENRT64_SOEM_PERIOD_US 1000 CACHE STRING "Scheduled PDO period in microseconds")
if(OPENRT64_SOEM_TX_TSC AND NOT OPENRT64_SOEM_TX_TRACE)
  message(FATAL_ERROR "TSC checkpoints require the e1000 transmit trace")
endif()
if(OPENRT64_SOEM_TX_SOCKET AND (NOT OPENRT64_SOEM_TX_TSC OR NOT CONFIG_NET_SOCKETS_PACKET))
  message(FATAL_ERROR "Socket transmit checkpoints require TSC tracing and AF_PACKET")
endif()
if((OPENRT64_SOEM_TX_NO_WAIT OR OPENRT64_SOEM_TX_POOL_TEST) AND
   (NOT CONFIG_BOARD_QEMU_X86_64 OR NOT CONFIG_NET_SOCKETS_PACKET))
  message(FATAL_ERROR "Transmit allocation tests require the QEMU AF_PACKET guest")
endif()
if(OPENRT64_SOEM_TX_POOL_TEST AND NOT OPENRT64_SOEM_TIMING)
  message(FATAL_ERROR "Transmit pool exhaustion requires the SOEM timing guest")
endif()
if(OPENRT64_SOEM_RX_TRACE AND (NOT OPENRT64_SOEM_TX_TSC OR NOT CONFIG_NET_SOCKETS_PACKET OR
   NOT CONFIG_NET_PKT_CONTROL_BLOCK OR CONFIG_NET_PKT_CONTROL_BLOCK_SIZE LESS 40 OR
   NOT CONFIG_NET_TC_RX_COUNT EQUAL 1 OR CONFIG_NET_TC_RX_SKIP_FOR_HIGH_PRIO))
  message(FATAL_ERROR "Receive tracing requires TSC, AF_PACKET, one RX worker and a 40-byte packet control block")
endif()
if(OPENRT64_SOEM_WIRE_TRACE AND NOT OPENRT64_SOEM_RX_TRACE)
  message(FATAL_ERROR "Wire tracing requires e1000 receive tracing")
endif()
if(OPENRT64_SOEM_RX_PATH_TRACE AND (NOT OPENRT64_SOEM_WIRE_TRACE OR
   CONFIG_NET_PKT_CONTROL_BLOCK_SIZE LESS 48))
  message(FATAL_ERROR "Receive-path tracing requires wire tracing and a 48-byte packet control block")
endif()
if(OPENRT64_SOEM_RX_POLL_TRACE AND (NOT OPENRT64_SOEM_TIMING OR NOT OPENRT64_SOEM_RX_PATH_TRACE))
  message(FATAL_ERROR "Receive-poll tracing requires timing and receive-path tracing")
endif()
target_compile_definitions(app PRIVATE
  OPENRT64_SOEM_TIMING=$<BOOL:${OPENRT64_SOEM_TIMING}>
  OPENRT64_SOEM_SPIN_RELEASE=$<BOOL:${OPENRT64_SOEM_SPIN_RELEASE}>
  OPENRT64_SOEM_WARMUP=$<BOOL:${OPENRT64_SOEM_WARMUP}>
  OPENRT64_SOEM_TX_TRACE=$<BOOL:${OPENRT64_SOEM_TX_TRACE}>
  OPENRT64_SOEM_TX_TSC=$<BOOL:${OPENRT64_SOEM_TX_TSC}>
  OPENRT64_SOEM_TX_SOCKET=$<BOOL:${OPENRT64_SOEM_TX_SOCKET}>
  OPENRT64_SOEM_TX_NO_WAIT=$<BOOL:${OPENRT64_SOEM_TX_NO_WAIT}>
  OPENRT64_SOEM_TX_POOL_TEST=$<BOOL:${OPENRT64_SOEM_TX_POOL_TEST}>
  OPENRT64_SOEM_RX_TRACE=$<BOOL:${OPENRT64_SOEM_RX_TRACE}>
  OPENRT64_SOEM_WIRE_TRACE=$<BOOL:${OPENRT64_SOEM_WIRE_TRACE}>
  OPENRT64_SOEM_RX_PATH_TRACE=$<BOOL:${OPENRT64_SOEM_RX_PATH_TRACE}>
  OPENRT64_SOEM_RX_POLL_TRACE=$<BOOL:${OPENRT64_SOEM_RX_POLL_TRACE}>
  OPENRT64_SOEM_PERIOD_US=${OPENRT64_SOEM_PERIOD_US}
)
target_compile_options(app PRIVATE -Wall -Wextra -Werror)

if(OPENRT64_SOEM_TX_TRACE OR OPENRT64_SOEM_TX_NO_WAIT)
  include(cmake/tx_trace.cmake)
endif()
if(OPENRT64_SOEM_TX_TRACE)
  if(NOT OPENRT64_SOEM_TIMING OR NOT CONFIG_BOARD_QEMU_X86_64 OR
     NOT CONFIG_ETH_E1000 OR CONFIG_SMP OR NOT CONFIG_NET_TC_TX_COUNT EQUAL 0)
    message(FATAL_ERROR "e1000 transmit tracing requires the single-CPU QEMU SOEM timing guest with inline TX")
  endif()
  if(OPENRT64_SOEM_RX_TRACE)
    target_compile_definitions(drivers__ethernet PRIVATE OPENRT64_SOEM_TX_TSC=1)
    set(driver_trace_options --rx-trace)
    if(OPENRT64_SOEM_WIRE_TRACE)
      list(APPEND driver_trace_options --wire-trace)
    endif()
    set(rx_trace_options --rx-trace)
    if(OPENRT64_SOEM_RX_PATH_TRACE)
      list(APPEND driver_trace_options --rx-path-trace)
      list(APPEND rx_trace_options --rx-path-trace)
      add_tx_trace_source(subsys__net__ip subsys/net/ip/connection.c --rx-path-trace)
      foreach(target drivers__ethernet subsys__net__ip subsys__net)
        target_compile_definitions(${target} PRIVATE OPENRT64_SOEM_RX_PATH_TRACE=1)
      endforeach()
    endif()
    add_tx_trace_source(drivers__ethernet drivers/ethernet/eth_e1000.c ${driver_trace_options})
    add_tx_trace_source(subsys__net__ip subsys/net/ip/net_core.c ${rx_trace_options})
    add_tx_trace_source(subsys__net subsys/net/lib/sockets/sockets_packet.c ${rx_trace_options})
  else()
    add_tx_trace_source(drivers__ethernet drivers/ethernet/eth_e1000.c)
  endif()
endif()
if(OPENRT64_SOEM_TX_SOCKET OR OPENRT64_SOEM_TX_NO_WAIT)
  set(context_options)
  if(OPENRT64_SOEM_TX_SOCKET)
    list(APPEND context_options --socket-trace)
  endif()
  if(OPENRT64_SOEM_TX_NO_WAIT)
    list(APPEND context_options --no-wait)
  endif()
  add_tx_trace_source(subsys__net__ip subsys/net/ip/net_context.c ${context_options})
endif()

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
target_compile_definitions(soem_core PRIVATE
  OPENRT64_SOEM_TX_TRACE=$<BOOL:${OPENRT64_SOEM_TX_TRACE}>
  OPENRT64_SOEM_TX_TSC=$<BOOL:${OPENRT64_SOEM_TX_TSC}>
  OPENRT64_SOEM_TX_SOCKET=$<BOOL:${OPENRT64_SOEM_TX_SOCKET}>
  OPENRT64_SOEM_TX_POOL_TEST=$<BOOL:${OPENRT64_SOEM_TX_POOL_TEST}>
  OPENRT64_SOEM_RX_TRACE=$<BOOL:${OPENRT64_SOEM_RX_TRACE}>
  OPENRT64_SOEM_RX_PATH_TRACE=$<BOOL:${OPENRT64_SOEM_RX_PATH_TRACE}>
  OPENRT64_SOEM_RX_POLL_TRACE=$<BOOL:${OPENRT64_SOEM_RX_POLL_TRACE}>
)
target_link_libraries(soem_core PRIVATE zephyr_interface)
target_link_libraries(app PRIVATE soem_core)
