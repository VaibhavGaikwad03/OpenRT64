# OpenRT64

OpenRT64 is an open-source project investigating hard real-time execution alongside Windows 11 on the same x86-64 computer. The project includes a read-only Windows hardware capability detector and a Zephyr lab with 1 ms and 100 µs release profiles, watchdog fault injection, a control protocol, and raw Ethernet.

For a fresh development session, start with the [development handoff](docs/HANDOFF.md).

## Architecture decision

Use Zephyr x86-64 in QEMU on the existing Windows installation. ACRN remains a deployment candidate with Windows 11 and the RTOS in separate guests, a whole physical core reserved for the RTOS, and a dedicated PCIe Ethernet controller. Xen HVM in WSL2 is the working Windows-hosted partitioning lab. Physical assignment, hardware passthrough, guest security, Windows image reuse and real-time timing remain qualification gates.

The host inventory found an Intel Core i5-14400 with 6 P-cores, 4 E-cores and 16 logical processors, plus a Realtek PCIe Ethernet controller and a separate TP-Link USB Ethernet adapter. The current Windows session reports Microsoft Hyper-V, running VBS and disabled Secure Boot. The DMAR firmware table advertises interrupt remapping, with active hardware behavior and NIC isolation still unknown.

## Build and run the detector

Use Windows 11 x64, Windows PowerShell and an x86-64 MinGW-w64 GCC compiler on `PATH`. The build was verified with MSYS2 UCRT64 GCC 16.2.0. Run these commands from the project root.

```powershell
.\tools\hwprobe\build.ps1
.\tools\hwprobe\report.ps1
```

The build creates `build\openrt64-hwprobe.exe`. Run `report.ps1` for the complete report. The native program reads Win32 topology, CPUID, firmware tables and PCI device properties. The wrapper adds Secure Boot, VBS, Windows inventory and physical network-adapter information using built-in queries. Secure Boot may require an elevated terminal. Inaccessible or unavailable values are reported as `unknown`. The detector requires no driver installation and performs no boot, firmware, security, or disk configuration changes.

CPUID describes what this Windows session can see. For example, the VMX bit is clear on this host while the active Microsoft hypervisor is reported. Intel lists VT-x and EPT for the physical processor. The tool reports the observed CPUID result and leaves privileged VMX controls, IOMMU state and active interrupt routing unknown. [Intel processor specifications](https://www.intel.com/content/www/us/en/products/sku/236788/intel-core-i5-processor-14400-20m-cache-up-to-4-70-ghz/specifications.html) · [Microsoft hypervisor discovery](https://learn.microsoft.com/en-us/virtualization/hyper-v-on-windows/tlfs/feature-discovery)

## Status

| Capability | Status |
| --- | --- |
| Architecture comparison and Windows detector | Implemented. Detector built and tested on the current host. |
| Periodic release, deadline accounting, preemption, priority inheritance, IRQ events and bounded memory | Tested on single-vCPU Zephyr under QEMU TCG at both release rates. |
| Watchdog | Timer-backed fault notification and a late-heartbeat latch tested under load in QEMU. Independent hardware watchdog qualification is pending. |
| Windows diagnostics and C/C++ SDK | Status queries tested over QEMU serial. The frame codec and bounded ring passed Zephyr and Windows tests, including live exchange between two Windows processes. Cross-VM mapping and the production management API are pending. |
| Raw Ethernet and SOEM | Zephyr SOEM v2.0.0 discovered a synthetic slave on emulated e1000 and exchanged fixed one-byte PDOs in OP. Sustained reply loss inhibited application outputs and triggered SAFE-OP recovery. Physical Realtek NIC and slave testing remain open. |
| ACRN in the Windows-hosted QEMU lab | Blocked by missing guest APIC virtualization controls even with WSL2 KVM. |
| Xen in the Windows-hosted QEMU lab | BIOS HVM and pinned Zephyr boot tested with disjoint virtual CPU pools. The nested guest failed the 1 ms timing suite. |
| Physical core reservation, timer and interrupt routing | Physical qualification is pending. |
| 1 ms cycle with jitter below 10 us, then 100 us with jitter below 1 us | Engineering targets. Zero missed deadlines is an acceptance criterion for the defined workload and operating conditions. |

## Run the QEMU lab

From the project root, use Windows PowerShell with Git and 7-Zip available. Setup uses the SDK's bundled QEMU. If the default `build\lab` path contains spaces, set `OPENRT64_LAB_DIR` to a writable lab directory without spaces.

```powershell
$lab = if ($env:OPENRT64_LAB_DIR) { $env:OPENRT64_LAB_DIR } else { '.\build\lab' }
.\tools\qemu\setup.ps1
& (Join-Path $lab 'venv\Scripts\python.exe') .\tools\qemu\run.py
```

The runner builds and boots Zephyr's stock sample, both periodic profiles, a diagnostic control guest and a raw Ethernet guest. Use `--clean --repeat 5` for a clean build and five boots of each periodic profile. The GPLv3 SOEM guests run separately with `--target soem` for functional tests or `--target soem-timing` for a 1 ms PDO trace. The control and Ethernet fixtures use loopback only. [QEMU lab](docs/QEMU_LAB.md) · [Component tests](docs/COMPONENT_LAB.md)

To try live Windows-to-Zephyr control after setup, run the command below and enter `status`, `get-period`, `set-period 250`, and `get-period` to read the new setting. Enter `exit` to shut down the demo guest. [Control console](docs/QEMU_LAB.md#windows-to-zephyr-control-console)

```powershell
& (Join-Path $lab 'venv\Scripts\python.exe') .\tools\qemu\run.py --target control --control-console
```

## Documentation

- [Architecture decision and alternatives](docs/ARCHITECTURE.md)
- [Feasibility and milestone 1 test report](docs/FEASIBILITY.md)
- [Hardware requirements and host inventory](docs/HARDWARE_REQUIREMENTS.md)
- [QEMU periodic workload and milestone 2 test report](docs/QEMU_LAB.md)
- [ACRN partitioning preflight and blocker](docs/PARTITIONING_LAB.md)
- [WSL2, VMware, Xen, remote Linux and internal boot results](docs/WINDOWS_HOSTED_LAB.md)
- [RTOS services, SDK, control path and Ethernet test report](docs/COMPONENT_LAB.md)
- [Real-time design and timing acceptance](docs/REALTIME_DESIGN.md)
- [Development roadmap and dependency licences](docs/DEVELOPMENT_ROADMAP.md)
- [Risks and stop conditions](docs/RISKS.md)

Original milestone sources and documentation use the [MIT licence](LICENSE).
