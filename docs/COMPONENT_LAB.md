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

### Offline periodic trace audit

The [periodic trace auditor](../tools/qemu/audit_periodic.py) uses each phase's first release and declared period to recompute the release grid. It checks record order and timestamps and recalculates early, skipped, and late slots before comparing the printed totals. A finish exactly at the deadline counts as complete. The nominal phase requires zero timing faults, and the injected fault phase requires one late completion at slot 4 and skips at slots 5 and 6. The QEMU runner now requires this audit in addition to the guest's normal pass markers and exit status.

On 14 December 2026 the audit replayed 480 slot records in ten archived logs, five boots at each profile. Every nominal phase completed its 24 slots and every fault phase showed the expected late completion and two skips. The largest nominal start error was zero recorded ticks at 1 ms and one tick at 100 µs. Their trace resolutions are 100 µs and 10 µs respectively. The evidence covers the recorded guest schedule. The physical jitter thresholds require higher-resolution target measurements.

Twelve malformed capture controls were rejected, including missing and duplicate rows, inconsistent counts, a drifted release grid, and a wrong completion label. Internally consistent early and late nominal captures reported timing failures. A completion exactly at the deadline passed. Eight offline runner cases exercised recorded output, including rejection of a swapped profile, a misleading pass marker, and an incorrect process exit. See `logs/dec14-periodic-audit-replay.txt` and `logs/dec14-periodic-audit-checks.txt` in the lab directory.

## Windows diagnostics and C/C++ SDK

```powershell
& $py .\tools\qemu\run.py --target control
& $py .\tools\sdk\test_ring.py
```

The Windows client queries the clock tick rate and release counter over an isolated QEMU COM2 link. It received 10,000 ticks per second, observed the 1 ms release counter advance while it sent no messages, and successfully received a reply to a split request using the sequence value `0x01020304`. The guest dropped frames with an unsupported version or nonzero reserved bytes, returned an error for an unknown command or nonzero argument, and accepted the following valid request. The control loop never waits for Windows before starting or counting a release.

The C/C++ frame ABI is 16 bytes. It has four magic bytes `OR64`, version and opcode bytes, two zero reserved bytes, and little-endian 32-bit sequence and value fields. The C structs serve as API representations. The codec serializes each field explicitly. The release counter wraps at 32 bits. The current lab link uses fixed frame boundaries and needs a new connection after an insertion or deletion of bytes.

The C SDK ring uses a 256-byte, 64-byte-aligned region for one producer and one consumer. It has eight fixed-size slots, separate counters, lock-free acquire/release publication and bounded nonblocking calls. Zephyr tested full, empty, FIFO, wrap at `UINT32_MAX` and impossible counter distances. The Windows test uses MinGW GCC and G++ on `PATH` to build the C DLL and a C++17 caller. The C++ caller linked and round-tripped a message. Two Windows processes verified 10,000 ordered frames through a named file mapping, including full and empty handling.

The ring contract requires coherent memory. The tested Windows QEMU builds (10.0.2 and 11.1.0) advertised neither an IVSHMEM device nor a file-backed shareable memory object. A second experiment mapped the same ordinary workspace file in Windows and through WSL's `/mnt/c`. A byte written through the WSL mapping was visible in Windows after the Linux mapping closed, while a concurrent Windows load during the live Linux mapping still saw zero. That path fails the live-coherence requirement for this ring. Cross-VM sharing needs a proper hypervisor mapping, cacheability review and Windows driver qualification. [Zephyr IVSHMEM](https://docs.zephyrproject.org/latest/services/virtualization/ivshmem.html) · [QEMU IVSHMEM device](https://www.qemu.org/docs/master/system/devices/ivshmem.html)

### Diagnostic telemetry configuration

COM2 and IVSHMEM share the same command handler. The three commands use the existing version 1 frame and sequence echo. The reply opcode is the request opcode with its response bit set. A well-formed request with an invalid value returns opcode `0xff` and value `1`.

| Opcode | Request value | Successful reply value |
| --- | --- | --- |
| `0x03` Get telemetry period | Zero | Current period in milliseconds |
| `0x04` Set telemetry period | Whole milliseconds from 10 through 1000 | Applied period in milliseconds |
| `0x05` Get telemetry count | Zero | Number of telemetry timer expirations, modulo 2³² |

