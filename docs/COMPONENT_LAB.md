# Windows-hosted component tests

The original baseline ran on 1 December 2026 with Zephyr v4.4.1, the Zephyr SDK 1.0.1 and QEMU 10.0.2 on Windows. The Zephyr SOEM results below use the same revisions. Both periodic profiles use instruction-counted TCG and a single virtual CPU. Control and Ethernet use separate guests with QEMU's normal virtual clock. All guests use fileless or file-backed virtual devices. The host-side fixtures bind to Windows loopback.

## Release timers, IRQ events and scheduling

Use the native [QEMU lab setup](QEMU_LAB.md#build-and-run) before running the commands in this report.

```powershell
$lab = if ($env:OPENRT64_LAB_DIR) { $env:OPENRT64_LAB_DIR } else { '.\build\lab' }
$py = Join-Path $lab 'venv\Scripts\python.exe'
& $py .\tools\qemu\run.py --clean --repeat 5
```

| Test | Observed result |
| --- | --- |
| 1 ms profile | 10,000 Hz Zephyr tick, 100 µs trace granularity. Across five boots, each 24-slot nominal run finished without misses. The 3.5 ms injected overrun produced one late completion and two skipped releases per boot. |
| 100 µs profile | 100,000 Hz Zephyr tick, 10 µs trace granularity. Across five boots, each 24-slot nominal run finished without misses. The 350 µs injected overrun produced one late completion and two skipped releases per boot. Later slots retained their original absolute deadlines. |
| Preemption and priority inheritance | The high-priority semaphore waiter preempted the low-priority producer. The mutex owner inherited priority 1 and returned to priority 5 after unlock. Both passed across both profiles. |
| IRQ and events | A Zephyr clock interrupt posted the second event bit. The waiting thread received the full mask of 3, consumed it, and observed no residual event. The callback verified ISR context. |
| Fixed memory | Four distinct, 64-byte-aligned 64-byte blocks were usable. The fifth nonblocking allocation returned `-ENOMEM`. A freed block was reused and all four were released. |
| Bounded mailbox | A four-slot static queue rejected the fifth message, preserved FIFO across wraparound and returned an empty result after drain. |
| Watchdog | A healthy heartbeat extended the deadline. With the low-priority worker busy, the timer interrupt woke the higher-priority supervisor before the worker finished. A late heartbeat was rejected and the fault notification could be consumed once. |

The watchdog is a Zephyr timer-based component for one vCPU. It can detect missing application progress while the system timer and interrupts continue to run. An independently clocked watchdog, physical outputs, and recovery after a CPU or interrupt-controller stall need board-specific support. The 100 µs profile establishes the release logic in the emulator. Its 10 µs trace granularity and the virtual clock do not establish sub-microsecond jitter or physical deadline limits. [Zephyr timers](https://docs.zephyrproject.org/latest/kernel/services/timing/timers.html) · [Zephyr fixed memory slabs](https://docs.zephyrproject.org/latest/kernel/memory_management/slabs.html)

A clean build passed all nine cases on five boots of each profile. A separate audit checked the absolute release grids and deadline classifications for all 480 records. Maximum observed nominal start delay was zero guest ticks at 1 ms and one guest tick at 100 µs. Nested Xen had misses at 1 ms. The [Xen test report](WINDOWS_HOSTED_LAB.md) gives those results.

## Windows diagnostics and C/C++ SDK

```powershell
& $py .\tools\qemu\run.py --target control
& $py .\tools\sdk\test_ring.py
```

The Windows client queries the clock tick rate and release counter over an isolated QEMU COM2 link. It received 10,000 ticks per second, observed the 1 ms release counter advance while it sent no messages, and successfully received a reply to a split request using the sequence value `0x01020304`. The guest dropped frames with an unsupported version or nonzero reserved bytes, returned an error for an unknown command or nonzero argument, and accepted the following valid request. The control loop never waits for Windows before starting or counting a release.

The C/C++ frame ABI is 16 bytes. It has four magic bytes `OR64`, version and opcode bytes, two zero reserved bytes, and little-endian 32-bit sequence and value fields. The C structs serve as API representations. The codec serializes each field explicitly. The release counter wraps at 32 bits. The current lab link uses fixed frame boundaries and needs a new connection after an insertion or deletion of bytes.

The C SDK ring uses a 256-byte, 64-byte-aligned region for one producer and one consumer. It has eight fixed-size slots, separate counters, lock-free acquire/release publication and bounded nonblocking calls. Zephyr tested full, empty, FIFO, wrap at `UINT32_MAX` and impossible counter distances. The Windows test uses MinGW GCC and G++ on `PATH` to build the C DLL and a C++17 caller. The C++ caller linked and round-tripped a message. Two Windows processes verified 10,000 ordered frames through a named file mapping, including full and empty handling.

The ring contract requires coherent memory and coordinated endpoint startup/reset. The tested Windows QEMU builds (10.0.2 and 11.1.0) advertised neither an IVSHMEM device nor a file-backed shareable memory object. A second experiment mapped the same ordinary workspace file in Windows and through WSL's `/mnt/c`. A byte written through the WSL mapping was visible in Windows after the Linux mapping closed, while a concurrent Windows load during the live Linux mapping still saw zero. That path fails the live-coherence requirement for this ring. Cross-VM sharing needs a proper hypervisor mapping, cacheability review, peer lifecycle protocol and Windows driver qualification. [Zephyr IVSHMEM](https://docs.zephyrproject.org/latest/services/virtualization/ivshmem.html) · [QEMU IVSHMEM device](https://www.qemu.org/docs/master/system/devices/ivshmem.html)

## Emulated Ethernet and upstream SOEM

```powershell
& $py .\tools\qemu\run.py --target ethernet
```

Zephyr's e1000 driver sent raw EtherType `0x88a4` Ethernet frames through a QEMU emulated NIC. The Windows fixture verified a broadcast read of the two-byte EtherCAT AL status at `0x0130` and supplied a unicast synthetic response with status 2 and working counter 1. An unchanged broadcast-destination response timed out in the initial test. The e1000 driver enables multicast promiscuity but leaves broadcast acceptance disabled. The fixture therefore addresses the returning frame to the guest's unicast MAC. A second transaction received a stale response with the first transaction's index and correctly timed out. The requested timeout was 80 ms. The recorded elapsed time was 90 ms in the guest. This test covers raw transmission, reception and timeout through an emulated driver. Physical Ethernet, full EtherCAT discovery, PDO, distributed clocks and cable-loss behavior remain open. [Zephyr packet sockets](https://docs.zephyrproject.org/latest/samples/net/sockets/packet/README.html) · [Zephyr e1000 driver](https://github.com/zephyrproject-rtos/zephyr/blob/v4.4.1/drivers/ethernet/eth_e1000.c)

The upstream SOEM v2.0.0 Linux port was built at commit `304d1c05eab77dc0d426f1a5cf09c8cc7dc03713` inside the lab's disposable WSL2 distribution. The probe called `ecx_init`, `ecx_BRD` and `ecx_close` against a virtual Ethernet pair in a fresh Linux network namespace. In three runs it returned working counter 1, status `0x0002`, and `EC_NOFRAME` when replies were withheld. [SOEM v2.0.0 terms](https://github.com/OpenEtherCATsociety/SOEM/releases/tag/v2.0.0) · [SOEM source at the tested revision](https://github.com/OpenEtherCATsociety/SOEM/tree/304d1c05eab77dc0d426f1a5cf09c8cc7dc03713)

To reproduce the SOEM test, install `build-base`, `cmake`, `ninja`, `python3` and `iproute2` inside `OpenRT64-Lab`. From the Windows repo root, place the pinned SOEM checkout at `build/lab/soem-v2.0.0`. Run the following using the disposable lab distribution.

```powershell
wsl.exe -d OpenRT64-Lab --exec /bin/sh -c 'cmake -S tools/soem -B build/lab/soem-probe -G Ninja -DSOEM_SOURCE_DIR="$PWD/build/lab/soem-v2.0.0" -DSOEM_BUILD_SAMPLES=OFF && cmake --build build/lab/soem-probe && unshare -n python3 tools/soem/run.py build/lab/soem-probe/soem-probe'
```

Logs under `build/lab/logs` include `periodic-*.log`, `periodic-fast-*.log`, `trace-audit.log`, `control.log`, `sdk-ring.log`, `wsl-shared-mapping.log`, `raw-ethernet.log` and `soem-test.log`.

## Zephyr SOEM loopback

```powershell
& $py .\tools\qemu\run.py --target soem --clean --repeat 5
```

The opt-in guest compiles `ec_base.c` and `ec_main.c` from the pinned SOEM v2.0.0 checkout and calls `ecx_init`, `ecx_BRD` and `ecx_close`. The runner fetches the tag on first use and checks that `HEAD` matches the Linux fixture's revision. The lab port opens one Zephyr packet socket on the default e1000 interface and allows one synchronous read at a time. It uses a fixed mailbox mutex allocation, a 10,000 Hz guest tick and a socket poll with an overall deadline. The Windows peer stays on loopback and sends unicast replies to the e1000 guest. [SOEM release](https://github.com/OpenEtherCATsociety/SOEM/releases/tag/v2.0.0) · [Zephyr packet sockets](https://docs.zephyrproject.org/latest/samples/net/sockets/packet/README.html)

The test exercises a valid AL-status read, a silent peer, rejection of an old-index reply and an active-index reply with an invalid length, and a valid read after both timeouts. The guest counts both rejected frames and checks that timeouts preserve the caller's status buffer. Frame indices wrap after 16 requests. An identical delayed response can match a new request after index reuse. Discovery, PDO, distributed clocks, redundant links, physical latency, the Realtek NIC and physical slaves remain open.

The first QEMU run timed out on all four reads even though the Windows peer saw the requests. The emulated e1000 holds incoming packets for one virtual second after its receive control is written. The guest now waits 1.1 seconds before starting the probes. Transaction timing starts after that wait. [QEMU v10.0.2 e1000 implementation](https://github.com/qemu/qemu/blob/v10.0.2/hw/net/e1000.c#L392)

On 2 December 2026 a clean build passed five consecutive QEMU boots on Windows 11 build 26200 with an Intel Core i7-13650HX. Each guest emitted `OPENRT64 SOEM PASS` and returned QEMU debug-exit status 65.

| Case | Result across five boots | Elapsed guest time |
| --- | --- | --- |
| Valid reply | Working counter 1 and AL status `0x0002` | 6.1–7.1 ms |
| Silent peer | `EC_NOFRAME` after the 80 ms timeout. Status buffer still held `0x5a5a`. | 80.4–81.7 ms |
| Stale and malformed replies | Guest received and rejected both frames. The read returned `EC_NOFRAME` and preserved `0x5a5a`. | 80.4–82.7 ms |
| Recovery | Working counter 2 and AL status `0x0004` | 0.3 ms |

The same workstation passed the stock QEMU sample, five boots each of the 1 ms and 100 µs periodic profiles, COM2 control and raw Ethernet. The Windows SDK test also passed the C++17 round trip and 10,000 ordered frames between processes. The lab used `D:\OpenRT64-QEMU-Lab` because the default path contained spaces. Its `logs` directory contains `soem-zephyr-build.log`, `soem-zephyr-01.log` through `soem-zephyr-05.log`, `soem-e1000-startup-failure.log`, `windows-components-current.log` and `sdk-ring-current.log`.

The lab links SOEM under its GPLv3 option and keeps the dependency outside the original OpenRT64 source. Before distributing the linked firmware, review the corresponding source and notice requirements for the entire build. [Pinned SOEM licence](https://github.com/OpenEtherCATsociety/SOEM/blob/304d1c05eab77dc0d426f1a5cf09c8cc7dc03713/LICENSE.md)
