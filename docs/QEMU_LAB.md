# QEMU periodic workload lab

## Build and run

Use the current Windows x64 installation with PowerShell, Git, and 7-Zip. The setup defaults to `%ProgramFiles%\7-Zip\7z.exe`. Pass `-SevenZip` with the full path if 7-Zip is elsewhere. Downloads, the local west workspace, builds and logs live under `build\lab` by default. If that path contains spaces, set `OPENRT64_LAB_DIR` to a writable directory without spaces, such as `D:\OpenRT64-QEMU-Lab`. Zephyr 4.4.1 passes some of its own include paths to GCC without quotes. Run these commands from the source directory.

```powershell
# Set $env:OPENRT64_LAB_DIR first if the default lab path contains spaces.
$lab = if ($env:OPENRT64_LAB_DIR) { $env:OPENRT64_LAB_DIR } else { '.\build\lab' }
.\tools\qemu\setup.ps1
& (Join-Path $lab 'venv\Scripts\python.exe') .\tools\qemu\run.py --clean --repeat 5
```

The default run includes the stock sample, 1 ms and 100 µs guests, control and raw Ethernet. Use `--target smoke` or `--target periodic` to select a single guest. The GPLv3 SOEM loopback guest runs separately with `--target soem`. Use `--target soem-timing` to capture scheduled PDO exchanges. Add `--soem-sleep-release` to compare Zephyr tick sleeps with HPET busy waiting or `--soem-load-workers N` to start N CPU-bound Windows processes during each timing boot. Serial logs are saved under `logs` in the selected lab directory. The periodic guests report each case and exit using QEMU's debug-exit device. The runner requires ten pass markers, including the shared-memory channel restart case, and the correct exit code for each periodic guest. [Channel restart tests](COMPONENT_LAB.md#shared-memory-channel-restart) · [Scheduled PDO tests](COMPONENT_LAB.md#scheduled-pdo-exchange-at-1-ms)

