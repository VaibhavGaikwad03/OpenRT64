# OpenRT64 development handoff

Handoff updated on 5 December 2026 after the TCP and UDP EtherCAT loopback comparison. The original baseline tests ran on 1 December 2026. The linked reports hold the detailed evidence and reproduction instructions.

## Goal and constraints

OpenRT64 targets a free, open-source hard real-time extension alongside Windows 11 on the existing workstation. The deployment architecture under evaluation uses a platform-owning hypervisor, a Windows guest, and a Zephyr RTOS guest with a whole physical core reserved for it. Preserve the eventual dedicated PCIe Ethernet and SOEM EtherCAT path. The timing objectives are a 1 ms cycle with jitter below 10 µs, then 100 µs with jitter below 1 µs, with zero missed deadlines in a defined and validated operating envelope.

Develop from the installed Windows system using existing hardware, free tools and documented interfaces. Changes to VBS, Hyper-V or security settings require explicit approval. The current scope prohibits partition, EFI and Windows boot configuration changes. Use file-backed lab images and test experimental kernel, hypervisor and driver work in QEMU before physical deployment. Compile and test each milestone, and record failures and unverified claims. [Architecture](ARCHITECTURE.md) · [Real-time design](REALTIME_DESIGN.md) · [Risks](RISKS.md)

## What is in the workspace

