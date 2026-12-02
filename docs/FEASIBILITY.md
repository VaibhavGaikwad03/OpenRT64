# OpenRT64 feasibility

## Findings

**Proceed with the software lab. Physical deployment and hard real-time capability are unqualified.** This host has the CPU topology and advertised VMX/EPT, timer and VT-d capabilities needed to investigate a static partition. Its onboard PCIe Ethernet and separate USB network connection make dedicated Ethernet plausible using existing hardware. The current Windows boot has active Microsoft virtualization and VBS. A parallel native Windows and independently privileged RT kernel in the same boot is unsupported by the documented interfaces reviewed. The supported direction to evaluate is Windows and an independent RTOS guest under a single platform-owning hypervisor.

| Question | Disposition | Evidence still needed |
| --- | --- | --- |
| Can development continue on the installed Windows with no hardware changes? | Yes. The detector, Zephyr component suite and nested Xen HVM lab ran. ACRN's APIC gate fails in WSL2 KVM. | Keep physical timing and Windows 11 guest qualification separate. See [Windows-hosted alternatives](WINDOWS_HOSTED_LAB.md) and [component tests](COMPONENT_LAB.md). |
| Can Windows and an independent RTOS coexist on this board? | Plausible with static partitioning. | Boot both under one selected hypervisor and demonstrate disjoint pCPUs, APIC routing, memory and device ownership with no RT CPU overcommit. |
| Can the installed Windows remain usable without reinstalling? | Yes for the native boot and software lab. Reusing the same installation for simultaneous use is conditional. | Boot and exercise an approved clone in a VM with guest storage, TPM, graphics, network, activation, recovery and required VBS. Original disk is excluded from the VM qualification. |
| Can this solution keep the current native VBS session while independently claiming physical cores? | No documented public path was identified. A production guest's security behavior is a separate qualification requirement. | Record the intended physical Secure Boot trust chain and prove guest security. |
| Can it meet a 1 ms period with maximum release jitter below 10 us? | Credible engineering target. | Physical measurements under defined interference, root-cause evidence for outliers and credible timing bounds. |
| Can it meet a 100 us period with maximum release jitter below 1 us? | High-risk target. Firmware and shared hardware tails can dominate this budget. | Separate acceptance campaign and defensible bounds at 100 us, including end-to-end device behavior if in scope. |
| Can it run EtherCAT with no purchases? | Software integration and synthetic testing are feasible. Physical operation requires an already-owned bus and a qualified driver for the onboard NIC. | Verify the Realtek isolation/driver, any required firmware licence, topology and real slave availability. |

The published ACRN hardware list includes select industrial Alder Lake platforms and release notes mention Raptor Lake real-time SKUs. It does not qualify this Gigabyte/i5-14400 pairing. The ACRN Windows guest tutorial verifies Windows 10 Enterprise LTSC. The Zephyr x86-64 QEMU board is documented as lacking an active maintainer, a support risk to track when pinning the RTOS. [ACRN supported hardware](https://projectacrn.github.io/latest/reference/hardware.html) · [ACRN v3.2 support notes](https://projectacrn.github.io/latest/release_notes/release_notes_3.2.html) · [ACRN Windows tutorial](https://projectacrn.github.io/3.2/tutorials/using_windows_as_user_vm.html) · [Zephyr QEMU x86-64](https://docs.zephyrproject.org/latest/boards/qemu/x86_64/doc/index.html)

## Milestone 1 test report

**Host** Gigabyte H610M D3H WIFI DDR4, BIOS F5, i5-14400, Windows 11 Pro build 26300, active Microsoft hypervisor. **Date** 1 December 2026. **Build** MinGW-w64 GCC 16.2.0, MSYS2 UCRT64, C++17, optimized and warnings treated as errors. The executable is PE x86-64 and its imported DLLs are Windows system libraries.

| Check | Result |
| --- | --- |
| Build and native Windows report | Passed, exit 0. The tool enumerated all 16 group/logical IDs and their CPUID APIC IDs, 6 P-cores and 4 E-cores, timers, UEFI tables and the PCIe and USB Ethernet devices. |
| Cross-check against Windows providers and vendor specs | Windows CIM agreed on CPU model, 10 cores, 16 logical processors and hypervisor presence. Device Guard and Secure Boot queries reported running VBS and disabled Secure Boot. Windows physical adapters and PnP matched the PCI/USB IDs. Intel's VT-x/EPT/VT-d specification is consistent with a Microsoft hypervisor filtering VMX from the current CPUID view. |
| Report behavior when queries fail | Passed with injected CIM, Secure Boot access and NetAdapter failures. CPU and firmware results remained available and affected queries reported `unknown`. Empty provider and Secure Boot-enabled cases were also exercised with mocks. |
| Native parsing and Ethernet classification | Passed with the live ACPI MADT, a missing table signature and synthetic DMAR records covering valid, truncated and invalid lengths. PCI Ethernet identifiers matched, while Wi-Fi, truncated and non-PCI identifiers were excluded. |
| Privileged, alternate-host and multi-group testing | The real host run used an elevated token and one processor group. Alternate hosts, physical non-elevated sessions and actual multi-group systems remain untested. |
| QEMU, guest boot, networking and latency | No kernel or hypervisor code in this milestone. The available tool paths did not contain QEMU. Windows guest migration, IOMMU assignment, EtherCAT and timing measurements are pending. |

Build and run instructions are in [README.md](../README.md). Host observations and interpretation are in [HARDWARE_REQUIREMENTS.md](HARDWARE_REQUIREMENTS.md).

## Evidence for a release claim

A static partition can remove Windows scheduling from the RT core. Firmware SMM/SMIs, microcode and architectural events, package thermal or frequency changes, shared cache/memory/PCIe contention, interrupt bursts and hypervisor exits can still add delay. Firmware stalls can be visible in timestamp gaps even with normal interrupts masked. Treat each finding as an engineering limit on a specified system configuration. A measured maximum from a finite run supports an observation about that run. Establish a hard real-time bound only with a defensible upper bound for every material interruption and workload cost. If a dominant firmware or platform stall cannot be bounded, document the hard real-time claim as blocked and preserve the measured results. [Linux hardware latency detector](https://kernel.org/doc/html/latest/trace/hwlat_detector.html) · [Linux timerlat methodology](https://docs.kernel.org/trace/timerlat-tracer.html) · [ACRN real-time VM latency guidance](https://projectacrn.github.io/latest/tutorials/rtvm_performance_tips.html)
