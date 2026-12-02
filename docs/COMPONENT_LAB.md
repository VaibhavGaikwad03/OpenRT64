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

The opt-in guest compiles `ec_base.c`, `ec_config.c` and `ec_main.c` from the pinned SOEM v2.0.0 checkout. It also links the CoE and SoE routines that SOEM's PDO mapper references. The runner fetches the tag on first use and checks that `HEAD` matches the Linux fixture's revision. The lab port opens one Zephyr packet socket on the default e1000 interface and waits for each request before sending the next. It uses static mutex allocation for the mailbox pool and group queues, a 10,000 Hz guest tick and socket polling with an overall deadline. The Windows peer stays on loopback and sends unicast replies to the e1000 guest. [SOEM release](https://github.com/OpenEtherCATsociety/SOEM/releases/tag/v2.0.0) · [Zephyr packet sockets](https://docs.zephyrproject.org/latest/samples/net/sockets/packet/README.html)

The AL-status checks exercise a valid read, a silent peer, rejection of an old-index reply and an active-index reply with an invalid length, and a valid read after both timeouts. The guest counts both rejected frames and checks that timeouts preserve the caller's status buffer.

The first QEMU run timed out on all four reads even though the Windows peer saw the requests. The emulated e1000 holds incoming packets for one virtual second after its receive control is written. The guest now waits 1.1 seconds before starting the probes. Transaction timing starts after that wait. [QEMU v10.0.2 e1000 implementation](https://github.com/qemu/qemu/blob/v10.0.2/hw/net/e1000.c#L392)

On 2 December 2026 a clean build passed five consecutive QEMU boots on Windows 11 build 26200 with an Intel Core i7-13650HX. Each guest emitted `OPENRT64 SOEM PASS` and returned QEMU debug-exit status 65.

| Case | Result across five boots | Elapsed guest time |
| --- | --- | --- |
| Valid reply | Working counter 1 and AL status `0x0002` | 6.1–7.1 ms |
| Silent peer | `EC_NOFRAME` after the 80 ms timeout. Status buffer still held `0x5a5a`. | 80.4–81.7 ms |
| Stale and malformed replies | Guest received and rejected both frames. The read returned `EC_NOFRAME` and preserved `0x5a5a`. | 80.4–82.7 ms |
| Recovery | Working counter 2 and AL status `0x0004` | 0.3 ms |

The same workstation passed the stock QEMU sample, five boots each of the 1 ms and 100 µs periodic profiles, COM2 control and raw Ethernet. The Windows SDK test also passed the C++17 round trip and 10,000 ordered frames between processes. The lab used `D:\OpenRT64-QEMU-Lab` because the default path contained spaces. Its `logs` directory contains the original aggregate `soem-zephyr-build.log`, `soem-e1000-startup-failure.log`, `windows-components-current.log` and `sdk-ring-current.log`.

### Synthetic slave discovery

The same command runs the discovery cases after the AL-status checks. The peer emulates one mailbox-free slave with a configured station register, EEPROM ownership, an EEPROM busy response, a fixed synthetic identity, and INIT and PRE-OP state registers. SOEM's `ecx_config_init` scans the link, assigns a station address, reads the identity and requests PRE-OP. The guest checks the INIT status recorded by SOEM and confirms PRE-OP with a separate state read. The fixture stops replying for a second full scan. The guest checks that SOEM clears the previous count, station address, state and identity. [Pinned SOEM discovery implementation](https://github.com/OpenEtherCATsociety/SOEM/blob/304d1c05eab77dc0d426f1a5cf09c8cc7dc03713/src/ec_config.c) · [EtherCAT state transitions](https://www.ethercat.org/download/documents/ETG2200_V3i2i0_G_R_SlaveImplementationGuide.pdf)

The peer also sends an earlier reply carrying the active index, command and payload length but a different register. The receive path checks the register offset and configured station address when applicable. Auto-increment and broadcast position fields may change as a frame passes through the slave. Indices still wrap after 16 requests, so an identical delayed reply can match a new request after reuse. [EtherCAT addressing](https://infosys.beckhoff.com/content/1033/tc3_io_intro/1257993099.html)

An initial five-boot run failed its fifth boot because the test expected exactly one total rejection and observed ten, even though discovery and the silent rescan succeeded. The test now requires a reply rejected specifically for its register after the other fields match. It still logs total rejections for diagnosis. The initial run is saved as `soem-discovery-rejection-failure.log`.

On 2 December 2026, a clean build and ten consecutive QEMU boots passed on the same workstation. Every boot discovered one slave at station `0x1001` with working counter 1. The SII returned vendor `0x00005264`, product `0x00000064`, revision `0x00010002` and serial `0x12345678`. The guest observed INIT `0x01`, then PRE-OP `0x02` with AL status code zero. Each boot rejected the earlier `0x0103` reply during the `0x0500` request at reused index 5. The silent rescan returned `EC_NOFRAME` with zero slaves. The standalone raw Ethernet test also passed. Evidence is in `soem-discovery-validation.log`, `soem-discovery/soem-zephyr-01.log` through `soem-discovery/soem-zephyr-10.log` and `raw-ethernet-discovery-regression.log` under the lab's `logs` directory.

### Synthetic PDO exchange

The fixture now serves fixed RxPDO, TxPDO and SyncManager categories in its SII EEPROM. SOEM's `ecx_config_map_group` programs two SyncManagers and two FMMUs. The fixture checks those register writes before accepting SAFE-OP, and the guest verifies one output byte and one input byte in one logical read/write (LRW) segment. The guest confirms SAFE-OP, sends a zero output to prime process data, requests OP and confirms OP. The peer derives its input byte from the applied output using XOR with `0xa5`. [Pinned SOEM mapping code](https://github.com/OpenEtherCATsociety/SOEM/blob/304d1c05eab77dc0d426f1a5cf09c8cc7dc03713/src/ec_config.c) · [Pinned SOEM process-data example](https://github.com/OpenEtherCATsociety/SOEM/blob/304d1c05eab77dc0d426f1a5cf09c8cc7dc03713/samples/ec_sample/ec_sample.c)

| OP cycle | Working counter | Raw input | Application sample |
| --- | ---: | --- | --- |
| Output `0x12` | 3 | `0xb7` | `0xb7`, fresh |
| Output `0x27`, reply withheld | `EC_NOFRAME` | `0xb7` | `0xb7`, stale |
| Output `0x36`, deliberately low working counter | 2 | `0xe1` | `0xb7`, stale |
| Output `0x48`, valid reply after two mismatched replies | 3 | `0xed` | `0xed`, fresh |

The fixture delivers the late answer from the lost cycle and a reply with the current index but a wrong logical address before the valid recovery reply. The guest then verifies 24 more OP cycles, passing through the 16-index wrap, and repeats the silent discovery check. The initial mapping build failed to link because the additional upstream code references `osal_current_time` for error timestamps. The Zephyr port now timestamps those diagnostics with guest uptime. The failed build is recorded in `soem-pdo-probe.log`.

On 3 December 2026, a clean build passed ten consecutive QEMU boots with 29 PDO attempts per boot, including all 24 repeated OP cycles on every boot. The 80 ms lost-reply check took 80.4–89.9 ms of guest time. The standalone raw Ethernet test also passed. Evidence is in `soem-pdo-validation.log`, `soem-pdo/soem-zephyr-01.log` through `soem-pdo/soem-zephyr-10.log` and `raw-ethernet-pdo-regression.log` under the lab's `logs` directory.

### Sustained PDO loss and SAFE-OP recovery

The guest inhibits application PDO output after three consecutive invalid cycles and sets its local output byte to zero. The fixture checks whether the slave applied an output independently of whether the master received a reply.

| Fault injected | Slave behavior | Guest behavior |
| --- | --- | --- |
| Output PDOs blocked before reaching the slave | The modeled SyncManager watchdog trips on the second blocked opportunity and drives the synthetic output to zero. AL status is `0x0014` with watchdog code `0x001b`. | Reads the status after the third timeout, acknowledges the watchdog error and confirms clean SAFE-OP. |
| Only the PDO replies withheld | The slave remains in OP and applies all three output bytes while the replies are missing. | Requests SAFE-OP after the third timeout. The fixture checks that the transition drives the output to zero. |
| PDO replies withheld and both SAFE-OP primes return WKC 2 | The fixture verifies zero output in SAFE-OP and expects the silent rescan next. | Stays inhibited with the last application input marked stale. |

In the two recovery cases, the first zero-output prime returns WKC 2 and the second returns WKC 3. The guest confirms OP, completes one zero-output cycle in OP and then resumes application commands. The application sample stays stale until the first successful application exchange in OP. [EtherCAT state-machine sequence](https://www.ethercat.org/download/documents/EtherCAT_Device_Protocol_Poster.pdf) · [Pinned SOEM watchdog status code](https://github.com/OpenEtherCATsociety/SOEM/blob/304d1c05eab77dc0d426f1a5cf09c8cc7dc03713/src/ec_print.c#L116)

On 3 December 2026, `--target soem --clean --repeat 10` passed all ten boots and all 30 outage cases. Each boot also passed the earlier PDO tests and the final silent rescan. The standalone raw Ethernet regression passed. The lab's `logs` directory contains `soem-pdo-outage-validation.log`, `soem-zephyr-01.log` through `soem-zephyr-10.log` and `raw-ethernet-outage-regression.log`.

The fixture uses blocked PDO opportunities as a deterministic watchdog trigger. The guest executes back-to-back exchanges with an 80 ms timeout in the outage tests. Physical watchdog duration, safe output levels, cable loss, scheduled 1 ms PDO timing, mailbox protocols, distributed clocks, redundant links, the Realtek NIC and physical slaves remain open. Matching headers after index reuse still allow indistinguishable stale replies.

The lab links SOEM under its GPLv3 option and keeps the dependency outside the original OpenRT64 source. Before distributing the linked firmware, review the corresponding source and notice requirements for the entire build. [Pinned SOEM licence](https://github.com/OpenEtherCATsociety/SOEM/blob/304d1c05eab77dc0d426f1a5cf09c8cc7dc03713/LICENSE.md)
