# ACRN partitioning lab preflight

**ACRN is blocked on the tested Windows-hosted paths.** QEMU TCG completed a guest boot with VMX hidden. The WHPX mode that booted the probe also hid VMX. The WHPX mode that requests nested virtualization stopped before the probe ran. Both the native Hyper-V control guest and the later WSL2 QEMU/KVM guest exposed VMX and EPT but lacked two APIC virtualization controls required by the ACRN release used in the upstream QEMU/KVM recipe. The [Windows-hosted alternatives report](WINDOWS_HOSTED_LAB.md) records the WSL2 measurements and the working Xen HVM experiment.

No ACRN, Zephyr-under-ACRN or Windows 11 guest was run. The existing Zephyr-only QEMU lab passed the nominal, injected-overrun, preemption and priority-inheritance tests again after the preflight. The preflight did not change Windows boot, firmware, VBS, Secure Boot or optional features. QEMU used local disposable images. The temporary Hyper-V control guest used a file-backed disk and was removed after the test.

## Test environment

Tests ran on 1 December 2026 on the i5-14400 Windows 11 Pro host described in [HARDWARE_REQUIREMENTS.md](HARDWARE_REQUIREMENTS.md). Hyper-V and VBS were active. Windows listed the Windows Hypervisor Platform optional component as disabled, while the public WHP API was callable and returned success. This observation does not establish the cause of the QEMU vCPU failure.