The diagnostic telemetry timer starts at 100 ms on guest boot. A changed value schedules the next expiry one new period after dispatch and preserves the counter. Repeating the applied value preserves the current schedule. The fixed 1 ms release timer continues independently of these commands. An accepted setting stays with the running guest across client reconnect. A request already dispatched may apply even if its reply is lost during reconnect, so the client can read the current period before retrying. [Dispatch under backpressure](#telemetry-dispatch-under-backpressure)

Run `tools/qemu/run.py --target control` to exercise COM2. The [live IVSHMEM runner](QEMU_LAB.md#live-ivshmem-control-lab) tests the same commands after the existing restart cases. Inside a suitably configured guest, the native diagnostic peer also accepts `ivshmem-peer.exe --device telemetry`.

On 5 December 2026, three COM2 boots passed. They rejected four out-of-range values and a nonzero read argument, accepted both endpoints, and restored the default. During each 150 ms pause the 1000 ms setting produced zero samples while the release count advanced, and the 10 ms setting produced 15 samples. Three live Linux-to-Zephyr IVSHMEM runs verified readback across a client epoch change and reported 15–16 new samples per pause. The native Windows SDK regressions passed and the new device mode reached its missing-driver diagnostic control. The signed-driver path in a live Windows guest still needs qualification. See `logs/telemetry-com2.log`, `logs/telemetry-ivshmem.log` and `logs/telemetry-windows-sdk.log` under the lab directory.

#### Windows control console

On 14 December 2026 the [control console](QEMU_LAB.md#windows-to-zephyr-control-console) booted the Zephyr COM2 guest from Windows and accepted piped commands. It reported the 10,000 Hz guest tick rate and release count, read the initial 100 ms telemetry period, applied and read back 10 ms and 250 ms, applied 1000 ms, and read the telemetry sample counter. An independent boot restored the 100 ms default and closed at end of input. A scripted 1001 ms command failed before submission. The launcher rejected console mode for an unrelated guest target. The COM2 regression passed its existing framing, release progress and telemetry checks. The evidence is in `logs/dec14-control-*.txt` in the lab directory.

#### Telemetry dispatch under backpressure

The Zephyr IVSHMEM server holds at most one unexecuted request outside the eight request slots. It dispatches the held request once the reply ring has space and the epoch is current. If it observes a replacement epoch while the request is held, it drops that request and begins draining the old request ring. The server is the sole reply producer, so the available slot stays open through dispatch. An epoch change between the space check and reply publication can still invalidate a reply after a setting takes effect. A client with a missing reply can read back the current value after reconnecting.

The live test leaves eight replies unread, a telemetry write held by the server, and eight further requests queued. With the original implementation the held 1000 ms write took effect and the replacement client read an unexpected period. The test also drives ordinary flow control by freeing reply slots in the same epoch, then checking the ordered write acknowledgment and the following readback. See `logs/telemetry-backpressure-before-console.log` under the lab directory for the original failure.

On 5 December 2026 all three clean-build Linux-to-Zephyr QEMU iterations preserved the 100 ms default after client replacement discarded the held write. With the same epoch active and reply slots freed, each run applied a 10 ms write, returned the updated period in the following read, and delivered all 17 replies in order. The existing client and server restart cases also passed. The Windows local mapping fixture verified available space, full replies and rejection of an old epoch. The native COM2 control check and one QEMU boot per periodic profile also passed. See `logs/telemetry-backpressure-ivshmem-console.log`, `logs/telemetry-backpressure-sdk.log`, `logs/telemetry-backpressure-com2.log`, `logs/telemetry-backpressure-periodic.log` and `logs/telemetry-backpressure-fast.log` under the lab directory.

### Shared-memory channel restart

The SDK channel uses a 640-byte, 64-byte-aligned region with the existing request and reply rings and a separate epoch field for each endpoint. A replacement client requests a new epoch after the previous client stops accessing the mapping. The server discards at most one queued request per poll and acknowledges the epoch when the request ring is empty. An in-flight request can complete before acknowledgment. The server tags each dispatched request with its epoch and checks that epoch before publishing a reply. Once the client sees the acknowledgment, it discards previous replies before submitting new requests. Both operations report backpressure when their respective ring is full.

The protocol assumes a coherent mapping and a single trusted execution context per endpoint. On server startup, the server records the last acknowledged epoch in its existing cache line and clears its acknowledgment. The old client session returns `OPENRT64_CHANNEL_RECONNECT` on send and receive. The client must discard outstanding work and request a new epoch. A request without a reply may already have executed. The new server waits for a newer epoch before discarding old requests. A client epoch that was already waiting for acknowledgment can continue its handshake. Epoch exhaustion still requires a fresh mapping with both peers stopped. The Windows COM2 diagnostic uses the framed serial transport.

On 4 December 2026 the Windows named-mapping test replaced a Windows client process with eight queued requests, one unread reply and one in-flight request left in the previous epoch. The server discarded all eight queued requests and refused the in-flight reply. The replacement discarded the unread reply and observed 256 new exchanges in order. The C++17 smoke and the independent 10,000-frame ring test also passed. Run `tools/sdk/test_ring.py` as above. The captured host result is in `sdk-channel-restart.log` under the lab logs.

The Zephyr guest ran both endpoints against the same in-guest region. Five boots of each periodic profile passed all ten cases. The new case verified full request and reply rings, bounded discard, rejection of an old reply after acknowledgment, delivery of a fresh exchange and rejection of epoch wrap. Run the clean periodic builds as shown above. The combined run is in `channel-restart-qemu.log` under the lab logs.

The 5 December 2026 Windows SDK regression also tested connection before the first server start, repeated server startup before reconnect, bounded draining, and preservation of an unacknowledged new epoch across another startup. The old epoch could neither retrieve an unread reply nor publish an old pending reply. The host result is in `logs/ivshmem-server-restart-sdk.log` under the lab directory.

### Nonblocking SDK commands

Include `openrt64/command.h` and link `sdk/src/command.c` with the existing channel, ring and wire sources. The command API supports the clock rate, release count, telemetry period and telemetry count reads, and the telemetry period write. It validates requests before queueing and checks the sequence, opcode and value of the reply. The Windows diagnostic peer uses the same API.

Connect a client epoch, initialize an `openrt64_command` with `openrt64_command_init`, then call `openrt64_command_poll` from the client event loop. Use one active command per session and a distinct sequence for each command in that session. A poll tries one bounded channel operation. The application sets the polling schedule and can call `openrt64_command_stop` at its deadline. Inspect `reply_value` on confirmation. A pending send can wait for space. Once queued, the command waits for a matching acknowledgment without resending. After an unconfirmed outcome, open a new epoch and read back a setting before retrying a write.

On 14 December 2026 the native Windows C++17 DLL test passed request validation, a full request ring followed by submission, a single queued write, acknowledgment, cancellation before submission and invalidation after an epoch change. The Windows file-mapping regression passed the 10,000-frame ring run, the client and server restart cases, telemetry readback, rejected writes, missing or mismatched acknowledgments and expiry before submission. The Linux peer payload contains the new sources and passed shell syntax validation. Its guest run remains pending. See `logs/dec14-native-sdk-commands.txt` under the lab directory.

#### Native Windows command soak under CPU load

Run the soak with Windows PowerShell, native Python 3 and x64 MinGW-w64 GCC on PATH.

```powershell
python .\tools\sdk\soak_commands.py --seconds 30 --workers 0
python .\tools\sdk\soak_commands.py --seconds 90 --workers 6
```

The client and a synthetic server run in separate Windows processes over a named mapping. The client uses the C SDK DLL and checks each confirmed value. After every 256 ordinary commands, the harness pauses the server, fills the eight request slots, and lets a write expire before admission. It then measures how long a pending read takes after the server resumes. The server also applies a write and withholds its reply. The client expires the command, opens a fresh epoch, and reads back the applied value. The server rejects duplicate or out-of-order sequences and any write that expired before submission. Client and server request counts must agree.

The timings use the Windows performance counter via Python. Ordinary command latency includes SDK polling and native user-mode scheduling. Queue latency starts when the server is released. Readback latency starts after the client requests the fresh epoch and includes completing its handshake. The two injected timeout windows are 10 ms before submission and 50 ms after publication. The load workers perform PBKDF2 continuously and record their consumed CPU time. These measurements characterize the Windows control path through a local mapping. Live guest transport and physical real-time timing require their own qualification.

On 14 December 2026 the baseline and six-worker runs passed on the Windows 11 i7 laptop. The load workers consumed 514.12 CPU seconds during the loaded test. The native SDK regression also passed after the soak.

| Run | Elapsed | Ordinary commands | Median / p99 / maximum ordinary latency | Full-queue expirations | Lost replies followed by confirmed readback |
| --- | ---: | ---: | ---: | ---: | ---: |
| Baseline, no added workers | 30.06 s | 23,552 | 1.088 / 1.378 / 81.784 ms | 92 | 92 |
| Six CPU workers | 93.33 s | 10,240 | 1.044 / 40.765 / 143.413 ms | 40 | 40 |

The server audited all 35,244 requests across the two runs and saw zero duplicates. It observed zero writes that had expired before admission. With six workers, the highest observed read latency after the server resumed was 49.351 ms, and the highest readback latency across a new epoch was 41.396 ms. Logs in the lab directory are `logs/dec14-sdk-soak-baseline.txt`, `logs/dec14-sdk-soak-loaded.txt` and `logs/dec14-sdk-soak-regression.txt`.

#### Native Windows command recovery after process exit

```powershell
python .\tools\sdk\restart_commands.py --repeat 20
```

The native harness keeps a named mapping open while forcibly terminating either endpoint. It tests server exit after dequeue but before applying a write, after applying a write with no reply, and after publishing a reply the client has yet to read. The surviving client sees an unconfirmed result after the replacement server starts. It reconnects and reads the replacement server's 100 ms startup default. In the unread-reply case, the first new read deliberately reuses the old sequence and opcode. The old reply would report 250 ms.

The client exit case leaves an acknowledged 250 ms write unread and keeps the server alive. The replacement client opens a fresh epoch and reads back the applied 250 ms setting. All four cases leave eight stale writes queued at the point of exit. The server audits new requests for order, duplicates and old sequences, and its request count must match the completed exchanges.

On 14 December 2026, 20 repetitions of each case passed in 28.28 seconds. Across 80 forced exits, the peers fenced 640 queued writes and 40 unread replies and confirmed 6,400 recovery reads. Two controls built in temporary copies failed at the expected assertions when server startup left the old epoch active or the new client admitted stale replies. The native C/C++ SDK regression also ran. The harness uses a synthetic SDK server and a Windows named mapping. Live Windows guest BAR2 recovery remains pending. Evidence is in `logs/dec14-sdk-process-restarts*.txt` under the lab directory.

### Windows IVSHMEM driver preflight

A 4 December 2026 offline check found no IVSHMEM files in the stable virtio-win 0.1.302 ISO. A recursive scan visited 532 directories and found the Windows 11 x64 pvpanic and viomem packages as controls. The virtio-win maintainers describe IVSHMEM as an upstream build outside the stable RHEL-based package. [Versioned ISO](https://fedorapeople.org/groups/virt/virtio-win/direct-downloads/archive-virtio/virtio-win-0.1.302-1/virtio-win-0.1.302.iso) · [Upstream packaging discussion](https://github.com/virtio-win/kvm-guest-drivers-windows/issues/217)

| Candidate | Observed result |
| --- | --- |
| Looking Glass B7 bundled driver, INF version `100.10.100.10000` | AMD64 driver for PCI `1AF4:1110`. The catalog publisher was Microsoft Windows Hardware Compatibility Publisher. The catalog and its INF and SYS members passed the Windows kernel-policy checks on build 26200. Carry this package forward to the disposable guest test. |
| Fedora upstream Windows 10 pre-WHQL build 161, INF version `100.76.104.16100` | AMD64 driver for the same PCI ID. The Red Hat catalog and its INF and SYS members passed the same host checks. Acceptance by the target Windows 11 guest security policy remains untested. |

The tested archive SHA-256 values were `c2415a5a0c405f1d6aa936986bdd4b806c50574b4521747e113c3be2be047b1b` for Looking Glass B7 and `e99f15320b5617c64784776ef4803248eefe1607d6e636948df618dee9909dd8` for upstream build 161. The matching PCI ID establishes a candidate device match. ACRN and QEMU expose the shared region through BAR2. Guest binding, driver service startup, cacheability and live cross-VM coherence still require testing. [Looking Glass B7 installer documentation](https://looking-glass.io/docs/B7/install_host/) · [Release archive](https://looking-glass.io/downloads) · [Upstream build 161](https://fedorapeople.org/groups/virt/virtio-win/direct-downloads/upstream-virtio/virtio-win10-prewhql-0.1-161.zip) · [QEMU PCI specification](https://www.qemu.org/docs/master/specs/ivshmem-spec.html) · [ACRN IVSHMEM design](https://projectacrn.github.io/2.5/developer-guides/hld/ivshmem-hld.html)

Extract `ivshmem.cat`, `ivshmem.inf` and `ivshmem.sys` from the archive without running the installer. With 7-Zip and the Windows SDK SignTool available, the B7 check is reproducible from the repo root. SignTool 10.0.26100.0 was used for the recorded results.

```powershell
$driverDir = Join-Path $lab 'looking-glass-b7-ivshmem'
7z.exe e (Join-Path $lab 'looking-glass-b7/looking-glass-host-setup.exe') "-o$driverDir" ivshmem.cat ivshmem.inf ivshmem.sys
.\tools\sdk\verify_ivshmem.ps1 -DriverDirectory $driverDir
```

Pass `-SignTool` with its SDK path when `signtool.exe` is outside PATH. The checker reports the driver version, publisher and file SHA-256 hashes. A modified INF failed catalog membership and a binary with a non-AMD64 PE machine field was rejected. Raw results are in `virtio-win-0.1.302-iso.log` and `ivshmem-preflight-*.log` under the lab logs. [Microsoft catalog verification commands](https://learn.microsoft.com/en-us/windows-hardware/drivers/devtest/signtool)

The pinned native Windows QEMU 10.0.2 reports `Device 'ivshmem-plain' not found`. The driver preflight used extracted files. Retain the test of live mapping, guest Secure Boot and memory integrity, client restart, and queue backpressure for an IVSHMEM-capable hypervisor with an isolated Windows guest.

### Live IVSHMEM mapping with a Linux peer

The Zephyr control guest has an IVSHMEM build that uses the pinned Zephyr PCI driver to map BAR2. It runs the same clock-rate, release-count and telemetry commands as the COM2 build. Each poll dispatches at most one request and holds it unexecuted while the reply ring is full. The 1 ms diagnostic timer runs independently of the client's progress. [Dispatch under backpressure](#telemetry-dispatch-under-backpressure) · [Zephyr IVSHMEM driver interface](https://docs.zephyrproject.org/latest/services/virtualization/ivshmem.html)

On 4 December 2026, Windows QEMU 11.1.0 hosted a disposable Alpine 3.24.4 VM. Inside Alpine, Linux QEMU 11.0.5 presented a 4 KiB `ivshmem-plain` BAR to the Zephyr guest. The Linux C client exchanged frames through a shared mapping of the same backing file. Both QEMU instances used TCG.

The no-device control reported IVSHMEM unavailable. All five boots in the clean-build run filled all eight request slots and all eight reply slots with one reply pending. An extra request was rejected while the request ring was full. On each boot a new Linux process opened the same mapping as epoch 2, completed 256 ordered clock-rate queries, and observed the guest release counter increase during a 150 ms peer pause. The clean Windows COM2 build also passed its split-frame, invalid-frame and silence checks. The clean-run logs are `ivshmem-live/alpine-ivshmem.log` and `logs/ivshmem-serial-regression.log` under the Windows lab directory. [Build and run the live lab](QEMU_LAB.md#live-ivshmem-control-lab)

The observed coherence covers Linux userspace and the Zephyr guest through QEMU BAR2. Binding the signed driver in a Windows 11 guest, verifying cache settings there, and repeating the exchange with the Windows client remain open. This lab uses guest timer counts for progress and leaves real-time latency qualification open.

#### Zephyr server restart on a live mapping

On 5 December 2026 a clean run passed five of five restart iterations with the same Alpine and Zephyr setup. Each iteration first repeated the client replacement check. A Linux client then filled both eight-slot queues and left one reply in flight. The lab terminated the Zephyr VM and booted a new instance on the same 4 KiB backing file while the Linux process and its mapping stayed live. The old session could neither send a request nor read a queued reply after restart. The same process opened epoch 4 and completed 256 ordered clock-rate queries per restart, for 1,280 total. The guest release counter also advanced during every 150 ms peer pause.

The no-device control, native Windows SDK and file-backed peer, three 1 ms periodic QEMU boots and the COM2 control checks also passed. The live run is in `ivshmem-live/alpine-ivshmem.log`. The launcher summary and regression outputs are in `logs/ivshmem-server-restart*.log` under the lab directory. [Reproduction commands](QEMU_LAB.md#live-ivshmem-control-lab)

### Native Windows IVSHMEM peer

The Windows peer builds from the same C lab protocol as the Linux client. In device mode it finds a single present virtio-win IVSHMEM interface, requests the cached mapping, checks the AMD64 response layout and the reported writable range, and releases the mapping. The `probe` mode reports the requested cache mode and Windows page protection without starting a channel session. The signed driver request and the effective cache behavior on both sides still need a live guest test. [Looking Glass B7 driver ABI](https://github.com/gnif/LookingGlass/blob/27fe47cb/vendor/ivshmem/ivshmem.h) · [Windows interface enumeration](https://learn.microsoft.com/en-us/windows/win32/api/cfgmgr32/nf-cfgmgr32-cm_get_device_interface_listw) · [Windows page information](https://learn.microsoft.com/en-us/windows/win32/api/memoryapi/nf-memoryapi-virtualquery)

On 4 December 2026 the native executable passed the file-backed restart fixture on Windows 11 build 26200. A Python test server used the SDK to fill both eight-slot queues and hold one pending reply. A replacement process reopened the same Unicode file path, invalidated the pending reply and completed 256 ordered clock-rate queries. It also confirmed progress in the fixture's simulated release counter. The peer rejected an undersized file, reported the missing IVSHMEM interface through its device probe, and refused initialisation in device mode. The shared C peer also passed three more live Linux-to-Zephyr boots. Results are in `logs/ivshmem-windows-peer.log`, `logs/ivshmem-windows-device-controls.log` and `logs/ivshmem-shared-peer-regression.log` under the lab directory.

On 5 December 2026 the Windows executable also passed `server-restart` over a local Windows file mapping. The same process held its mapping while the test server restarted, confirmed that the previous session could neither send nor read queued replies, and completed 256 ordered queries in epoch 4. The shared peer code passed two more live Linux-to-Zephyr QEMU restart iterations. The Windows host device controls for `probe` and `server-restart` reported no present IVSHMEM interface. The [Looking Glass B7 package](#windows-ivshmem-driver-preflight) passed the offline signing checks again. The local guest transfer ISO contains the checked INF, CAT and SYS and the tested executable. All four files were read back and compared byte for byte. See `logs/ivshmem-windows-server-restart.log`, `logs/ivshmem-shared-restart-guest-prep.log` and `logs/ivshmem-windows-guest-*.log` under the lab directory.

#### Windows telemetry commands

`ivshmem-peer.exe` accepts `get-period`, `get-count`, and `set-period MS`. The argument selects an integer period from 10 through 1000 ms. The commands use the existing diagnostic frames. With the guest driver bound, run them one at a time from the directory containing the executable.

```powershell
.\ivshmem-peer.exe --device get-period
.\ivshmem-peer.exe --device get-count
.\ivshmem-peer.exe --device set-period 250
```

For a lab file mapping, pass the backing file path in place of `--device`. Use one active client per mapping. Each invocation opens a new channel epoch and allows three seconds total for submission and a reply. Successful commands print `telemetry_period_ms=<value>` or `telemetry_count=<value>`. A submitted write without a confirmed reply exits with code `2` and reports an unknown outcome. The command submits each write once. Run `get-period` to read the current setting after an unknown outcome.

On 5 December 2026 the native Windows file mapping test verified both endpoints, invalid arguments, the maximum count value, explicit rejection, a mismatched sequence, a server restart and both timeout paths. When the fixture withheld an acknowledgment, the write exited with code `2`, the request queue stayed empty, and a separate read returned the applied value. Three live Linux-to-Zephyr QEMU runs used the same command handler to set 250 ms, read it back, read the sample count and restore 100 ms. The native Windows device command reported the expected missing interface on the lab host. See `logs/ivshmem-telemetry-cli-sdk.log`, `logs/ivshmem-telemetry-cli-live-console.log` and `logs/ivshmem-telemetry-cli-device.log` under the lab directory.

#### Windows guest qualification

Build a read-only transfer ISO from the current Windows peer, the qualification script, and the three extracted B7 driver files. The packager runs the [driver preflight](#windows-ivshmem-driver-preflight) and compares all five files byte for byte after reopening the image. It prints SHA-256 hashes for the files and the ISO and requires a new output path.

```powershell
& $py .\tools\sdk\test_ring.py
& $py -m pip install pycdlib==1.14.0
$driverDir = Join-Path $lab 'looking-glass-b7-ivshmem'
$transferIso = Join-Path $lab 'ivshmem-windows-qualification.iso'
& $py .\tools\sdk\package_ivshmem.py $driverDir $transferIso
```

Pass `--signtool` with its SDK path when SignTool is outside PATH. Attach the ISO as a CD to a disposable Windows 11 x64 guest on an IVSHMEM-capable hypervisor. Start Zephyr with a fresh zeroed 4 KiB backing file presented as IVSHMEM BAR2 to both guests. Keep both guests on the same backing file and use the Windows peer as the only client.

From an elevated Windows PowerShell in the guest, change to the CD root and bind the driver. Record the Windows build, Secure Boot status, memory integrity status, selected driver and installation result alongside the qualification output.

```powershell
pnputil.exe /add-driver .\ivshmem.inf /install
if ($LASTEXITCODE -ne 0) { throw "IVSHMEM driver installation exited with code $LASTEXITCODE." }
powershell.exe -NoProfile -ExecutionPolicy RemoteSigned -File .\qualify_ivshmem.ps1
```

After the script prompts for a restart, wait for the next `BACKPRESSURE PASS` line and restart only the Zephyr VM within 60 seconds. Keep the Windows process and its mapping active. The script checks cached mapping protection, both full queues, 256 ordered queries after client replacement and after server restart, and the telemetry progress and backpressure results. It sets the period to 250 ms, checks it in a new process, reads the sample count, then restores and checks 100 ms. It reports `OPENRT64 WINDOWS IVSHMEM QUALIFICATION PASS` only if every command and check passes. Start each new run with a fresh backing file and Zephyr boot.

On 5 December 2026, the packager verified the B7 driver under Windows kernel signing policy and read back all five files from both ISO file trees. It refused an existing image path and rejected a modified INF before writing an image. The Windows SDK and local file mapping tests passed. The guest script ran through Windows PowerShell with a simulated peer. It displayed the restart marker before the process exited, accepted the expected results, and stopped on a missing result, wrong readback or unknown write outcome. The real peer stopped at the probe on the host because there was no driver interface. See `logs/ivshmem-qualification-{package,protected,tampered,sdk,runner}.log` under the lab directory.

The transfer image `ivshmem-windows-qualification.iso` has SHA-256 `9487aafac54ec2940d486102c2cdaa7c059063240ee4ee376d5f742c90a9577b`. On 14 December 2026 the packager checked the signed driver again and verified the new peer and all four other files in both trees of `ivshmem-windows-qualification-sdk-commands.iso`. Its SHA-256 is `f6e20efc32621783340993fa7ef54070451ffeb3fbdc0d4d0dd7226449ba577b`. See `logs/dec14-native-sdk-package.txt`. Driver binding, effective cache behavior and live exchange remain pending in a disposable Windows guest. Microsoft offers a 90-day evaluation with registration. [Windows 11 Enterprise Evaluation](https://www.microsoft.com/en-us/evalcenter/evaluate-windows-11-enterprise)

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

The fixture delivers the late answer from the lost cycle and a reply with the current index but a wrong logical address before the valid recovery reply. In the original run, the guest verified 24 more OP cycles across the 16-index wrap before repeating the silent discovery check. The initial mapping build failed to link because the additional upstream code references `osal_current_time` for error timestamps. The Zephyr port now timestamps those diagnostics with guest uptime. The failed build is recorded in `soem-pdo-probe.log`.

On 3 December 2026, a clean build passed ten consecutive QEMU boots with 29 PDO attempts per boot, including all 24 repeated OP cycles on every boot. The 80 ms lost-reply check took 80.4–89.9 ms of guest time. The standalone raw Ethernet test also passed. Evidence is in `soem-pdo-validation.log`, `soem-pdo/soem-zephyr-01.log` through `soem-pdo/soem-zephyr-10.log` and `raw-ethernet-pdo-regression.log` under the lab's `logs` directory.

### Sustained PDO loss and SAFE-OP recovery

The guest inhibits application PDO output after three consecutive invalid cycles and sets its local output byte to zero. The fixture checks whether the slave applied an output independently of whether the master received a reply.

| Fault injected | Slave behavior | Guest behavior |
| --- | --- | --- |
| Output PDOs blocked before reaching the slave | The modeled SyncManager watchdog trips on the second blocked opportunity and drives the synthetic output to zero. AL status is `0x0014` with watchdog code `0x001b`. | Reads the status after the third timeout, acknowledges the watchdog error and confirms clean SAFE-OP. |
| Only the PDO replies withheld | The slave remains in OP and applies all three output bytes while the replies are missing. | Requests SAFE-OP after the third timeout. The fixture checks that the transition drives the output to zero. |
| PDO replies withheld and both SAFE-OP primes return WKC 2 | The fixture verifies zero output in SAFE-OP and expects the silent rescan next. | Stays inhibited with the last application input marked stale. |

In the two recovery cases, the first zero-output prime returns WKC 2 and the second returns WKC 3. The guest confirms OP, completes one zero-output cycle in OP and then resumes application commands. The application sample stays stale until the first successful application exchange in OP. [EtherCAT state-machine sequence](https://www.ethercat.org/download/documents/EtherCAT_Device_Protocol_Poster.pdf) · [Pinned SOEM watchdog status code](https://github.com/OpenEtherCATsociety/SOEM/blob/304d1c05eab77dc0d426f1a5cf09c8cc7dc03713/src/ec_print.c#L116)

On 3 December 2026, `--target soem --clean --repeat 10` passed all ten boots and all 30 outage cases. Each boot also passed the earlier PDO tests and the final silent rescan. The standalone raw Ethernet regression passed. The lab's `logs` directory contains `soem-pdo-outage-validation.log`, `soem-pdo-outage/soem-zephyr-01.log` through `soem-pdo-outage/soem-zephyr-10.log` and `raw-ethernet-outage-regression.log`.

The fixture uses blocked PDO opportunities as a deterministic watchdog trigger. The guest executes back-to-back exchanges with an 80 ms timeout in the outage tests. Physical watchdog duration, safe output levels, cable loss, mailbox protocols, distributed clocks, redundant links, the Realtek NIC and physical slaves remain open. Matching headers after index reuse still allow indistinguishable stale replies.

### Missing and late AL-status replies during recovery

```powershell
& $py .\tools\qemu\run.py --target soem --clean --repeat 10
```

The loopback fixture drives the faults by observing EtherCAT requests. The guest uses its existing 20 ms recovery budget and a 6 ms cap for an individual AL-status read. Both cases start with three invalid PDO cycles and verify that an active output request gets blocked while the application sample remains stale.

| Case | Fixture action | Observed result across ten boots |
| --- | --- | --- |
| First AL-status reply withheld | Answer the first retransmission of the initial read at its original index. | Recovery confirmed SAFE-OP and OP after zero-output priming in 4.258–6.445 ms. |
| SAFE-OP readback expires | Acknowledge the requested transition to SAFE-OP and hold the valid AL-status reply through the read and its retransmissions. | Recovery returned with output inhibited after 6.579–8.405 ms. The modeled slave was already holding safe output in SAFE-OP. |
| Late reply arrives during a new read | Once a new recovery attempt sends its initial AL-status read, send the original SAFE-OP reply at its expired index. Withhold a reply for the new index. | The guest counted exactly one rejected frame and remained inhibited after 6.162–8.220 ms. The fixture saw only AL-status reads in that attempt. |
| Fresh recovery | Answer the following AL-status read at its new index and serve the full recovery sequence. | Recovery completed in 1.423–2.276 ms. The guest sent zero in OP before resuming application output with a fresh WKC 3 sample. |

An independent audit verified all ten fixture sequences against the guest boot logs. The log is `soem-al-status-recovery.log`, with individual guest logs named `soem-zephyr-01.log` through `soem-zephyr-10.log`. The timing guest captured all three regression boots, and the raw Ethernet regression passed. Their logs are `soem-al-status-timing-regression.log` and `soem-al-status-ethernet-regression.log`. The replay checks a retired index before reuse. Replies with identical checked fields after index reuse remain ambiguous.

### PDO receive frame budget

The Zephyr SOEM port checks up to four received frames per PDO wait on the existing single-frame mapping. It stops at the receive deadline or when it accepts a matching frame. If the fourth frame is rejected, the port reports no frame and records an exhausted receive budget. Normal working-counter validation still determines whether a matched frame supplies a fresh sample. Discovery and AL-status transactions use their existing timed retry path.

The functional fixture sends three rejected frames before a valid response to check that the last available slot can still yield a fresh sample. It also sends four malformed responses in each of three consecutive PDO waits. The guest must report three exhausted waits, keep the previous sample stale, inhibit application output and complete the existing zero-output SAFE-OP and OP recovery before it resumes. Use the same `--target soem --clean --repeat 10` command above. The four-frame cap covers packet matching in this loopback guest. Physical NIC interrupt and receive-queue work and reply validity after index reuse still require qualification.

On 5 December 2026 all ten QEMU boots accepted the valid fourth response and passed all 30 budget-exhaustion waits. The guest observed 15.7–22.7 ms elapsed for the paced waits against an 80 ms timeout, then sent zero in OP before resuming application output. The first fixture attempt sent replies back to back and some failed to reach the receive loop. The recorded run spaces the synthetic invalid frames 5 ms apart to test the guest frame limit. Results are in `logs/soem-pdo-rx-budget.log` and `logs/soem-pdo-rx-budget/` under the lab directory. The standalone Ethernet regression passed and all three scheduled runs captured valid traces. Two nominal phases met the emulator timing goal and one missed it. The regression logs are `logs/soem-pdo-rx-budget-ethernet.log` and `logs/soem-pdo-rx-budget-timing.log`.

### PDO wire index rotation

The Zephyr port keeps 16 SOEM TX/RX buffers. A single-datagram logical read/write (LRW) request takes the next wire index in the range 16–255 on its first transmission. The matcher compares the received index with the stored transmit header. Buffer access continues to use the SOEM buffer index. Discovery and configured-address state requests use the original indexes 0–15. [EtherCAT datagram layout](https://www.ethercat.org/download/documents/EtherCAT_Device_Protocol_Poster.pdf#page=1)

The functional fixture checks every PDO index through one full rotation and wrap, then verifies the existing loss and recovery cases. The guest checks 256 consecutive operational samples in the extended case alongside the other PDO exchanges. Run `--target soem --clean --repeat 10`. The scheduled variant keeps the 24 warm-up exchanges. The 240-request rotation reduces how often a PDO index is reused. To qualify a response-lifetime bound, measure the fastest supported reuse interval, including recovery bursts, and account for queued replies through NIC and link reset. [Application sample sequence](#pdo-application-sample-sequence)

On 5 December 2026 the first clean-build boot passed the index rotation and then timed out on an AL-status read during recovery. A repeat with the same build and no concurrent builds passed all ten functional boots. Each boot verified all 240 wire indexes, one wrap, 256 consecutive valid operational samples and the receive budget and recovery checks. The standalone raw Ethernet regression passed. All three scheduled runs captured valid traces, and two nominal phases met the emulator timing goal. The combined logs are `logs/soem-pdo-wire-index*.log`. The successful serial logs are under `logs/soem-pdo-wire-index/`.

### PDO index reuse guard

The Zephyr port records the local monotonic timestamp at return from each PDO send attempt. A reused wire index must be old enough before another frame can be sent. During the holdoff, the driver keeps the same index selected and reports a missed exchange without sending, waiting or scanning. The existing PDO logic keeps the last input stale and inhibits output after three consecutive misses. The 1 ms default is a lab value.

The functional run first completes a full index rotation at the default, then uses a 2 s test interval. It requires three application sends to be blocked and both zero-output priming attempts to be blocked while the simulated slave holds SAFE-OP. After the interval expires, the same holdoff remains active through recovery, zero output is verified in OP, and a fresh application sample can be accepted. Run `--target soem --clean --repeat 10` from the repo root.

On 5 December 2026 all ten functional boots passed. The fixture saw zero PDO transmissions during the deliberate deferrals. The guest recorded 30 blocked application sends, 20 blocked primes and ten successful recoveries. Initial runs passed the new case and later stopped at a watchdog or AL-status timeout. The fixture now paces replies only between frames, and waits with a total budget of 6 ms or less poll the socket nonblocking against the existing deadline. The final run retained the earlier frame-limit, late-reply and recovery cases. The run log is `logs/soem-pdo-reuse-holdoff.log`, with individual boots in `logs/soem-pdo-reuse-holdoff/` and initial failures in `logs/soem-pdo-reuse-holdoff-*.log`.

The raw Ethernet regression passed. All three scheduled boots produced valid traces and delivered 64 fresh nominal samples per boot. Two nominal phases met the emulator timing goal. The remaining nominal phase exceeded the release jitter target at 21.9 µs. Those logs are `logs/soem-pdo-reuse-holdoff-ethernet.log` and `logs/soem-pdo-reuse-holdoff-timing.log`.

The guard uses timestamps held in the current NIC session. A warm socket reopen preserves those timestamps. Deployment requires a verified bound on transmit queueing, replies in flight, and receive queue residence on the target link. [Socket reopen qualification](#pdo-recovery-after-socket-reopen)

### PDO recovery after socket reopen

The functional guest inhibits application outputs and verifies clean SAFE-OP with the simulated slave before replacing the Zephyr packet socket. The reopen retains the current SOEM control and PDO indexes and the PDO send timestamps. During rearm, the port blocks all sends and drains at most four packets per nonblocking call. It requires an empty socket and at least 250 ms of guest time since binding or the last discarded packet. The functional guest allows up to one second for rearm and keeps its last application input stale. It verifies zero-output PDO exchanges in SAFE-OP and OP before the next application PDO.

Run `--target soem --clean --repeat 10` to reproduce this functional case. The fixture supplies residual AL-status replies during the quiet window, checks that the guest remains silent, and checks SAFE-OP, zero outputs and uninterrupted PDO index progression through recovery. The 250 ms window is a QEMU lab setting. Physical NIC reset, device queues and the deployed response-lifetime bound still require qualification.

On 5 December 2026 all ten clean-build functional boots passed. Each boot drained three frames, observed a quiet window of 253.158–263.493 ms, and resumed the PDO sequence at index 41. The replacement socket rearmed after 313.178–323.694 ms in guest time. Each boot then verified zero output and delivered a fresh application sample. The full functional log is `logs/soem-socket-reopen-functional.log` under the lab directory.

The raw Ethernet check passed. All three scheduled PDO regression boots captured valid traces with 64 fresh nominal samples each. Two nominal phases met the emulated timing goal. The other delivered every nominal sample on time and exceeded the release jitter threshold at 25.2 µs. The scheduled variant does its measurements without reopening the socket. See `logs/soem-socket-reopen-ethernet.log` and `logs/soem-socket-reopen-timing.log` under the lab directory.

### PDO application sample sequence

The initial sequence-only fixture mapped nine bytes in each direction in one logical read/write datagram. Each direction had a value byte followed by a 64-bit little-endian sequence. The guest assigns a new sequence to each attempted exchange and preserves it across a warm socket reopen. The fixture records that sequence with the input it produces. Zephyr publishes the input as fresh only when SOEM reports working counter 3 and the returned sample sequence equals the request sequence. An old sequence counts as a missed application cycle. After three misses Zephyr inhibits application output and retains the last accepted value marked stale. Zero-output recovery in SAFE-OP and OP also requires a matching sequence.

The functional test supplies cached input samples in three consecutive OP exchanges with working counter 3. It then supplies a cached zero-output sample for the first SAFE-OP prime with the same working counter and the correct safe input value. The guest must keep the application sample stale, qualify a fresh zero-output sample in SAFE-OP and OP, and accept a new application sample only after recovery. Run `--target soem --clean --repeat 10` from the repo root.

On 5 December 2026 all ten clean-build functional QEMU boots passed. Zephyr counted 30 stale application samples and 10 stale SAFE-OP samples. All ten boots inhibited application output, required a fresh prime, and accepted the new application sample only after zero-output qualification in OP. The 256-sample cyclic check and the prior socket reopen, holdoff, watchdog and reply-budget cases also passed on every boot. See `logs/soem-pdo-sample-sequence-functional.log` under the lab directory.

The raw Ethernet regression passed. All three scheduled PDO boots produced valid traces and delivered 64 fresh nominal samples per boot before the deadline. Two nominal runs met the emulated jitter goal. The third measured 10.2 µs against the 10 µs target. See `logs/soem-pdo-sample-sequence-ethernet.log` and `logs/soem-pdo-sample-sequence-timing.log` under the lab directory.

### PDO freshness after a full guest restart

The simulated PDO mapping now uses 17 bytes in each direction. A value byte is followed by a 64-bit boot identifier and a 64-bit sequence, both little-endian. The x86 lab guest obtains a nonzero identifier from RDRAND before starting EtherCAT. It stops if the CPU lacks RDRAND or none of ten attempts produces an identifier. Each exchange checks the working counter and both returned fields before marking the input fresh. Warm socket reopen retains both fields, and a fresh guest boot starts its sequence again with a new random identifier.

Startup makes up to two zero-output attempts in SAFE-OP. The guest waits for a fresh safe sample before requesting OP, then verifies OP before sending application outputs. To exercise the boot boundary, `--target soem --repeat 10` saves the first simulated SAFE-OP input from each boot and supplies it to the next boot. The fixture uses the current wire index and WKC 3. The sample value and sequence match the current first prime, and the boot identifier differs. The fixture checks that the next request still carries zero output and that no OP request precedes the fresh sample.

On 5 December 2026, all ten consecutive boots passed on rerun. The first established the baseline, and each of the next nine rejected the previous boot's input with WKC 3 and then accepted a fresh zero-output sample. The 256 cyclic samples per boot and the existing reuse holdoff, warm socket reopen, watchdog and reply-budget cases also passed. An earlier boot stopped during the reuse-holdoff recovery exchange after successfully priming and exchanging 256 cyclic samples. No receive budget or timeout was changed. See `logs/soem-cold-session-functional.log` and `logs/soem-cold-session-functional-first-guest.log` under the lab directory.

With RDRAND disabled and the same emulated NIC attached, the guest exited before sending an EtherCAT request. With both startup samples carrying the wrong boot identifier, the guest made exactly two zero-output attempts and stayed out of OP. The standalone raw Ethernet test also passed. See `logs/soem-cold-session-controls.log` and `logs/soem-cold-session-ethernet.log`.

All three scheduled PDO boots captured valid traces with 64 fresh nominal samples and zero late or skipped nominal slots per boot. Maximum release errors were 19.4 µs, 14.5 µs and 17.6 µs, so all three missed the 10 µs emulated jitter goal. See `logs/soem-cold-session-timing.log`.

A target slave needs a compatible PDO mapping and firmware that binds the boot identifier and sequence to the input it produces. Physical restart and response lifetime, and behavior after restoring a VM snapshot, remain unqualified.

### Scheduled PDO exchange at 100 µs

```powershell
& $py .\tools\qemu\run.py --target soem-timing --soem-period-us 100 --clean --repeat 5
$logs = Join-Path $lab 'logs'
$fastLogs = (Get-ChildItem -LiteralPath $logs -Filter 'soem-timing-100us-*.log').FullName
& $py .\tools\qemu\correlate_pdo.py @fastLogs
```

The 100 µs profile uses a 100 kHz Zephyr tick and runs 64 slots per phase on an absolute HPET grid with 100 µs spacing. It uses the same emulated Ethernet path as the 1 ms profile and measures against a release jitter target strictly below 1 µs. The fault phase adds 200 µs of work if the overrun slot executes. The guest recovers through zero-output exchanges in SAFE-OP and OP.

Both timing profiles reserve the final two ticks of each slot. The guest checks the resulting absolute cutoff before issuing a transmit, and the receive loop uses that same cutoff after preparation and transmission have spent part of the budget. The receive and completion checks also apply when earlier work runs long. A dispatched slot whose preparation reaches the cutoff records `no_budget`, leaves the wire index available, and contributes to the existing missed-sample limit. The trace analyzer checks the configured release grid and the transmit admission and matched reply timestamps when the log contains the cutoff parameters.

A preliminary five-boot run with only the receive cutoff measured 101.7–153.1 µs of preparation in the first nominal slot. The fixture observed the first request on all five boots and every nominal sample missed the 100 µs deadline. This led to adding the pre-transmit cutoff. The original run is preserved under `logs/soem-100us-before-transmit-cutoff`.

On 5 December 2026, all five final QEMU boots captured both phases. The guest suppressed the first nominal transmission on each boot after its 80 µs cutoff passed. No nominal slot delivered fresh input within the 100 µs deadline (0 of 320). All ten phase-end recovery sequences completed. At 1 ms all three regression boots delivered all 192 nominal samples on time. Two met the 10 µs jitter goal and one reached 59.0 µs. Three functional boots passed. The trace audit checked 1,024 slots across both periods, accepted the legacy 1 ms format, and rejected mislabelled grids and timestamps outside the cutoff.

An additional host-traced boot captured valid guest and host logs. Neither phase had matched timed replies, so packet-based clock alignment was unresolved. See `logs/soem-100us-timing.log`, `logs/soem-slot-budget-1ms.log`, `logs/soem-slot-budget-functional.log`, `logs/soem-slot-budget-audit.log` and `logs/soem-timing-100us-host-01.log`. The captures characterize the QEMU and Windows loopback path. Physical EtherCAT timing at both periods remains unqualified.

#### Zero-output warm-up before timing

Run both variants with the same period and collect their separate logs.

```powershell
& $py .\tools\qemu\run.py --target soem-timing --soem-period-us 100 --repeat 5
& $py .\tools\qemu\run.py --target soem-timing --soem-period-us 100 --soem-warmup --repeat 5
```

The optional warm-up uses the timed transmit and receive path to exchange three zero-output PDOs before each nominal or fault phase. Each safe exchange has a 2 ms deadline and must return a fresh safe input. The guest holds scheduled output inhibited during these exchanges and aborts the phase if any one fails. The fixture checks the zero outputs independently. The scheduled release grid starts after warm-up and the timing summary counts only its measured slots. The `-warmup` log suffix identifies the variant and the summary records the number of successful preparatory exchanges.

On 5 December 2026, the five 100 µs boots per variant produced the following results. The first-slot transmit count uses the guest transmit trace, and the fresh sample count includes all emitted nominal phases.

| Warm-up | Complete captures | First nominal slot preparation | First nominal slot transmitted | Fresh nominal samples |
| --- | ---: | ---: | ---: | ---: |
| Disabled | 5/5 | 89.5–160.9 µs, median 93.4 µs | 0/5 | 0/320 |
| Enabled | 4/5 | 55.6–84.5 µs, median 78.0 µs | 3/5 | 0/320 |

The three warmed first-slot sends took 67.2–70.7 µs after preparation. One warmed boot emitted both traces and failed to confirm the final zero-output reply in OP during fault-phase recovery. At 1 ms, all three warmed boots captured both phases and delivered 190 of 192 nominal samples. All three exceeded the 10 µs release jitter goal. Three functional regression boots passed.

The trace audit checked 1,664 slots. In two negative controls, the fixture returned WKC 2 or a wrong input value with WKC 3 on the second warm-up attempt. Both guests aborted before transmitting any scheduled output. See `logs/soem-warmup-100us.log`, `logs/soem-warmup-control-100us.log`, `logs/soem-warmup-1ms.log`, `logs/soem-warmup-functional.log` and `logs/soem-warmup-audit.log`.

### Scheduled PDO exchange at 1 ms

```powershell
& $py .\tools\qemu\run.py --target soem-timing --clean --repeat 5
& $py .\tools\qemu\run.py --target soem-timing --soem-sleep-release --clean --repeat 5
```

The timing guest uses the same absolute release formula as the periodic lab. Each phase has 64 releases spaced by ten Zephyr ticks. It records actual start and exchange completion with the guest HPET, skips slots whose deadline has already passed and withholds input from late or invalid exchanges. The receive path uses nonblocking socket reads for submillisecond waits. The application reserves 200 µs of the slot when setting the receive budget. Both builds use normal QEMU virtual time and the same Windows loopback peer. Only the release wait differs. The default keeps the QEMU vCPU awake on the HPET until release. The comparison uses Zephyr absolute tick sleeps. [Zephyr kernel timing](https://docs.zephyrproject.org/latest/kernel/services/timing/clocks.html)

The fault phase offers a WKC 2 reply at slot 4, withholds the reply for slot 6 and adds 2 ms of guest work at slot 8 if the guest executes that slot. The fixture logs which network faults it could inject. An expired or inhibited slot can prevent injection. State checking and zero-output SAFE-OP recovery run outside the timed windows with their own 20 ms overall budget and a 6 ms cap per operation. The trace is printed after all timing and recovery measurements in the phase. The guest emits `OPENRT64 SOEM TIMING CAPTURED` when it captured the trace and verified the protocol and recovery sequence. The `PDO TIMING` lines report the timing aim. `goal=MET` requires fresh input in every slot, zero late or skipped cycles and maximum absolute release error below 10 µs.

On 3 December 2026, the Windows 11 and QEMU TCG lab captured five boots with each release method. An independent audit checked all 1,280 slot records against their release grid and summaries.

| Release method and phase | Fresh exchanges per 64-slot boot | Late completions across five boots | Skipped slots across five boots | Largest absolute release error per boot |
| --- | ---: | ---: | ---: | ---: |
| HPET busy wait, nominal | 64 | 0 | 0 | 15.0–151.0 µs |
| HPET busy wait, fault | 60 | 5 | 5 | 327.7–477.8 µs |
| Zephyr absolute sleep, nominal | 1–25 | 1 | 103 | 733.2–982.3 µs |
| Zephyr absolute sleep, fault | 1–5 | 3 | 103 | 707.3–968.3 µs |

In the busy-wait fault runs, all five boots observed the injected WKC 2 and lost reply, rejected the late result at slot 8, skipped the expired slot 9 and returned to the original grid. On absolute sleep, earlier scheduling misses sometimes prevented the targeted injections. All 20 recovery sequences completed in 1.363–2.765 ms of guest time. The nominal timing goal was missed on every boot. The SOEM functional suite passed three further boots and the standalone raw Ethernet test passed.

Two earlier capture attempts failed their preflight because the fixture answered the first AL-status read only once and ignored retransmissions. The fixture now replies to a repeated readiness request. The failed attempts are recorded in `soem-timing-spin-readiness-failure.log` and `soem-timing-sleep-readiness-failure.log`. The initial five-boot results are in `soem-timing-spin-validation.log`, `soem-timing-sleep-validation.log`, `soem-timing-functional-regression.log` and `raw-ethernet-timing-regression.log` under the lab's `logs` directory. The busy-wait probe keeps one vCPU active during its measured windows. These results describe emulator and host behavior. Qualification of physical release jitter and EtherCAT bus latency remains open.

#### Windows Hypervisor Platform comparison

Run the same SOEM firmware and fixture with both accelerators by supplying the same Windows QEMU executable. The runner keeps separate `-tcg` and `-whpx` logs for these runs. Omitting `--soem-qemu` uses the SDK build and gives WHPX runs a `-whpx-sdk` suffix. WHPX uses QEMU's userspace interrupt controller and requires Windows Hypervisor Platform to be available on the host. The launcher selects WHPX directly and stops if QEMU cannot start it. The optional host sampler recognizes the WHPX vCPU thread as well as the single TCG thread. The QEMU comparison boots Zephyr directly as a conventional guest.

```powershell
$qemu = '.\build\lab\acrn-gate\qemu-11.1.0\qemu-system-x86_64.exe'
foreach ($accel in 'tcg', 'whpx') {
    & $py .\tools\qemu\run.py --target soem-timing --soem-qemu $qemu --soem-accel $accel --repeat 3
    & $py .\tools\qemu\run.py --target soem-timing --soem-qemu $qemu --soem-accel $accel --soem-period-us 100 --repeat 5
}
```

On 5 December 2026, the QEMU 11.1.0 comparison used one vCPU, the same requested CPU features and no warm-up on either accelerator. All 16 boots captured both phases.

| Period | Accelerator | Fresh nominal samples | Boots meeting both timing goals | First nominal slot transmitted | Median first-slot preparation |
| ---: | --- | ---: | ---: | ---: | ---: |
| 100 µs | TCG | 0/320 | 0/5 | 0/5 | 126.0 µs |
| 100 µs | WHPX | 0/320 | 0/5 | 5/5 | 13.9 µs |
| 1 ms | TCG | 191/192 | 2/3 | 3/3 | 109.9 µs |
| 1 ms | WHPX | 190/192 | 2/3 | 3/3 | 14.2 µs |

In the 100 µs WHPX runs, the first send call itself took 84.5–96.2 µs after preparation. It returned after the 80 µs slot cutoff on all five boots. The trace audit checked 2,048 slots. Three functional WHPX boots passed, including rejection of the previous boot's sample on both restarts. The SDK's QEMU 10.0.2 passed a separate 1 ms WHPX smoke run, and the default raw Ethernet regression passed. Separate host-traced 1 ms runs identified `CPU 0/WHPX` and `ALL CPUs/TCG` and produced usable guest-to-host clock bounds on both runs.

The comparison is in `logs/soem-accel-{tcg,whpx}-{100,1000}.log` and `logs/soem-accel-audit.log`. Functional and supplementary results are in `logs/soem-accel-whpx-functional.log`, `logs/soem-accel-whpx-sdk10-separate.log`, `logs/soem-accel-raw-default.log` and the `soem-timing-{tcg,whpx}-host-01` traces. Direct guest acceleration is verified on this workstation. Nested virtualization, physical isolation and physical timing remain open.

#### TCP and UDP loopback comparison

The fixture can use TCP with a four-byte length prefix or QEMU's UDP datagram backend with one Ethernet frame per datagram. Both links use IPv4 loopback and the same emulated e1000, guest image, synthetic slave, fault sequence and deadline checks. The UDP fixture learns QEMU's ephemeral port from the first frame and connects its socket to that peer for the remaining frames. The guest transmits raw EtherCAT frames in both modes. [QEMU network backend options](https://www.qemu.org/docs/master/system/qemu-manpage.html)

```powershell
$qemu = '.\build\lab\acrn-gate\qemu-11.1.0\qemu-system-x86_64.exe'
foreach ($transport in 'tcp', 'udp') {
    & $py .\tools\qemu\run.py --target soem-timing --soem-qemu $qemu --soem-accel whpx --soem-transport $transport --soem-period-us 100 --repeat 5
    & $py .\tools\qemu\run.py --target soem-timing --soem-qemu $qemu --soem-accel whpx --soem-transport $transport --repeat 3
}
```

On 5 December 2026, 16 of 16 WHPX boots captured both phases. The comparison used QEMU 11.1.0, one vCPU, busy-wait release, no warm-up and no added CPU load. The paired runs alternated which link booted first. The trace audit checked 2,048 scheduled slots and the fixture verified zero-output recovery in both phases on every boot.

| Period | Loopback transport | Fresh nominal samples | Boots meeting both nominal timing goals | Median first nominal `sendto` call |
| ---: | --- | ---: | ---: | ---: |
| 100 µs | TCP | 0/320 | 0/5 | 120.9 µs |
| 100 µs | UDP | 0/320 | 0/5 | 96.8 µs |
| 1 ms | TCP | 191/192 | 1/3 | 105.2 µs |
| 1 ms | UDP | 192/192 | 3/3 | 82.1 µs |

At 100 µs, the guest admitted the first nominal request before the cutoff on all ten boots. The send call returned 107.2–214.9 µs after release over TCP and 95.0–168.6 µs over UDP, beyond the 80 µs cutoff on every boot. Changing the loopback transport left the 100 µs result unchanged. At 1 ms, the median interval from send return to a matching reply was 299.4 µs over TCP and 323.8 µs over UDP, calculated over observed nominal replies. The sample sizes and stages describe this emulated link. Qualification of physical cycle timing remains open.

Three WHPX UDP functional boots passed, including rejection of the previous boot's cached sample on both restarts. The SDK's QEMU 10.0.2 passed one TCG UDP functional boot. The default TCP raw Ethernet check and UDP frame-boundary and source-filtering checks passed. The separate 1 ms host-traced runs produced usable clock bounds for both transports. TCP returned all 64 nominal samples and reached 25.8 µs maximum release error. UDP returned 63 of 64 nominal samples with 9.6 µs maximum release error. Both missed the combined goal with host tracing enabled.

The paired runs, serial logs and audits are under `logs/soem-loopback-comparison` in the lab directory. The host-traced guest logs and their sidecars are named `soem-timing-whpx-{tcp,udp}-host-01.*` in the parent `logs` directory.

#### Guest e1000 transmit stages

The `--soem-tx-trace` timing build instruments a copy of Zephyr's e1000 source in the build directory. It records the driver's entry, the transmit descriptor tail register (TDT) write and return, and the driver's observation of descriptor status. The lab uses one CPU and inline transmit processing, so those four checkpoints fall within the caller's existing `sendto` interval. The `PDO TX` offsets are relative to send entry, and each `-1` denotes an unreached checkpoint. The analyzer verifies their order and bounds and reports the resulting durations before, within and after the driver.

```powershell
$qemu = '.\build\lab\acrn-gate\qemu-11.1.0\qemu-system-x86_64.exe'
$common = @('--target', 'soem-timing', '--soem-qemu', $qemu, '--soem-accel', 'whpx', '--soem-transport', 'udp')
& $py .\tools\qemu\run.py @common --soem-period-us 100 --repeat 5
& $py .\tools\qemu\run.py @common --soem-period-us 100 --repeat 5 --soem-tx-trace
& $py .\tools\qemu\run.py @common --repeat 3 --soem-tx-trace
& $py .\tools\qemu\run.py @common --repeat 3
Get-ChildItem -LiteralPath (Join-Path $lab 'logs') -Filter 'soem-timing*-tx-whpx-udp-??.log' | ForEach-Object {
    & $py .\tools\qemu\correlate_pdo.py $_.FullName
}
```

On 5 December 2026, five WHPX UDP boots per build captured both 100 µs phases. The uninstrumented and instrumented builds each delivered 0/320 fresh nominal samples. Median first-slot `sendto` time was 91.6 µs without the probes and 115.2 µs with them. The measured first-slot intervals with guest probes were as follows.

| Interval within `sendto` | Median across five first nominal sends |
| --- | ---: |
| Before e1000 driver entry | 60.0 µs |
| Driver entry to TDT write checkpoint | 6.8 µs |
| Across the TDT write | 34.4 µs |
| TDT return to observed descriptor status | 6.7 µs |
| Descriptor status to `sendto` return | 7.3 µs |

The first e1000 TDT write checkpoint fell before the 80 µs receive cutoff in two of five instrumented boots. The checkpoint after the write fell beyond that cutoff in all five. The largest measured intervals were before driver entry and across the register write. The former includes socket and networking work such as packet allocation and copying. The latter spans the register access and can include hypervisor and scheduling delays. The minimum interval of two consecutive HPET reads ranged from 5.8 to 9.8 µs across the instrumented 100 µs phases. Each checkpoint adds clock-read overhead, and the read before checking descriptor status can give the device more time to complete. These probes locate where elapsed time accumulated in the instrumented build. Measuring the underlying MMIO service time and descriptor wait separately requires lower-overhead probes.

At 1 ms, all three uninstrumented WHPX boots captured both phases with 179/192 fresh nominal samples. Two of three initial instrumented boots captured both phases with 97/128 fresh nominal samples. The incomplete boot timed out after the Zephyr boot banner and before reporting EtherCAT results. All three instrumented retry boots captured both phases with 192/192 fresh nominal samples, and one met both timing goals. A separate instrumented 1 ms TCG boot captured both phases and met both nominal goals. The comparison uses the emulated lab link. Physical cycle timing remains open.

The analyzer checked 2,432 slots across 19 complete boots, including 22 instrumented phases. Two functional WHPX UDP boots and the default raw Ethernet check passed. The generator and analyzer rejected missing or duplicate driver anchors and malformed transmit traces. The serial captures and audits are under `logs/soem-e1000-transmit` in the lab directory.

#### Lower-overhead TSC transmit probes

The TSC build uses fenced `RDTSC` instructions for the same e1000 checkpoints and for entry to and return from `zsock_sendto`. HPET still measures the outer send interval and governs release, send admission and reply acceptance. Each phase brackets three HPET reads with TSC readings, before and after a 10 ms sleep and after the last scheduled slot. The analyzer requires the frequency intervals over the sleep and the scheduled phase to overlap with an intersection at most 1% wide. It also checks that each TSC call duration can fit within the outer HPET send interval. Reported stage durations use the midpoint of the frequency bounds. The calibration measures the guest's two clocks relative to each other. [Intel instruction reference](https://cdrdv2-public.intel.com/774492/325383-sdm-vol-2abcd.pdf#page=1285)

```powershell
$qemu = '.\build\lab\acrn-gate\qemu-11.1.0\qemu-system-x86_64.exe'
$common = @('--target', 'soem-timing', '--soem-qemu', $qemu, '--soem-accel', 'whpx', '--soem-transport', 'udp', '--soem-tx-trace')
& $py .\tools\qemu\run.py @common --soem-tx-clock tsc --soem-period-us 100 --repeat 5
& $py .\tools\qemu\run.py @common --soem-tx-clock hpet --soem-period-us 100 --repeat 5
& $py .\tools\qemu\run.py @common --soem-tx-clock hpet --repeat 3
& $py .\tools\qemu\run.py @common --soem-tx-clock tsc --repeat 3
```

On 5 December 2026, all 16 comparison boots captured both phases with QEMU 11.1.0, WHPX, UDP loopback, one vCPU and no added CPU load. The 100 µs profile delivered zero fresh nominal samples with either probe clock. Across the ten phases per clock at 100 µs, the minimum back-to-back read intervals ranged from 5.9 to 9.6 µs with HPET and from 12 to 17 ns with TSC. The widest TSC frequency interval was 0.21%. The median outer HPET send interval for the first nominal slot was 130.2 µs with HPET probes and 98.7 µs with TSC probes. The TSC median for the inner call was 90.0 µs.

| Interval in the first 100 µs nominal send | Median with TSC probes |
| --- | ---: |
| Before e1000 driver entry | 53.0 µs |
| Driver entry to TDT write checkpoint | 120 ns |
| Across the TDT write | 35.7 µs |
| TDT return to observed descriptor status | 34 ns |
| Descriptor status to `zsock_sendto` return | 817 ns |

Across those five first sends, the descriptor status was observed 31–36 ns after the TDT return checkpoint. Most elapsed send time was spent before entering the driver or across the emulated register access. The trace does not identify the share of pre-driver time spent on allocation and copying, or identify which QEMU operation occupied the register access interval.

At 1 ms, HPET probes returned 191/192 fresh nominal samples across three boots with one meeting both timing goals. TSC probes returned 130/192 across three boots with none meeting both goals. One TSC boot inhibited outputs for 54 slots after missed replies and expired slots. Three further TSC boots returned 190/192 fresh nominal samples and exceeded the 10 µs jitter limit. One 1 ms TCG boot with TSC probes returned 64/64 fresh samples and met both goals. The capture groups were run sequentially. The 1 ms results show run-to-run variation in this emulated setup.

The audit checked 2,560 slots across 20 boots, including 24 TSC-calibrated phases. The analyzer accepted older HPET traces and rejected missing anchors, disagreeing frequency bounds and impossible call intervals. QEMU TCG with the guest's TSC feature disabled reached the runtime guard and exited before SOEM brought up the packet socket. Two uninstrumented WHPX UDP functional boots passed, including rejection of the previous boot's cached sample. Serial logs and audits are under `logs/soem-tsc-transmit` in the lab directory.

#### Packet socket transmit stages

The `--soem-tx-socket` build adds TSC checkpoints around Zephyr's `context_alloc_pkt` and `context_write_data` calls on the AF_PACKET send path. The allocation measurement includes the packet object and its buffer. The copy measurement covers writing the caller's payload into that buffer. Four offsets sit within the existing call and driver bounds. The analyzer checks their order and reports the time before allocation, during allocation, between allocation and copy, during copy and from the copy return to e1000 entry. The existing uninstrumented and driver-only builds provide controls.

```powershell
$qemu = '.\build\lab\acrn-gate\qemu-11.1.0\qemu-system-x86_64.exe'
$common = @('--target', 'soem-timing', '--soem-qemu', $qemu, '--soem-accel', 'whpx', '--soem-transport', 'udp', '--soem-tx-trace', '--soem-tx-clock', 'tsc')
& $py .\tools\qemu\run.py @common --soem-period-us 100 --repeat 5
& $py .\tools\qemu\run.py @common --soem-period-us 100 --repeat 5 --soem-tx-socket
& $py .\tools\qemu\run.py @common --repeat 3 --soem-tx-socket
```

On 5 December 2026, all 13 WHPX boots captured both phases on QEMU 11.1.0 with UDP loopback and one vCPU. The two five-boot 100 µs groups each delivered 0/320 fresh nominal samples. Median first-call duration was 165.2 µs with driver-only probes and 116.6 µs with the extra socket probes. The groups ran sequentially and the time across the emulated transmit register write varied between them. These timings characterize the observed sends.

| First 100 µs nominal send before e1000 entry | Median across five socket traces |
| --- | ---: |
| Send call entry to allocation | 1.60 µs |
| Packet and buffer allocation | 53.52 µs |
| Allocation return to copy | 75 ns |
| Payload copy | 197 ns |
| Copy return to driver entry | 529 ns |

Allocation took 41.0–62.6 µs and accounted for 94.5–96.8% of each of those five pre-driver intervals. At 1 ms, the socket build captured all three boots and returned 190/192 fresh nominal samples. One boot met both timing goals. Across the 192 nominal sends at 1 ms, median allocation took 60.04 µs and median copy took 161 ns. The allocation checkpoint includes the elapsed time in Zephyr's allocator and associated timing and scheduling work. The pinned packet socket forwards `K_NO_WAIT` for a nonblocking send, and the context's allocation call uses a separate one-second `PKT_WAIT_TIME`. Pool exhaustion was outside this measurement.

The audit checked 1,664 slots over 13 boots, including 16 phases with socket probes. The analyzer accepted older HPET and TSC traces and rejected missing, reordered and late socket checkpoints. One separate HPET capture, two uninstrumented SOEM functional boots and the standalone raw Ethernet check passed. The functional retry rejected the previous boot's cached sample. Serial captures and audits are under `logs/soem-packet-transmit`.

#### Transmit pool exhaustion

The `--soem-tx-no-wait` build uses `K_NO_WAIT` for packet allocation when a raw AF_PACKET send already requests `K_NO_WAIT`. It applies the change to a build-local copy of Zephyr's network context source. The stock build uses Zephyr's one-second allocation timeout. The pool test uses the existing scheduled exchange routine with a 1 ms budget outside the measured phases. It holds all transmit buffers for one attempt and all transmit packet objects for another. Each attempt requires one send returning `ENOBUFS`, no receive and no fresh sample.

The guest verifies a fresh zero-output exchange before exhausting the first pool and after releasing each pool. The fixture checks the boot session, process-data sequence and wire index across those exchanges. Each failed send must leave a gap without a frame on the wire. The packet test reacquires the full packet slab after the buffer test to check that the allocation failure returned the packet object.

```powershell
$qemu = '.\build\lab\acrn-gate\qemu-11.1.0\qemu-system-x86_64.exe'
$common = @('--target', 'soem-timing', '--soem-qemu', $qemu, '--soem-accel', 'whpx', '--soem-transport', 'udp')
& $py .\tools\qemu\run.py @common --soem-tx-pool-test --repeat 3
& $py .\tools\qemu\run.py @common --soem-tx-pool-test --soem-tx-no-wait --repeat 3
$probe = @('--soem-tx-trace', '--soem-tx-clock', 'tsc', '--soem-tx-socket')
& $py .\tools\qemu\run.py @common @probe --soem-period-us 100 --repeat 5
& $py .\tools\qemu\run.py @common @probe --soem-period-us 100 --soem-tx-no-wait --repeat 5
```

On 5 December 2026, all 16 WHPX boots captured both phases with QEMU 11.1.0 and UDP loopback. The two three-boot exhaustion groups held all 16 buffers or all four packet objects for each probe. Every attempt returned `ENOBUFS` and the fixture confirmed that no failed send reached the wire. The guest recovered a fresh zero-output sample after each pool was released.

| Exhausted pool | Stock send call | Fail-fast send call |
| --- | ---: | ---: |
| Transmit buffers | 1,000.4–1,001.2 ms | 9.6–12.7 µs |
| Transmit packet objects | 1,000.9–1,002.0 ms | 9.3–12.3 µs |

The complete fail-fast slots took 36.8–38.5 µs. After the exhaustion probes, each 1 ms group delivered 192/192 fresh nominal samples. One stock boot met both 1 ms goals, and the fail-fast boots exceeded the jitter limit.

The 100 µs comparison ran without artificial exhaustion. In the first nominal slot, the median allocation interval fell from 38.13 µs over five stock sends to 2.18 µs over four fail-fast sends. One fail-fast boot reached the admission cutoff before sending. Median whole-call times were 81.6 µs with stock allocation and 79.3 µs with fail-fast allocation. Median time across the e1000 register write was 39.8 µs and 72.5 µs respectively. The groups ran sequentially, and the measured register-write interval varied between the groups. Both groups delivered 0/320 fresh nominal samples at 100 µs.

The audit checked 2,048 slots across the 16 WHPX boots. One separate TCG fail-fast boot passed both exhaustion probes with send times of 142.5 µs for the buffer pool and 20.8 µs for the packet pool. Two WHPX fail-fast functional boots and the default raw Ethernet regression passed. The fixture rejected an unexpected frame during exhaustion, a nonzero recovery output and a changed boot session in separate checks. Serial logs and audits are under `logs/soem-tx-pool`.

#### WHPX interrupt controller comparison

The SOEM launcher can require Hyper-V local APIC emulation with `--soem-whpx-irqchip on`. The default `off` uses QEMU's local APIC emulation. Both modes run the same Zephyr image and the same e1000 device model. The pinned WHPX backend rejects a required kernel irqchip if the local APIC API is unavailable, and it can enable nested virtualization when the host advertises it in this mode. [QEMU WHPX backend at e470268ff4](https://github.com/qemu/qemu/blob/e470268ff4/target/i386/whpx/whpx-all.c#L2934-L2993)

The comparison uses QEMU 11.1.0 on Windows, one vCPU, UDP loopback, busy-wait release, fail-fast transmit allocation, calibrated TSC probes and no added load. The runs alternate which mode boots first. Separate host-traced runs measure the fixture's request-read-to-reply-send-return time in Windows and audit the guest clock alignment. The guest's send-return-to-fresh-reply interval includes host-side work that occurs after the send returns, the emulated device and guest processing.

```powershell
$qemu = '.\build\lab\acrn-gate\qemu-11.1.0\qemu-system-x86_64.exe'
$common = @('--target', 'soem-timing', '--soem-qemu', $qemu, '--soem-accel', 'whpx', '--soem-transport', 'udp')
$probe = @('--soem-tx-no-wait', '--soem-tx-trace', '--soem-tx-clock', 'tsc')
$mode = 'off'
& $py .\tools\qemu\run.py @common @probe --soem-whpx-irqchip $mode --soem-period-us 100
& $py .\tools\qemu\run.py @common @probe --soem-whpx-irqchip $mode
& $py .\tools\qemu\run.py @common @probe --soem-whpx-irqchip $mode --soem-host-trace
```

Repeat each profile with `$mode = 'on'`, then reverse the order for the next pair. Archive the serial log and any JSON sidecars after each pair before repeating. Run `correlate_pdo.py` on the serial logs to check the slot grid and TSC calibration and summarize replies.

On 5 December 2026, the 100 µs comparison ran five pairs. Each mode delivered 0/320 fresh nominal samples and passed the fixture's zero-output recovery checks. Median first-slot send time was 63.7 µs with `off` and 53.1 µs with `on`. The corresponding median TSC intervals across the e1000 transmit tail register write were 50.2 and 43.0 µs. Each median covers five first-slot sends. The interval can include emulator service time and scheduling delays.

Three 1 ms pairs ran without the host sampler. Both modes delivered all 192 fresh nominal samples. With `on`, all three boots met the jitter limit below 10 µs. With `off`, one of three met it. Maximum nominal release errors across these runs were 9.5 µs with `on` and 18.1 µs with `off`. The sample is limited to an unloaded host, and the source of the jitter difference needs further measurement.

| 1 ms nominal measure | QEMU local APIC (`off`) | Hyper-V local APIC (`on`) |
| --- | ---: | ---: |
| Median time across e1000 transmit tail register write | 23.7 µs | 22.2 µs |
| Median time from send return to fresh reply | 329.7 µs | 310.1 µs |

Three additional 1 ms pairs ran with the host sampler. Each mode again delivered 192/192 fresh nominal samples. Two `off` boots and zero `on` boots met the jitter limit. Fixture turnaround medians were 42.5 µs with `off` and 41.0 µs with `on`. The guest's corresponding post-send medians were 304.8 and 292.7 µs. Each nominal phase had 64 alignment anchors with offset intervals 207–231 µs wide. These intervals cannot resolve where the difference between the guest medians arose. The jitter results changed between the two measurement setups.

All 22 timing boots passed the fixture's recovery checks and captured both phases. The analyzer audited 2,816 slots and 44 TSC calibrations. QEMU emitted `Ignoring request for interrupt vector 0` on all 11 `on` timing boots. Two separate functional boots per mode passed, and each second boot rejected a cached sample from the first. The default raw Ethernet regression passed. All captures used the emulated link, and physical timing still needs qualification. Logs and the audit are under `logs/soem-whpx-irqchip`.

#### Guest e1000 receive stages

The `--soem-rx-trace` build uses the calibrated TSC to record when e1000 entered the receive interrupt, saw a completed descriptor, and handed the packet to Zephyr. It then records when the RX worker processes the packet, when the AF_PACKET callback adds the clone to the socket FIFO, and when SOEM's socket read returns. Zephyr copies the packet control block to the clone, so the timestamps follow the frame SOEM actually reads. The socket hook copies the timestamps before releasing that clone. A rejected packet's timestamps are discarded with it. HPET still governs release, send admission, and reply acceptance.

The runner uses build-local copies of the e1000 driver, the network core, and the packet socket source. The probes run during the measured phases on the single-vCPU guest. The audit requires a complete ordered trace for every layer-matched reply, including wrong-working-counter replies. It requires empty rows for slots with no match. The per-stage medians use fresh samples, and any interrupt observed before send return contributes a signed interval. A reply the guest cannot match before cutoff has no per-packet breakdown in this capture.

```powershell
$qemu = '.\build\lab\acrn-gate\qemu-11.1.0\qemu-system-x86_64.exe'
$common = @('--target', 'soem-timing', '--soem-qemu', $qemu, '--soem-accel', 'whpx', '--soem-transport', 'udp')
$probes = @('--soem-tx-no-wait', '--soem-tx-trace', '--soem-tx-clock', 'tsc', '--soem-rx-trace')
& $py .\tools\qemu\run.py @common @probes --soem-whpx-irqchip off --repeat 3
& $py .\tools\qemu\run.py @common @probes --soem-whpx-irqchip on --repeat 3
& $py .\tools\qemu\run.py @common @probes --soem-whpx-irqchip off --soem-period-us 100 --repeat 3
& $py .\tools\qemu\run.py @common @probes --soem-whpx-irqchip on --soem-period-us 100 --repeat 3
```

On 12 December 2026, each WHPX mode delivered 192/192 fresh nominal samples at 1 ms on QEMU 11.1.0 over UDP loopback. Two of three boots with Hyper-V local APIC emulation met the nominal jitter target. The three boots with QEMU local APIC emulation exceeded it. Across both modes, the fault phases recorded 264 layer-matched replies, including 12 with a wrong working counter. The latter stayed out of the fresh-sample medians.

| 1 ms nominal receive interval, median | QEMU local APIC | Hyper-V local APIC |
| --- | ---: | ---: |
| Send return to guest interrupt entry | 119.2 µs | 100.5 µs |
| Interrupt entry to completed descriptor observed | 11.0 µs | 9.2 µs |
| Descriptor observed to driver handoff | 12.4 µs | 9.9 µs |
| Handoff to receive worker processing | 39.0 µs | 24.3 µs |
| Receive worker to socket FIFO | 56.7 µs | 41.7 µs |
| Socket FIFO to SOEM socket read return | 87.7 µs | 78.8 µs |
| Send return to SOEM socket read return | 345.5 µs | 283.5 µs |

The total is a per-packet median. The interval before guest interrupt entry can include fixture turnaround, QEMU device processing, and host scheduling. The interval after socket queueing includes socket wait and read overhead and can also include scheduling delays. These measurements identify where the guest saw the delay. Host, network device and scheduler timestamps are needed to split those intervals further.

The six 100 µs boots recorded no matching replies in either phase. Each mode delivered 0/192 fresh nominal samples. Across both periods, all 12 WHPX boots passed safe-output recovery and the analyzer checked 1,536 slots and 24 TSC calibrations. A separate 1 ms TCG boot delivered 64/64 nominal samples and missed the jitter target. Two uninstrumented SOEM functional boots and the default raw Ethernet regression passed. Captures and audits are under `logs/soem-e1000-receive`.

#### Late PDO replies at the guest descriptor

The `--soem-wire-trace` build records scheduled PDOs in the e1000 ISR after the driver observes a completed receive descriptor and before it allocates a Zephyr packet. Recording continues through safe-output recovery. The guest buffers up to 128 observations per phase and writes them to the serial log outside the release grid. This capture follows late replies without extending the cyclic socket poll or changing the send cutoff.

QEMU's `filter-dump` captures raw frames at the loopback network backend. The fixture sidecar supplies the expected request and reply bytes for each slot. The audit verifies the QEMU captures against those bytes and joins guest descriptor observations by output slot, datagram index, boot identifier and sequence. It checks the working counter and echoed identity and rejects missing evidence for socket matches. It projects guest descriptor timestamps onto the HPET grid using the bounds from adjacent TSC calibration anchors. Uncertainty across the cutoff is reported separately. The PCAP timestamps are unused. [QEMU network options](https://www.qemu.org/docs/master/system/invocation.html#network-options)

```powershell
$qemu = '.\build\lab\acrn-gate\qemu-11.1.0\qemu-system-x86_64.exe'
$common = @('--target', 'soem-timing', '--soem-qemu', $qemu, '--soem-accel', 'whpx', '--soem-transport', 'udp')
$probes = @('--soem-tx-no-wait', '--soem-tx-trace', '--soem-tx-clock', 'tsc', '--soem-rx-trace', '--soem-wire-trace')
& $py .\tools\qemu\run.py @common @probes --soem-whpx-irqchip off --repeat 2
& $py .\tools\qemu\run.py @common @probes --soem-whpx-irqchip off --soem-period-us 100 --repeat 4
& $py .\tools\qemu\run.py @common @probes --soem-whpx-irqchip on --soem-period-us 100 --repeat 4
```

On 12 December 2026, all ten WHPX boots captured both phases and verified safe-output recovery. The audit checked 1,280 slots across the two periods. At 100 µs, the fixture sent 12 nominal and 15 fault-phase replies over eight boots. All 27 appeared in the QEMU capture and at the guest descriptor. Each descriptor was observed after the 80 µs cutoff. Across the observed replies, the bounded lateness ranged from 79.4 to 539.0 µs. None was matched by SOEM before cutoff.

The two 1 ms control boots recorded 85 fixture replies in both QEMU and guest descriptor traces. Of those, 83 descriptors were observed before cutoff and two after it. The socket matched 79, leaving four with an on-time descriptor observation and no socket match. The fixture intentionally withheld two additional replies. The release and recovery logic inhibited subsequent active outputs after repeated misses, so the reply counts cover requests the fixture actually received.

The packet dump adds file I/O, and the driver probe adds work in the ISR. Both can affect the measured timing. These results establish when the guest observed a completed descriptor under instrumentation. The QEMU backend capture does not measure emulated descriptor writeback or interrupt assertion. A separate 100 µs boot passed the integrated audit and recorded three more late replies. Two functional SOEM boots and the default raw Ethernet regression passed. Captures and the audit are under `logs/soem-wire-trace`.

#### QEMU e1000 writeback and interrupt assertion

The Windows lab built a headless QEMU 11.1.0 from the same pinned revision as the previous WHPX runs. The optional model trace uses Windows QPC at entry to the e1000 receive function, before and after the successful descriptor-done status write, and just before QEMU raises the RX interrupt pin through `pci_set_irq`. The RX interrupt record identifies the range of pending traced receives, which can share one edge. The audit also reports receives for which the pin was already high or no RX edge was recorded. [Build and capture commands](QEMU_LAB.md#build-qemu-with-the-e1000-model-trace) · [Pinned e1000 source](https://github.com/qemu/qemu/blob/e470268ff446ec56728215a987ed166d5ed8fb64/hw/net/e1000.c)

Exact PCAP bytes establish which fixture replies reached QEMU's backend. The model trace uses the frame length and a 64-bit fingerprint to join model events to those replies. To compare host and guest clocks, the audit bounds their offset in each phase using two causal relationships. The guest enters the send path before the fixture receives the request. The model begins writing the descriptor-done bit before the guest can observe that bit. The phase calculation assumes a common clock rate over its sample window. The audit reports ambiguous cutoff comparisons and signed interrupt-to-observation bounds. A shared or previously asserted interrupt can service multiple descriptors, so the pin timestamp alone does not identify the entry time of the guest ISR.

On 12 December 2026, the audit checked 1,536 slots over 12 instrumented WHPX boots. These runs used one vCPU, a local UDP fixture and no added CPU load. All boots completed safe-output recovery.

| Period | WHPX kernel irqchip | Boots | Fixture replies | e1000 ingress after cutoff | Writeback after cutoff | Guest descriptor observation after cutoff | Socket matches |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 100 µs | Off | 4 | 13 | 11 | 11 | 13 | 0 |
| 100 µs | On | 4 | 15 | 13 | 14 | 15 | 0 |
| 1 ms | Off | 2 | 199 | 0 | 0 | 1 | 198 |
| 1 ms | On | 2 | 146 | 0 | 0 | 0 | 144 |

At 100 µs, the e1000 model received 24 of 28 replies after the 80 µs cutoff. It began descriptor writeback after cutoff for 25 replies. The other four ingress comparisons and three writeback comparisons were uncertain. From model ingress through descriptor completion, the same-clock measurement took 0.3–13.7 µs. The fixture's send-start-to-model-ingress interval was 26.1–137.5 µs. Eighteen replies could be associated with an RX pin assertion 0.4–43.4 µs after writeback. The pin was already high for the other ten. The 89.6–195.3 µs phase clock bounds leave the difference between pin assertion and guest observation unresolved at that scale.

The four 1 ms boots recorded 256/256 fresh nominal slots. The fixture intentionally withheld four fault-phase replies. Of 345 emitted replies, two reached the guest descriptor before cutoff without a socket match and one reached it after cutoff. The e1000 model completed 344 writes before cutoff. The remaining writeback comparison was uncertain.

The trace includes clock reads, frame fingerprinting and file output and can affect timing. With the model events disabled in the same QEMU build, four 100 µs boots delivered zero fresh nominal samples and two 1 ms boots delivered 128/128. Two SOEM functional boots and the default raw Ethernet regression passed. The standalone audit accepted all 19 new timing captures, including the initial smoke run and trace-disabled controls, and the ten prior wire captures. The new logs and audits are under `logs/soem-e1000-model`.

The transmit measurements below cover time from the guest register write to the fixture's request read. Physical interrupt routing and timing remain open.

#### QEMU e1000 transmit and fixture delivery

The WHPX model trace timestamps the TDT handler, the beginning and end of QEMU's network send call, and completion of the handler's transmit work. These timestamps and the fixture's completed request read use Windows QPC. The TSC build prints the absolute guest timestamps it already takes before and after the TDT register write. The audit checks every scheduled guest TDT write against a single model event and a PCAP-verified fixture request. The handler runs within the guest MMIO bracket, so its timestamps constrain the host-to-guest clock offset for the configured WHPX run. The audit intersects those bounds across the phase and combines them with receive-side bounds for reply comparisons. [Capture commands](QEMU_LAB.md#build-qemu-with-the-e1000-model-trace) · [Pinned QEMU WHPX implementation](https://github.com/qemu/qemu/blob/e470268ff446ec56728215a987ed166d5ed8fb64/target/i386/whpx/whpx-all.c)

On 12 December 2026, eight 100 µs boots produced 30 scheduled requests and replies across the two WHPX interrupt controller modes. The 80 µs cutoff had passed for 20 requests when the fixture read them. Two arrived before cutoff and eight had ambiguous ordering. QEMU began its network send call before cutoff for 25 requests, after cutoff for two and at an uncertain time for three. All 30 replies reached the e1000 receive handler after cutoff. The median phase clock uncertainty narrowed from 117.8 µs using receive-side anchors alone to 26.4 µs with the TDT anchors.

| 100 µs transmit stage | Median | Range |
| --- | ---: | ---: |
| Guest TDT write bracket | 51.3 µs | 21.0–435.1 µs |
| QEMU TDT handler work | 32.6 µs | 10.3–99.8 µs |
| QEMU handler entry to network send call | 0.6 µs | 0.2–1.6 µs |
| QEMU network send call | 31.2 µs | 9.7–96.3 µs |
| QEMU network send entry to fixture request read | 56.4 µs | 14.7–126.8 µs |
| QEMU network send return to fixture request read | 24.6 µs | 2.0–55.2 µs |

The network call includes QEMU's packet filters, the PCAP file write and the loopback backend. Its duration and fixture delivery can overlap because the fixture runs on a separate thread. The measurement covers the instrumented process and leaves the packet filter and Windows socket costs combined. The time outside the handler within the guest TDT bracket also includes the MMIO exit and return and the model log emission.

All 402 scheduled requests in the four 1 ms controls reached the fixture before the 800 µs cutoff. The guest recorded 255/256 fresh nominal samples, and one of four boots met both nominal timing goals. The fixture withheld four fault-phase replies. The guest observed 397 of the 398 emitted replies before cutoff and matched 393. The 1 ms model network call took a median 18.9 µs, and the clock offset intervals were 18.0–24.4 µs wide.

The audit checked 1,536 slots across the 12 boots and verified safe-output recovery in every boot. It rejected removed or duplicated TDT records, multi-frame TDT writes, impossible timestamp order and a missing fixture record. The initial smoke boot, a receive-only model capture, two functional SOEM boots and the default raw Ethernet regression passed. Results and replay logs are under `logs/soem-e1000-model-tx`.

#### PCAP capture and Windows UDP send

The optional network-stage probe follows the e1000 transmit buffer through QEMU's PCAP filter and UDP backend on the sending thread. It uses Windows QPC around the capture work, the filter's `writev` call and the UDP send wrapper. The e1000 handler logs these timestamps after the network call returns. The audit joins the record to the same TDT transmission and fixture request, checks the byte counts and requires the PCAP write and UDP send to occur in order within the network call. [Capture commands](QEMU_LAB.md#build-qemu-with-the-e1000-model-trace) · [Pinned PCAP filter](https://github.com/qemu/qemu/blob/e470268ff446ec56728215a987ed166d5ed8fb64/net/dump.c) · [Pinned UDP backend](https://github.com/qemu/qemu/blob/e470268ff446ec56728215a987ed166d5ed8fb64/net/dgram.c)

On 12 December 2026, eight 100 µs WHPX boots produced 26 scheduled requests across the two interrupt controller modes. The UDP send took longer than the PCAP filter for every request. At UDP send entry, 16 requests were ahead of the 80 µs cutoff, one was after it and nine were uncertain. By fixture read, 20 requests had passed cutoff, two were ahead of it and four were uncertain. All 26 replies reached the guest after cutoff.

| 100 µs transmit interval | Median | Range |
| --- | ---: | ---: |
| PCAP filter | 14.1 µs | 3.5–36.3 µs |
| PCAP `writev`, within the filter | 12.3 µs | 3.1–32.3 µs |
| PCAP filter exit to UDP send entry | 0.3 µs | 0.1–1.0 µs |
| Windows UDP send | 30.8 µs | 5.6–76.7 µs |
| UDP send entry to fixture read | 48.3 µs | 9.1–144.0 µs |
| UDP send return to fixture read | 25.2 µs | −13.1–86.9 µs |

The fixture read two requests before the sender returned, so the UDP send and fixture delivery intervals can overlap. These measurements include time during which Windows can preempt either thread. A capture-disabled control and fixture wake-up measurements would help assess the effect of packet capture on deadlines and attribute the remaining delay.

Across four 1 ms control boots, all 349 requests reached the fixture before cutoff. The median PCAP filter took 7.8 µs and the median UDP send took 15.5 µs. The guest accepted 256/256 fresh nominal samples. All four boots exceeded the nominal jitter limit.

The 12 network-stage boots used one vCPU, local UDP and no added CPU load. They verified safe-output recovery in all 24 phases. The audit rejected missing or duplicated network-stage records, short PCAP and UDP writes, and impossible timestamp order. The initial smoke capture, a transmit capture with the new network events disabled, two functional SOEM boots and the raw Ethernet regression passed. Logs are under `logs/soem-e1000-model-net`.

#### PCAP-disabled control and fixture readiness

The Windows UDP fixture records QPC immediately before its readiness wait, when `select` returns a readable socket and when it has read and checked the frame. The audit joins those observations to QEMU's UDP send and classifies their timing against the guest cutoff using the TDT clock bounds. Readiness is the first observation in the fixture process after `select` returns. The interval to that observation can include socket delivery and scheduling delays. The subsequent read interval includes the Python timeout-mode `recv` path and frame-length validation. Both capture modes use the same fixture probe. [Capture commands](QEMU_LAB.md#build-qemu-with-the-e1000-model-trace)

With capture disabled, QEMU starts without the PCAP filter. The fixture sidecar declares the mode, and the audit checks full UDP sends, requires zero PCAP timestamps and byte counts in the model trace, and pairs each scheduled request with the e1000 transmit fingerprint. It pairs fixture reply bytes with model writeback fingerprints and checks the corresponding guest descriptor's output, index, session, sequence, WKC and echo. The capture-enabled control also verifies the frames against the PCAP file.

On 12 December 2026, the lab ran adjacent capture-on and capture-off boots for each period and WHPX interrupt-controller mode, reversing capture order across pairs. Each boot used one vCPU, UDP loopback, fail-fast transmit allocation and no added CPU load. The 100 µs profile included eight pairs, split evenly between the two interrupt-controller modes. All 26 replies with capture enabled and all 29 replies with capture disabled reached e1000 after cutoff. Both modes delivered 0/512 fresh nominal samples.

| 100 µs interval, median | PCAP enabled, 26 requests | PCAP disabled, 29 requests |
| --- | ---: | ---: |
| QEMU network submission to UDP send entry | 12.4 µs | 0.5 µs |
| UDP send | 23.7 µs | 37.7 µs |
| Full QEMU network call | 36.6 µs | 39.8 µs |
| UDP send entry to fixture readiness | 42.8 µs | 60.2 µs |
| Fixture readiness to frame read | 15.6 µs | 22.3 µs |

The median submission-to-UDP interval decreased in all eight pairs when capture was disabled. The full network call decreased in three pairs. With capture disabled, 21 of 29 requests entered the UDP send before the 80 µs cutoff. At fixture readiness, one request was before cutoff, 23 were after and five had overlapping timing bounds. For the 19 capture-disabled requests whose fixture wait checkpoint preceded UDP send entry, the median time from UDP entry to readiness was 76.2 µs and the median time from readiness to read was 32.0 µs. These observations leave host scheduling and socket delivery within the measured interval. The run sizes also reflect how many slots transmitted before the guest inhibited further outputs.

The four 1 ms pairs delivered 256/256 fresh nominal samples in each capture mode. One of four boots in each mode also met the nominal jitter limit. Across nominal and fault phases, the fixture read all 751 requests before cutoff and deliberately withheld eight replies. The guest observed 741 of the 743 replies at its first descriptor checkpoint before cutoff, and four of those 741 never matched at the SOEM socket. These cases provide starting points for tracing the guest receive worker and packet socket.

The 24 paired boots produced 3,072 audited slots and verified safe-output recovery in all 48 phases. Offline replay also accepted 61 earlier capture-enabled logs and rejected missing or contradictory capture files, incomplete UDP sends, unexpected PCAP activity and invalid readiness timestamps. A capture-disabled smoke boot without the readiness probe also missed the 100 µs deadline on all observed replies. The raw Ethernet regression passed. The first functional SOEM run passed one boot and failed the second when the fixture received an AL-status read while it expected an AL-control write during recovery. A two-boot repeat passed both boots, including the previous-boot sample check. Artifacts and replay output are under `logs/soem-pcap-control`.

#### Guest receive paths for unmatched PDO replies

The optional guest probe links each scheduled PDO descriptor to a bounded record that follows the packet through the e1000 handoff, Zephyr RX worker, AF_PACKET FIFO and SOEM. The packet control block carries the record identifier through cloning. Its descriptor timestamp also has to match before a checkpoint can update the record. The guest records the pre-enqueue and post-dequeue checkpoints, early discard locations and whether SOEM accepted, rejected or expired the read. The trace distinguishes reads by the original slot, a later slot or a wait outside the scheduled grid. All records are printed after the phase, and the audit rejects missing records, descriptor overflow, inconsistent checkpoints and outcomes that disagree with the existing SOEM socket trace. [Capture commands](QEMU_LAB.md#build-qemu-with-the-e1000-model-trace)

On 12 December 2026, ten 1 ms WHPX boots produced 854 observed replies, including 853 whose first guest descriptor was definitely before cutoff. Ten of those 853 went unmatched. The profiles used one vCPU, UDP loopback and no added load across both WHPX interrupt-controller modes. Eight boots ran with PCAP disabled and two with it enabled.

| Outcome for the ten replies | Replies |
| --- | ---: |
| The original SOEM wait dequeued the reply and rejected it at its deadline | 5 |
| A later scheduled slot dequeued the reply and rejected it as a mismatch | 1 |
| A recovery wait dequeued the reply and rejected it as a mismatch | 4 |

Three of the ten misses reached the RX worker before cutoff and crossed the pre-enqueue checkpoint after cutoff. Three crossed the pre-enqueue checkpoint before cutoff and were dequeued after cutoff. For the other four, the dequeue timing bounds overlapped cutoff and SOEM's deadline check recorded expiration. Seven misses occurred in the fault phase. The three nominal misses occurred in one boot, which delivered 26/64 fresh samples. Across all ten boots the nominal profile delivered 601/640 fresh samples, and one boot met the combined freshness and jitter goal.

The four 100 µs boots delivered 0/256 fresh nominal samples. All 11 observed replies reached the guest descriptor after cutoff and recovery waits later rejected them as mismatches. Every observed descriptor in the 14-boot series reached a socket dequeue. There were no recorded allocation, clone, stack or socket-copy drops in those boots. The audit verified 1,792 slots and safe-output recovery in all 28 phases. These are results for the instrumented guest. The added timestamp reads and the probe's short interrupt locks can affect the timing.

The earlier wire trace passed a TCP loopback smoke boot, and the new path probe passed a second TCP boot using PCAP without the model trace. Both functional SOEM boots and the raw Ethernet regression passed. Offline replay accepted 86 earlier captures. The audit rejected missing and duplicate path rows, the wrong descriptor key, reversed checkpoints, a missing dequeue and socket outcomes or wait identifiers that contradicted the guest match. Artifacts and replay output are under `logs/soem-guest-rx-path`.

#### SOEM receive polling and remaining slot budget

The optional probe records one row per slot after each phase. It stores the effective SOEM deadline, the remaining whole microseconds from the initial HPET check, TSC checkpoints for wait entry and exit and the first and last nonblocking socket calls. It also counts empty reads and rejected frames and records what ended the wait. The audit ties accepted and expired scheduled replies to the socket checkpoint, checks the initial budget against the calibrated TSC interval and uses those bounds to compare socket activity with the effective deadline. The queue checkpoint precedes FIFO insertion. The measurements include the cost of the extra TSC checkpoints. [Capture commands](QEMU_LAB.md#build-qemu-with-the-e1000-model-trace)

On 12 December 2026, 16 WHPX boots ran with one vCPU, UDP loopback, PCAP disabled and no added CPU workers. The audit checked 2,048 slots across both interrupt-controller modes. Safe-output recovery completed in all 32 phases.

| Profile | Boots | Fresh nominal samples | Boots meeting both nominal timing goals |
| --- | ---: | ---: | ---: |
| 1 ms, IRQchip off | 5 | 320/320 | 0 |
| 1 ms, IRQchip on | 5 | 320/320 | 2 |
| 100 µs, IRQchip off | 3 | 0/192 | 0 |
| 100 µs, IRQchip on | 3 | 0/192 | 0 |

At 1 ms, seven replies with descriptors observed before cutoff went unmatched. All seven were in fault-phase slot 10, after the injected slot-8 overrun and skipped slot 9. In every case the send returned before the effective deadline.

| What the original SOEM wait did | Replies |
| --- | ---: |
| Made no socket call because the initial HPET check was 17–136 µs past the deadline | 4 |
| Made one empty call before the pre-enqueue checkpoint and exited after cutoff | 2 |
| Made its first call 32–43 µs after cutoff and expired the reply that it dequeued | 1 |

In three of the four no-call cases, the wait entry checkpoint still preceded the deadline. In the two empty-call cases, the last socket return was 198–209 µs and 292–305 µs before cutoff, respectively. One of those replies reached the pre-enqueue checkpoint before cutoff, and recovery later consumed both. A separate unloaded smoke boot had a nominal slot-47 miss with the same no-call pattern. Its initial HPET check was 2 µs late and the next slot rejected the earlier reply. These checkpoints locate the gaps between send return, the first budget check and the next socket call. Host scheduler events and finer guest checkpoints would help identify which operations or scheduling intervals consumed that time.

At 100 µs, all 18 scheduled receive waits had used their budget by the initial check and made no socket call. TSC bounds placed 15 of the 18 send returns after the effective deadline. All 18 observed reply descriptors were after cutoff. The tested 100 µs profile has a 20 µs receive guard, leaving at most 80 µs from slot release to receive cutoff.

Four exploratory 1 ms boots with three CPU workers delivered 256/256 fresh nominal samples. Three fault-phase replies had on-time descriptors and went unmatched. Two waits had no initial budget and one began its first socket call after cutoff. The TCP capture with PCAP, two functional SOEM boots and the raw Ethernet check also passed. Offline replay accepted all 22 new captures and 103 earlier captures. The audit rejected eight corrupt traces covering missing or duplicate rows, inconsistent timing or call accounting and an outcome that contradicted the socket match. Evidence is archived under `logs/soem-guest-rx-poll`.

#### Timing stages under Windows CPU load

```powershell
& $py .\tools\qemu\run.py --target soem-timing --clean --repeat 5
& $py .\tools\qemu\run.py --target soem-timing --soem-load-workers 3 --repeat 5
& $py .\tools\qemu\run.py --target soem-timing --soem-load-workers 6 --repeat 5
```

Each load profile starts ordinary Windows processes that repeatedly run PBKDF2-SHA256 while each guest runs. Workers start after compilation and stop after each boot, with a 60 second lifetime limit. Each process can occupy one logical CPU. The baseline uses no added workload, and the loaded runs use the same guest binary and QEMU configuration. Loaded serial logs include the worker count in the filename. The runner attempts every requested boot and reports a failing exit status when any capture is invalid.

The guest's `PDO STAGES` trace measures entry to the release wait, the HPET polling gap that straddles a busy-wait release, preparation before `sendto`, time in `sendto`, time from its return to the socket read of the matching reply, and time from that read to slot completion. A duration of `-1` indicates an unobserved boundary. The poll gap can distinguish a late entry into the wait from a gap between consecutive guest clock reads. It cannot identify which guest or host activity delayed those reads. The fixture reports its own receive-to-send time using the Windows performance counter. That time excludes the path before the fixture reads the complete request and after its send returns. The guest HPET and Windows counter are analyzed within their respective clock domains.

On 3 December 2026 the Windows lab exposed three physical cores and six logical CPUs on the i7-13650HX. The audit checked 1,536 slot records from the 12 complete instrumented boots. It verified the fixed release grid, deadline and WKC checks, and that the measured stages summed to the slot duration whenever a reply was accepted.

| CPU workers | Valid captures | Fresh nominal slots in valid captures | Nominal slots skipped | Worst nominal start error, including skips | Nominal boots meeting both timing goals |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 0 | 5/5 | 320/320 | 0 | 0.233 ms | 1 |
| 3 | 4/5 | 206/256 | 7 | 6.844 ms | 1 |
| 6 | 3/5 | 102/192 | 52 | 28.516 ms | 0 |

In the baseline, all 22 nominal release errors of at least 10 µs crossed the release between two HPET reads. With six workers, 55 of 56 such slots reached the wait after their release. The longest cascade started with an on-time release and a 50.4 µs `sendto` call. The fixture handled that request in 30.8 µs after reading it. The guest finished the slot after 29.515 ms without accepting a matching reply, and the next release was already 28.516 ms late. At six workers, the 95th-percentile nominal send and matching-receive durations were 90.6 µs and 186.9 µs where observed, and the fixture took 45.5 µs at the 95th percentile to handle a request. Those distributions exclude unobserved stages, including skipped and inhibited work. The timeline locates where the outliers surfaced. A host scheduling trace would be needed to identify descheduling of the QEMU or fixture threads.

The three-worker run had one timeout before the first EtherCAT result. Two six-worker boots failed fault-phase recovery when no initial AL-status reply was matched. The guest kept outputs locally inhibited and could not verify the remote state in those runs. The 24 recoveries in complete runs took 1.222–2.922 ms. The aggregate logs are `soem-timing-stages-baseline.log`, `soem-timing-stages-load3.log` and `soem-timing-stages-load6.log`. The individual serial logs include the invalid boots. A preliminary six-worker run stopped at its first invalid boot and is archived under `logs/soem-timing-initial-load6`.

The functional SOEM suite passed three clean-build boots and the standalone raw Ethernet check passed. Both instrumented tick-sleep boots captured valid traces and missed the timing goals. The same trace audit passed for their 256 slot records. These runs are recorded in `soem-timing-stages-functional.log`, `raw-ethernet-timing-stages.log` and `soem-timing-stages-sleep.log`.

The NIC port rejects mismatched EtherCAT length, index, command and address, among other header checks. These timing captures used 16 indexes. The later PDO rotation covers 240 indexes on the wire, and the simulated slave now returns the application sample sequence. A reply identical in all observable fields remains ambiguous after reuse. Physical qualification still needs an explicit response-lifetime bound and a review of the target device's available freshness checks. [PDO index rotation](#pdo-wire-index-rotation) · [Application sample sequence](#pdo-application-sample-sequence)

#### Correlating guest stalls with Windows thread progress

```powershell
0, 3, 6 | ForEach-Object {
  $repetitions = if ($_ -eq 6) { 10 } else { 5 }
  & $py .\tools\qemu\run.py --target soem-timing --soem-host-trace --soem-load-workers $_ --repeat $repetitions
}
$logs = Join-Path $lab 'logs'
Get-ChildItem -LiteralPath $logs -Filter 'soem-timing*-host-??.log' | ForEach-Object {
  & $py .\tools\qemu\correlate_pdo.py $_.FullName
}
```

Windows Performance Recorder returned `0xc5585011` when enabling CPU profiling from the current session and left no recording active. The QEMU runner's opt-in trace samples cumulative `QueryThreadCycleTime` counters for the named single TCG vCPU thread and the fixture's native thread. A separate process requests one sample per millisecond and records before and after timestamps around the counter reads. Its sampler thread runs one Windows priority step above normal to improve coverage under contention. The observer adds host work. Flat counter intervals show a lack of measured CPU progress. Scheduler events are needed to distinguish ready, blocked and preempted intervals. [Windows thread cycle counter](https://learn.microsoft.com/en-us/windows/win32/api/realtimeapiset/nf-realtimeapiset-querythreadcycletime) · [Windows thread priority](https://learn.microsoft.com/en-us/windows/win32/api/processthreadsapi/nf-processthreadsapi-setthreadpriority) · [Windows scheduler events](https://learn.microsoft.com/en-us/windows/apps/trace-processing/tutorial)

The runner stores packet and counter sidecars next to each `-host` guest log. For a matched slot, the guest began its send before the fixture read the complete request, and the fixture began its reply before the guest read it. Each pair bounds the offset from guest HPET nanoseconds to the host performance counter while the VM runs. The analyzer intersects the bounds within each phase. With no pairs in one phase, it can use the other phase's offset for the same uninterrupted VM boot and labels the source. It reports inconsistent bounds as unresolved. It measures counter overlap only within the host interval common to every allowed offset. Recovery records include the initial AL-status read's index, send attempts and return timestamp. The fixture records duplicate requests and which replies it completed, including during failed exchanges. [QEMU virtual clock implementation](https://github.com/qemu/qemu/blob/v10.0.2/system/cpu-timers.c)

| CPU workers | Complete captures | Fresh nominal slots in complete captures | Worst nominal start error, including skips |
| ---: | ---: | ---: | ---: |
| 0 | 5/5 | 317/320 | 0.662 ms |
| 3 | 5/5 | 239/320 | 13.071 ms |
| 6 | 7/10 | 236/448 | 30.168 ms |

An independent audit checked 2,368 slots, including the emitted phases of invalid boots, against the fixed release grid and the WKC and deadline rules. No complete run met both timing goals. In six-worker boot 8, slot 24 returned after 31.166 ms without a matching reply. The fixture had completed its send at least 30.956 ms before the guest returned, and the vCPU's cycle counter stayed flat for at least 29.703 ms within the slot's post-send interval. Six-worker boot 5 also showed 27.657 ms of flat vCPU counter during a 29.079 ms gap between guest HPET polls. The first series with a normal-priority sampler reproduced a 29.071 ms receive stall, but its samples were too sparse under load to locate a flat vCPU interval. The repeat runs localize much of the delay to a lack of measured vCPU progress. The scheduler state and any additional delay inside QEMU's packet path remain unresolved.

Six-worker boot 3 failed discovery validation before the PDO timing phases. In boot 4 the initial AL-status read after the nominal phase timed out, and in boot 6 it timed out after the fault phase. The fixture saw one request and completed its reply in both cases, with zero ignored retransmissions. The guest returned without a matched reply after 18.358 ms and 6.948 ms from the first send, respectively. Those windows contained at least 16.890 ms and 4.663 ms of flat vCPU counter. The boot 6 correlation uses its nominal phase's clock bounds because the fault phase had no matched PDO replies. Local output inhibition held and remote SAFE-OP remained unverified in the two failed recoveries.

The final evidence is in `soem-host-load0.log`, `soem-host-load3.log`, `soem-host-load6.log`, `soem-host-correlation.log` and the adjacent guest and JSON traces. The first series is archived under `logs/soem-host-normal-priority`. The three functional SOEM boots and raw Ethernet regression passed, with logs in `soem-host-functional.log` and `soem-host-raw.log`.

The lab links SOEM under its GPLv3 option and keeps the dependency outside the original OpenRT64 source. Before distributing the linked firmware, review the corresponding source and notice requirements for the entire build. [Pinned SOEM licence](https://github.com/OpenEtherCATsociety/SOEM/blob/304d1c05eab77dc0d426f1a5cf09c8cc7dc03713/LICENSE.md)