Add `--soem-host-trace` to a SOEM timing run to collect Windows thread-cycle samples and loopback packet timestamps in separate JSON files. Use `tools/qemu/correlate_pdo.py` with the matching `-host` serial logs to compare the clocks and summarize stalls. [Host trace and analysis](COMPONENT_LAB.md#correlating-guest-stalls-with-windows-thread-progress)

With `--soem-accel whpx`, select `--soem-whpx-irqchip on` to require Hyper-V local APIC emulation for a SOEM boot. The default `off` selects QEMU's local APIC emulation. Both modes share the guest build, and `on` adds `-irqchip-on` to the capture names. Use the reply summary from `correlate_pdo.py` to compare guest send-return-to-fresh-reply times and, with host traces, fixture request-to-reply times. [WHPX interrupt controller comparison](COMPONENT_LAB.md#whpx-interrupt-controller-comparison)

Use `--soem-transport tcp` or `--soem-transport udp` with `--target soem` or `--target soem-timing` to compare the host loopback links while keeping the emulated e1000 and guest image the same. Explicit selections add `-tcp` or `-udp` to the capture name. The default remains TCP with its original capture names. [Loopback comparison](COMPONENT_LAB.md#tcp-and-udp-loopback-comparison)

Add `--soem-tx-trace` to `--target soem-timing` to measure the guest's e1000 transmit path. The separate `-tx` build adds guest clock reads and writes a `PDO TX` record for each slot. Use `tools/qemu/correlate_pdo.py` to audit and summarize these records. Run without this option for timing comparisons without the extra guest probes. [Guest transmit stages](COMPONENT_LAB.md#guest-e1000-transmit-stages)

Pair `--soem-tx-trace` with `--soem-tx-clock tsc` to use the x86 timestamp counter for the transmit probes. The `-tx-tsc` build keeps HPET for the release grid and deadlines. The runner checks each phase's calibration and verifies that the inner TSC call can fit inside the outer HPET send interval. [TSC transmit probes](COMPONENT_LAB.md#lower-overhead-tsc-transmit-probes)

Add `--soem-rx-trace` to the TSC timing build to follow accepted e1000 replies from the receive interrupt to SOEM's AF_PACKET socket read. The `-rx` build uses Zephyr's packet control block to carry timestamps through the socket clone. The runner audits each packet's timestamps with the phase's existing TSC calibration. [Guest receive stages](COMPONENT_LAB.md#guest-e1000-receive-stages)

Add `--soem-wire-trace` to the RX build to capture QEMU loopback frames and guest RX descriptor observations, including replies received after the slot cutoff. Each `-wire` serial log has a `.pcap` capture and a `.fixture.json` sidecar. The runner audits the three files together. Keep their basenames the same when archiving them. [Late reply results](COMPONENT_LAB.md#late-pdo-replies-at-the-guest-descriptor)

### Build QEMU with the e1000 model trace

Use a separate [MSYS2 UCRT64 build environment](https://www.qemu.org/docs/master/devel/build-environment.html#windows) for the patched QEMU. In that shell, set `checkout` to the OpenRT64 path as seen by MSYS2. The lab used a portable MSYS2 installation inside the lab directory.

```sh
checkout='/c/Users/Vaibhav Gaikwad/Desktop/ProjectsUsingAI/OpenRT64'
lab=/d/OpenRT64-QEMU-Lab/qemu-e1000-trace
pacman -S --needed make bison flex diffutils git \
    mingw-w64-ucrt-x86_64-{gcc,glib2,pixman,pkgconf,ninja,python,python-pip,meson}
mkdir -p "$lab"
cd "$lab"
git init source
git -C source -c core.autocrlf=false fetch --depth=1 https://github.com/qemu/qemu.git e470268ff446ec56728215a987ed166d5ed8fb64
git -C source -c core.autocrlf=false checkout --detach FETCH_HEAD
git -C source apply --unidiff-zero "$checkout/tools/qemu/e1000-model-trace.patch"
# Omit the install-tree symlinks for the local build and copy the firmware below.
sed -i '/^meson.add_postconf_script(find_program.*symlink-install-tree.py/d' source/meson.build
mkdir -p build-headless
cd build-headless
../source/configure --target-list=x86_64-softmmu --without-default-features \
    --enable-whpx --enable-tcg --enable-pixman --disable-docs --disable-fdt \
    --disable-werror --python=/ucrt64/bin/python.exe
ninja qemu-system-x86_64.exe
mkdir -p share
cp -r ../source/pc-bios/. share/
```

Run from the OpenRT64 root in PowerShell. Point the first `PATH` entry to the UCRT64 directory that built QEMU so it can load its runtime DLLs.

```powershell
$env:OPENRT64_LAB_DIR = 'D:/OpenRT64-QEMU-Lab'
$qemuLab = "$env:OPENRT64_LAB_DIR/qemu-e1000-trace"
$env:PATH = "$qemuLab/msys64/ucrt64/bin;$env:PATH"
$py = "$env:OPENRT64_LAB_DIR/venv/Scripts/python.exe"
$qemu = "$qemuLab/build-headless/qemu-system-x86_64.exe"
& $py .\tools\qemu\run.py --target soem-timing --soem-qemu $qemu --soem-accel whpx `
    --soem-transport udp --soem-period-us 100 --soem-tx-no-wait --soem-tx-trace `
    --soem-tx-clock tsc --soem-rx-trace --soem-wire-trace --soem-model-trace
```

The `-model` serial log has a fourth sidecar, `.e1000.log`. Keep all four files for offline analysis with `tools/qemu/correlate_pdo.py`. The capture uses Windows QPC for device model timestamps and checks them against the loopback fixture and guest descriptor observations. The trace patch targets the pinned QEMU source and retains the upstream e1000 file's LGPL terms.

Add `--soem-model-tx-trace` to the WHPX command to capture the e1000 transmit descriptor tail register (TDT) handler and QEMU's network send. The patched QEMU must list `e1000_openrt64_tx` in `-trace help`. The option adds `-tx` to the model log basename and uses the same four files. The runner checks every scheduled guest TDT write against the captured request and its fixture record. Omit `--soem-period-us 100` for the 1 ms control. [Transmit timing results](COMPONENT_LAB.md#qemu-e1000-transmit-and-fixture-delivery)

Pair `--soem-model-net-trace` with `--soem-model-tx-trace --soem-transport udp` to time the PCAP filter, its `writev` and the Windows UDP send for each scheduled request. Rebuild the patched QEMU so `-trace help` lists `e1000_openrt64_net`. The same four capture files use a `-net` suffix in the basename. Packet capture stays enabled for the byte-for-byte audit. [PCAP and UDP send results](COMPONENT_LAB.md#pcap-capture-and-windows-udp-send)

Use `--soem-fixture-wait-trace` to record the time immediately before the fixture calls `select`, after it sees the socket is readable and after it receives and validates the Ethernet frame. Use `--soem-no-pcap` to omit the QEMU capture filter. Both require `--soem-model-net-trace`. The commands below use the PowerShell setup above and keep the guest and fixture probes the same in both capture modes.

```powershell
$trace = @('--target', 'soem-timing', '--soem-qemu', $qemu, '--soem-accel', 'whpx',
    '--soem-transport', 'udp', '--soem-period-us', '100', '--soem-tx-no-wait',
    '--soem-tx-trace', '--soem-tx-clock', 'tsc', '--soem-rx-trace', '--soem-wire-trace',
    '--soem-model-trace', '--soem-model-tx-trace', '--soem-model-net-trace', '--soem-fixture-wait-trace')
& $py .\tools\qemu\run.py @trace
& $py .\tools\qemu\run.py @trace --soem-no-pcap
```

Use `--soem-whpx-irqchip on` on both boots for the in-hypervisor interrupt controller and set the period to `1000` for the 1 ms profile. Alternate capture order across pairs and archive each pair before the next. The runner adds `-wait` and `-no-pcap` to the respective log basenames. With capture disabled, keep the serial log, `.fixture.json` and `.e1000.log` together for offline replay with `correlate_pdo.py`. The fixture sidecar declares the capture mode and the audit requires UDP send records, e1000 writeback evidence for observed guest descriptors and zero PCAP activity. Time to the readiness checkpoint can include Windows scheduling delay. [Capture control and fixture readiness](COMPONENT_LAB.md#pcap-disabled-control-and-fixture-readiness)

Add `--soem-rx-path-trace` to a wire trace to follow each observed PDO descriptor through the guest receive path, including replies that never matched their original slot. This command uses the PowerShell setup above, the 1 ms profile and the model trace with PCAP disabled.

```powershell
& $py .\tools\qemu\run.py --target soem-timing --soem-qemu $qemu --soem-accel whpx `
    --soem-transport udp --soem-tx-no-wait --soem-tx-trace --soem-tx-clock tsc --soem-rx-trace `
    --soem-wire-trace --soem-rx-path-trace --soem-model-trace --soem-model-tx-trace `
    --soem-model-net-trace --soem-no-pcap --repeat 4
```

The build and logs add `-rx-path`. Keep the same wire sidecars for offline replay. `correlate_pdo.py` prints an `rx_path_miss` line for each unmatched slot whose first descriptor was definitely before cutoff, including the last checkpoint before cutoff, the terminal outcome and which wait consumed the reply. The queue checkpoint is just before the FIFO put. [Guest receive paths for unmatched PDO replies](COMPONENT_LAB.md#guest-receive-paths-for-unmatched-pdo-replies)

Add `--soem-rx-poll-trace` to that command to also record when the cyclic SOEM wait entered and left, its effective deadline and initial HPET budget, and the first and last nonblocking socket calls. The build and logs add `-rx-poll`. The audit prints per-phase wait outcomes and an `rx_poll_miss` line for each unmatched reply whose descriptor was observed before cutoff. The line relates the queue checkpoint to the socket calls and uses the trace's TSC-to-HPET bounds for deadline comparisons. Repeat with `--soem-whpx-irqchip on` and `--soem-period-us 100` to compare configurations. Keep the same sidecars for replay. [SOEM receive polling results](COMPONENT_LAB.md#soem-receive-polling-and-remaining-slot-budget)

Add `--soem-tx-socket` to the TSC build to measure packet allocation and copying inside Zephyr's AF_PACKET path. The `-tx-tsc-socket` build adds four checkpoints using a build-local copy of Zephyr's network context source. [Packet socket transmit stages](COMPONENT_LAB.md#packet-socket-transmit-stages)

Use `--soem-tx-no-wait` to try fail-fast allocation for nonblocking raw packet sends. Add `--soem-tx-pool-test` to a timing run to exercise full transmit buffer and packet pools before the measured phases. Run the pool test with and without the fail-fast option to compare the allocation policies. [Transmit pool exhaustion](COMPONENT_LAB.md#transmit-pool-exhaustion)

## Windows-to-Zephyr control console

After lab setup, start a disposable Zephyr control guest from PowerShell.

```powershell
$lab = if ($env:OPENRT64_LAB_DIR) { $env:OPENRT64_LAB_DIR } else { '.\build\lab' }
$py = Join-Path $lab 'venv\Scripts\python.exe'
& $py .\tools\qemu\run.py --target control --control-console
```

The console connects over the loopback COM2 lab link. Use `status` to read the guest tick rate and 1 ms release counter, `get-period` to read the telemetry period, and `get-count` to read its sample counter. `set-period MS` accepts whole milliseconds from 10 to 1000. Settings persist for the current guest. Each new demo starts at 100 ms. `exit`, end of input, and Ctrl+C close the guest. The guest log is `logs/control-console.log`.

For scripted use, pipe one command per line. Invalid input ends a scripted session with an error. A lost or invalid write acknowledgment ends the session with an unknown outcome. Each write is submitted once.

```powershell
@('status', 'get-period', 'set-period 250', 'get-period', 'get-count', 'exit') |
  & $py .\tools\qemu\run.py --target control --control-console
```

[Live console test](COMPONENT_LAB.md#windows-control-console) and [signed-driver guest qualification](COMPONENT_LAB.md#windows-guest-qualification).

## Live IVSHMEM control lab

The launcher uses the normal Zephyr SDK and a separate Windows QEMU build with user networking. It boots Alpine 3.24.4 in RAM, installs QEMU and the C compiler inside Alpine, then runs the IVSHMEM-enabled Zephyr guest under Linux QEMU. The Windows QEMU 11.1.0 build used for UEFI preflight has the required network backend. The SDK's bundled Windows QEMU 10.0.2 lacks that backend. [Windows QEMU build and prior preflight](WINDOWS_HOSTED_LAB.md#xen-uefi-and-tpm-preflight-on-the-second-workstation)

Place the Alpine ISO and its `boot/vmlinuz-virt` and `boot/initramfs-virt` files in the same media directory. The launcher verifies the pinned ISO SHA-256. If those files are already staged for the UEFI lab, reuse that directory. [Alpine 3.24.4 virtual image](https://dl-cdn.alpinelinux.org/alpine/v3.24/releases/x86_64/alpine-virt-3.24.4-x86_64.iso)

```powershell
$media = Join-Path $lab 'alpine-ivshmem-media'
New-Item -ItemType Directory -Path $media -Force | Out-Null
$iso = Join-Path $media 'alpine-virt-3.24.4-x86_64.iso'
Invoke-WebRequest -UseBasicParsing -Uri 'https://dl-cdn.alpinelinux.org/alpine/v3.24/releases/x86_64/alpine-virt-3.24.4-x86_64.iso' -OutFile $iso
7z.exe x $iso "-o$media" boot/vmlinuz-virt boot/initramfs-virt
$windowsQemu = '.\build\lab\acrn-gate\qemu-11.1.0\qemu-system-x86_64.exe'
& (Join-Path $lab 'venv\Scripts\python.exe') .\tools\qemu\ivshmem.py $media --windows-qemu $windowsQemu --clean --repeat 5
```

The launcher stages the SDK, peer and guest images on a read-only disk image. Alpine uses its RAM filesystem for the test backing files. Each iteration tests a client replacement while Zephyr stays up and then restarts Zephyr while the client and backing file stay live. It also checks telemetry configuration, cancellation of a held telemetry write on client replacement, and ordered replies when the client resumes draining a full queue. The combined console log is `ivshmem-live/alpine-ivshmem.log` under the selected lab directory.

## Configuration and test method

| Component | Pinned configuration |
| --- | --- |
| Zephyr | v4.4.1, commit `1f6485eca25431b5ff27ce9a754218c9e559bbbb`, `qemu_x86_64/atom` |
| Cross-toolchain | Zephyr SDK 1.0.1, x86-64 GNU GCC 14.3.0 and binutils 2.43.1 |
| Emulator | QEMU 10.0.2 bundled with the SDK, single-threaded TCG, q35 and 32 MiB guest RAM |
| Host build tools | Portable CPython 3.12.12, west 1.5.0, CMake 4.1.2, Ninja 1.13.0 and the pinned [Python requirements](../tools/qemu/requirements.txt) |
| Periodic guest | One vCPU, instruction-counted virtual clock, tickless Zephyr HPET clock at 10,000 ticks/s, application warnings treated as errors |

The stock sample uses the board's two-vCPU default. The periodic guest uses one vCPU so the order of preemption and inheritance can be checked on a single scheduler. QEMU loads the guest from split ELF images via the board's multiboot method. Both guests run with no network adapter and no attached disk. The emulator uses TCG on the existing Windows host. [Zephyr board documentation](https://docs.zephyrproject.org/latest/boards/qemu/x86_64/doc/index.html) · [Zephyr SDK release](https://github.com/zephyrproject-rtos/sdk-ng/releases/tag/v1.0.1) · [QEMU instruction counting](https://www.qemu.org/docs/master/devel/tcg-icount.html)

The test schedules 24 releases per run from a fixed epoch, spaced 10 ticks apart. A job finishes on time if it completes by the next slot. A slot that reaches its deadline before starting is recorded as skipped. The test reads release, start and completion ticks into static storage and writes the trace after the workload. A nominal job performs a 20 µs busy wait. In the fault case, slot 4 performs a 3,500 µs busy wait in guest time. Later releases retain the original phase.

The preemption test uses a semaphore to make a higher-priority thread runnable while a lower-priority thread is executing. The priority-inheritance test makes a high-priority thread wait on a mutex owned by a low-priority thread, then makes a competing medium-priority thread runnable. The expected order is the boosted owner, the mutex waiter, the medium-priority thread, and the owner after its base priority is restored. [Zephyr scheduler](https://docs.zephyrproject.org/latest/kernel/services/scheduling/index.html) · [Zephyr mutex priority inheritance](https://docs.zephyrproject.org/latest/kernel/services/synchronization/mutexes.html)

## Milestone 2 test report

Verified on 1 December 2026 on the Windows 11 Pro i5-14400 host described in [HARDWARE_REQUIREMENTS.md](HARDWARE_REQUIREMENTS.md).

| Check | Observed result |
| --- | --- |
| Stock Zephyr build and boot | Printed the v4.4.1 boot banner and `Hello World! qemu_x86_64/atom`. |
| Nominal 1 ms execution | 24 completed slots, zero late, zero skipped, zero early. Recorded start matched the expected tick for all 24. |
| Injected overrun | 21 on-time completions, one late completion at slot 4, two skipped slots at 5 and 6, and zero early. Slot 7 started five ticks after its release and finished by its deadline. Slot 8 resumed on the original release grid. |
| Preemption | Low recorded before the semaphore signal, high ran, and low resumed. Serial event order `1,2,3`. |
| Priority inheritance | The owner inherited priority 1 from the high-priority waiter and returned to priority 5 after unlock. The medium-priority thread ran after the waiter. Serial event order `4,5,6,7`. |
| Clean rebuild and repeated boots | Both applications built from scratch. The stock guest booted and the periodic guest passed on five consecutive boots. An independent check of all 240 trace rows confirmed slot indexing, the release grid, deadline classification and the synchronization event order. |

The build output is in `build\lab\logs\clean-build-and-run.log`. The Windows build emits the expected upstream empty-segment warnings when splitting the multiboot image. The stock sample also emits Zephyr's test-only random-generator warning. Separate `dtc` validation was unavailable on this host. Zephyr generated the device tree and both images built and booted. The periodic guest uses a 100 µs trace resolution and QEMU virtual time. It establishes release and scheduler behavior in the emulator. Physical jitter, TSC-deadline delivery, firmware stalls and physical core ownership remain unmeasured.

### Audit existing periodic captures

With the lab Python and logs already available, replay both periodic profiles from PowerShell.

```powershell
$logs = Get-ChildItem (Join-Path $lab 'logs') -Filter 'periodic-*.log'
& $py .\tools\qemu\audit_periodic.py $logs.FullName
```

Use one serial file per boot. The auditor prints the trace resolution, observed start error, maximum release-to-completion time, and early, late, and skipped slot indexes for each phase. It returns 0 for a passing schedule, 1 for a valid trace that fails the workload expectations, and 2 for missing or inconsistent capture data. The default `run.py` periodic targets apply the same audit on each new capture. [Offline replay results](COMPONENT_LAB.md#offline-periodic-trace-audit)

## Licence evidence

The lab source and scripts are MIT. The runtime uses Apache-2.0 Zephyr and SDK-provided Picolibc, which carries file-level permissive notices. QEMU uses GPLv2 with component-specific terms. The SDK bundles GNU tools with their own notices, and the GCC Runtime Library Exception applies where the licensed runtime files specify it. The setup downloads dependencies separately and preserves their upstream files. [Zephyr terms](https://github.com/zephyrproject-rtos/zephyr/blob/v4.4.1/LICENSE) · [Picolibc notices](https://github.com/picolibc/picolibc/blob/main/COPYING.picolibc) · [QEMU terms](https://github.com/qemu/qemu/blob/master/COPYING) · [GCC runtime exception](https://www.gnu.org/licenses/gcc-exception-3.1.html)

The native CMake tool is BSD-3-Clause, Ninja and west are Apache-2.0, and CPython uses PSF terms with bundled component notices. The portable Python distribution and Python wheels include separate build or packaging notices. 7-Zip is a host extraction tool with its documented LGPL, BSD and unRAR terms. No third-party binary is added to OpenRT64 source. [CMake licensing](https://cmake.org/licensing/) · [Ninja terms](https://github.com/ninja-build/ninja/blob/master/COPYING) · [west terms](https://github.com/zephyrproject-rtos/west/blob/main/LICENSE) · [CPython terms](https://docs.python.org/3.12/license.html) · [Portable Python notices](https://github.com/astral-sh/python-build-standalone/blob/main/LICENSE) · [7-Zip terms](https://www.7-zip.org/license.txt)