| Location | Implementation and evidence |
| --- | --- |
| [Windows detector](../tools/hwprobe/report.ps1) | Read-only hardware and firmware inventory using public Windows APIs, CPUID and built-in queries. Tested on the i5-14400 desktop. [Host inventory](HARDWARE_REQUIREMENTS.md) |
| [Zephyr periodic lab](../rtos/periodic/src/main.c) and [watchdog](../rtos/src/watchdog.c) | Absolute 1 ms and 100 µs release grids, deadline accounting, preemption, mutex inheritance, IRQ events, bounded memory and queue behavior, and a timer-based watchdog. Nine checks passed on five native-Windows QEMU TCG boots per profile. A separate audit checked 480 trace records. [Component results](COMPONENT_LAB.md) |
| [C/C++ SDK](../sdk/include/openrt64/wire.h), [shared-memory channel](../sdk/include/openrt64/channel.h) and [control guest](../rtos/control/src/main.c) | Fixed-size frames, bounded rings, restart recovery and configurable diagnostic telemetry. The Windows peer exposes `get-period`, `get-count` and `set-period`. A write with a lost acknowledgment reports an unknown outcome so the operator can read back the setting. Live Windows-to-Zephyr mapping remains open. [Windows telemetry commands](COMPONENT_LAB.md#windows-telemetry-commands) · [Telemetry backpressure](COMPONENT_LAB.md#telemetry-dispatch-under-backpressure) |
| [Zephyr SOEM guest](../rtos/soem/src/main.c), [raw Ethernet guest](../rtos/raw_ethernet/src/main.c) and [SOEM Linux fixture](../tools/soem/run.py) | The Zephyr guest links pinned SOEM v2.0.0. QEMU verified sample freshness using the boot identifier and sequence, including cached samples from the previous guest boot. It also verified warm socket reopen with retained index history, bounded receive draining and zero-output recovery. Windows stress runs showed a 31.166 ms packet stall, and kernel scheduling and physical timing remain unqualified. [Full guest restart](COMPONENT_LAB.md#pdo-freshness-after-a-full-guest-restart) · [Socket reopen](COMPONENT_LAB.md#pdo-recovery-after-socket-reopen) · [Windows thread trace](COMPONENT_LAB.md#correlating-guest-stalls-with-windows-thread-progress) |
| [ACRN gate](../tools/qemu/vmx_gate.py) and [Xen runner](../tools/qemu/xen_wsl.py) | WSL2 QEMU/KVM exposed VT-x and EPT and failed the ACRN gate because APIC-access and x2APIC-mode virtualization were absent. ACRN was never booted. Xen booted a BIOS HVM probe and pinned Zephyr to vCPU 2 in a disjoint virtual pool. Zephyr completed only 4/24 and 3/24 nominal 1 ms slots on time. [Partitioning results](WINDOWS_HOSTED_LAB.md) |

The native QEMU timing results use emulator time. Physical whole-core ownership, interrupt routing, IOMMU and Realtek NIC isolation, an independent watchdog, Windows 11 guest security and image reuse, and physical worst-case latency are unqualified. GitHub Actions is an untested remote ACRN preflight candidate. VMware nesting, internal-disk ACRN boot and the other options are covered in the [Windows-hosted alternatives report](WINDOWS_HOSTED_LAB.md).

## Reproduce the baseline

From the OpenRT64 root in PowerShell, run the following. If the default lab path contains spaces, set `OPENRT64_LAB_DIR` to a writable directory without spaces before setup. The SDK test uses MinGW-w64 GCC and G++ on PATH. [QEMU setup](QEMU_LAB.md#build-and-run)

```powershell
$lab = if ($env:OPENRT64_LAB_DIR) { $env:OPENRT64_LAB_DIR } else { '.\build\lab' }
.\tools\qemu\setup.ps1
$py = Join-Path $lab 'venv\Scripts\python.exe'
& $py .\tools\qemu\run.py --clean --repeat 5
& $py .\tools\qemu\run.py --target soem --clean --repeat 5
& $py .\tools\sdk\test_ring.py
```

The workspace on the original machine is `C:\Users\ADMIN\Desktop\Vaibhav\POCs\OpenRT64`. The disposable WSL2 distro `OpenRT64-Lab` was retained in a stopped state at handoff. Its virtual disk, pinned downloads and extracted images are under `build/lab`. That directory is ignored and may be absent from a copied workspace. Rebuild local dependencies as needed using [QEMU setup](QEMU_LAB.md) and the [WSL2 and Xen reproduction steps](WINDOWS_HOSTED_LAB.md).

Original logs include `build/lab/logs/windows-components-final.log`, `trace-audit.log`, `sdk-ring.log`, `soem-test.log`, and the individual guest logs in the same directory. The WSL2 capability output and Xen runs are under `build/lab/acrn-gate`, including `wsl-kvm-apicv.log`, `xen-hvm-smoke.log`, `xen-zephyr-first.log` and `xen-zephyr-smoke.log`. ACRN gate exit 1 is expected on the tested WSL2 stack. The Xen BIOS smoke passes. The optional Xen Zephyr timing run returns exit 1 after collecting the failure and shutting down cleanly.

## Continue development

1. **Xen functional integration.** The EFI probe passed standalone QEMU controls for UEFI boot and a TPM 2.0 command. Run the new Xen HVM probe on a host with nested KVM before using a disposable Windows 11 image. The current i7 workstation has no WSL2 and its native QEMU TCG and WHPX CPU probes returned `VMX=0`. The previous 1 ms timing failures remain open. [Preflight and reproduction](WINDOWS_HOSTED_LAB.md#xen-uefi-and-tpm-preflight-on-the-second-workstation)
2. **Windows-to-RTOS transport.** Zephyr exchanged frames and verified telemetry backpressure and standalone commands through a live IVSHMEM BAR in Alpine. The native Windows peer passed client replacement, server restart and telemetry commands over a local shared-file mapping. The lab's `ivshmem-windows-qualification.iso` bundles the offline-verified Looking Glass B7 driver, current peer and tested qualification script. Bind the driver in a disposable Windows 11 x64 guest on an IVSHMEM-capable hypervisor, then run the scripted mapping, restart and telemetry checks against live BAR2. A disposable Windows 11 image was unavailable for that run. [Windows guest qualification](COMPONENT_LAB.md#windows-guest-qualification) · [Driver preflight](COMPONENT_LAB.md#windows-ivshmem-driver-preflight)
3. **Resolve the remaining PDO timing and response validity risks.** QEMU verified warm socket reopen and rejected previous-boot samples while priming SAFE-OP. Both scheduled profiles enforce an absolute transmit and receive cutoff. WHPX reduced 100 µs first-slot preparation in the matching TCG comparison. With WHPX, switching the fixture to UDP still yielded zero fresh nominal samples across five 100 µs boots. The first send returned after the 80 µs cutoff with either link in all ten boots. Measure packet preparation and e1000 transmit completion separately within the guest send path. Determine the deployed holdoff from the target NIC and link response lifetime, and qualify hardware queue draining, full restart and rearm across NIC or link reset. Check whether the target slave can bind a freshness indicator to its sample. Correlate kernel context switches with the existing traces when an authorized CPU profiling session is available. The current WPR session was denied. Keep SOEM's GPLv3 distribution terms visible. [Loopback comparison](COMPONENT_LAB.md#tcp-and-udp-loopback-comparison) · [WHPX comparison](COMPONENT_LAB.md#windows-hypervisor-platform-comparison) · [Full guest restart](COMPONENT_LAB.md#pdo-freshness-after-a-full-guest-restart)
4. **ACRN and physical qualification.** Resume ACRN only after a QEMU guest passes the relevant VMX, EPT and APIC checks and the remaining requirements for the selected ACRN release and scenario. Physical deployment also needs an approved recoverable boot path and validation of dedicated cores, interrupts, IOMMU, NICs and timing. [Preflight criteria](PARTITIONING_LAB.md#resume-criteria) · [Roadmap](DEVELOPMENT_ROADMAP.md)