The test retained the SDK-bundled QEMU 10.0.2 and unpacked QEMU 11.1.0 alongside it under `build\lab\acrn-gate`. The newer version includes a WHPX path that requests nested virtualization when the host advertises it and WHPX uses the in-kernel interrupt controller. [QEMU 11.1.0 release](https://www.qemu.org/2026/08/11/qemu-11-1-0/) · [WHPX implementation in QEMU 11.1.0](https://github.com/qemu/qemu/blob/v11.1.0/target/i386/whpx/whpx-all.c)

The upstream ACRN QEMU recipe was tested on Ubuntu with KVM, ACRN v3.0, and QEMU 4.2.1. It uses q35, KVM's split interrupt controller, explicit VMX/APIC virtualization features and an emulated Intel IOMMU with interrupt remapping. Its shared-CPU smoke scenario is a starting point. An OpenRT64 lab would still need a scenario that reserves a whole virtualized core for the Zephyr guest. [ACRN QEMU/KVM instructions](https://projectacrn.github.io/3.3/tutorials/acrn_on_qemu.html) · [ACRN scenario overview](https://projectacrn.github.io/3.0/getting-started/overview_dev.html)

## Observed results

| Case | Result |
| --- | --- |
| SDK QEMU 10.0.2, TCG, `qemu64,+vmx` | The boot sector ran and read `VMX=0`. With `enforce`, QEMU rejected the requested VMX feature before boot. |
| SDK QEMU 10.0.2, WHPX, default or userspace interrupt controller | QEMU reported `WHPX: Unexpected VP exit code 4` before the probe emitted a result. The default path also reported MSI injection failure `c0350005`. |
| QEMU 11.1.0, TCG, `qemu64,+vmx` | The boot sector ran and read `VMX=0`. |
| QEMU 11.1.0, WHPX, in-kernel interrupt controller, `host` and `qemu64,+vmx` | Both reported `WHPX: Unexpected VP exit code 4` before the probe ran. The in-kernel `host` case with the recipe's emulated Intel IOMMU also reported this exit. |
| QEMU 11.1.0, WHPX, userspace interrupt controller, `host` | The probe ran and read `VMX=0`. |
| WHPX with `kernel-irqchip=split` | Both QEMU builds rejected the setting. The 11.1.0 test included the recipe's emulated Intel IOMMU. |
| Native WHP API control | `WHvGetCapability` reported `NestedVirtSupport=1` and local APIC emulation. Creating a disposable partition, setting the nested virtualization property, setting up the partition and creating a vCPU all succeeded. |
| Managed Hyper-V BIOS guest control | With virtualization extensions enabled on a disposable VM, the probe read `VMX=1`, `FEATURE_CONTROL=0x0000000000000005`, `VMX_PRIMARY=0xf7f9fffe240065f2`, `VMX_SECONDARY=0x065018ae00000000` and `VMX_EPT_VPID=0x00000f0106f34041`. EPT and unrestricted-guest execution controls were visible. APIC-access virtualization and x2APIC-mode virtualization were clear in the secondary control's allowed-one bits. |

Microsoft defines virtual processor exit code 4 as an unrecoverable exception. The cause within WHPX or the underlying hypervisor was not established. The guest result comes from the serial probe and its debug-exit code. A QEMU process exit of zero alone is insufficient. [WHP exit codes](https://learn.microsoft.com/en-us/virtualization/api/hypervisor-platform/funcs/whvexitcontextdatatypes) · [WHP capability query](https://learn.microsoft.com/en-us/virtualization/api/hypervisor-platform/funcs/whvgetcapability)

The managed Hyper-V result shows that the host can expose nested VMX and EPT to a supported kind of VM. It does not pass ACRN v3.0's hardware check, which requires TPR shadowing, APIC-access virtualization and x2APIC-mode virtualization. Linux KVM v6.18 takes the virtualized x2APIC control from the execution controls available to KVM. For that implementation, a Linux VM with the controls from this Hyper-V probe would still lack x2APIC-mode virtualization when presenting nested VMX. This is a source-based assessment. A Linux KVM guest inside Hyper-V was not booted. [ACRN hardware-check source](https://github.com/projectacrn/acrn-hypervisor/blob/v3.0/hypervisor/arch/x86/cpu_caps.c) · [Linux KVM v6.18 nested VMX source](https://kernel.googlesource.com/pub/scm/linux/kernel/git/torvalds/linux/+/refs/tags/v6.18/arch/x86/kvm/vmx/nested.c)

## Reproduce the QEMU checks

Build prerequisites come from [the Zephyr QEMU lab setup](QEMU_LAB.md). The probe is an MIT-licensed BIOS boot sector that reads CPUID and VMX capability MSRs in the guest. It does not execute VMXON. QEMU boots a temporary snapshot of the small local image with no network adapter or physical disk attachment. The runner checks the required CPU controls and saves the raw serial output and QEMU diagnostics to `build\lab\acrn-gate`. A positive result would qualify the listed CPU controls only. IOMMU behavior, guest assignment and ACRN boot would still need separate tests.

```powershell
$py = '.\build\lab\venv\Scripts\python.exe'
$gate = '.\tools\qemu\vmx_gate.py'
& $py $gate --accel tcg --label sdk-tcg
$qemu = '.\build\lab\acrn-gate\qemu-11.1.0\qemu-system-x86_64.exe'
& $py $gate --qemu $qemu --accel whpx --cpu host --irqchip off --label qemu111-whpx-userspace
& $py $gate --qemu $qemu --accel whpx --cpu host --irqchip on --label qemu111-whpx-host
& $py $gate --qemu $qemu --accel whpx --cpu host --irqchip split --iommu --label qemu111-whpx-acrn
```

The preflight returns exit 1 when the requirements are missing or a guest cannot complete. The Windows QEMU 11.1.0 distribution used here was the 11 August 2026 build from the distributor linked by QEMU. It was extracted without running the installer. The complete archive matched the published SHA-512 value `5bcf9eed634e8575a37b74f445af41a2fe4106da512d0c30c368301d4c105037fdfab40a5287367a28a957624cddebbc8c07e16c88ab6634f554cdf3d16bf543`. The distribution uses QEMU's GPL terms and includes notices for bundled components. [QEMU binaries and Windows distributor](https://www.qemu.org/download/) · [QEMU 11.1.0 license](https://github.com/qemu/qemu/blob/v11.1.0/COPYING)

## Resume criteria

Resume ACRN with a QEMU environment that exposes the required VMX, EPT and APIC controls and supports the recipe's virtual interrupt remapping. Under the Windows-only constraint, the documented zero-cost remote runner candidate still needs the guest gate. A pass on this probe is a prerequisite. Before booting ACRN, check the remaining CPUID and VMX requirements of the selected release, including invariant TSC, TSC deadline, EPT page sizes and invalidation controls, and the scenario's IOMMU requirements. Start the upstream Service VM after those checks, then verify CPU and memory assignments and run the Zephyr periodic suite before a disposable Windows 11 guest. The nested Xen lab can exercise the equivalent guest and CPU-pool concepts independently. [ACRN v3.0 hardware checks](https://github.com/projectacrn/acrn-hypervisor/blob/v3.0/hypervisor/arch/x86/cpu_caps.c)
