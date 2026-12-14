# Windows-hosted partitioning alternatives

The original tests ran on 1 December 2026 on the Windows 11 Pro installation with the i5-14400. Windows reported VBS running and security service 2 (memory integrity). The lab used ordinary workspace files and a disposable WSL2 user-space distribution named `OpenRT64-Lab`, retained on that workstation for repeat runs. It required no purchases, Windows optional-feature changes, `.wslconfig` changes, firmware changes, physical-disk attachment, partition changes, EFI writes or Windows boot changes.

## 1. WSL2 with nested KVM

**Tested. KVM acceleration works, and the ACRN CPU gate fails.** WSL 3.0.5.0 and Virtual Machine Platform were already available. There was no installed distribution. A disposable Alpine 3.24.4 x86-64 mini root filesystem was imported into `build/lab/acrn-gate/wsl-alpine`. The archive matched the published SHA-256 `cdaa38cb8de3537967ee5b6c9b6cd00cc962da2b018e6eea48696bb274923012`. Microsoft documents nested virtualization as on by default for WSL2 on Windows 11. [WSL configuration](https://learn.microsoft.com/en-us/windows/wsl/wsl-config) · [Import documentation](https://learn.microsoft.com/windows/wsl/use-custom-distro) · [Alpine downloads](https://alpinelinux.org/downloads/)

The running WSL kernel was `6.18.58.1-microsoft-standard-WSL2`. It exposed Intel CPUID VMX and shipped `kvm` and `kvm-intel` as modules. `/dev/kvm` appeared when `modprobe kvm_intel nested=1` ran in WSL. The kernel reported `nested=Y` and Hyper-V Enlightened VMCS. QEMU 11.0.3 booted the probe with KVM, four vCPUs, q35, split irqchip, and the emulated Intel IOMMU options from the ACRN recipe. Emulated IOMMU presence does not establish interrupt-remapping behavior.

| Guest CPU check | Observed value |
| --- | --- |
| CPUID VMX | `1` |
| `IA32_FEATURE_CONTROL` | `0x0000000000100005` |
| `IA32_VMX_BASIC` | `0x01d8100011e57ed0` |
| True primary controls | `0xf7f9fffe04006172` |
| Secondary controls | `0x061258ae00000000` |
| EPT/VPID capabilities | `0x00000f0106334041` |
| TPR shadow, EPT and unrestricted guest | Available |
| Virtualize APIC accesses and x2APIC mode | Both absent |
| Gate result | QEMU probe exit 65 and gate exit 1. No ACRN boot attempted. |

Reproduce from the Windows workspace with the imported distribution, Alpine's `qemu-system-x86_64`, `python3`, and `binutils`. Loading the module and running the probe in one invocation avoids losing `/dev/kvm` when the WSL utility VM idles out.

```powershell
wsl.exe -d OpenRT64-Lab --exec /bin/sh -c 'modprobe kvm_intel nested=1 && python3 tools/qemu/vmx_gate.py --accel kvm --irqchip split --iommu --label wsl-kvm-apicv'
```

Logs are `wsl-preflight.log`, `wsl-kvm-module.log` and `wsl-kvm-apicv.log` under `build/lab/acrn-gate`. The same two controls were absent from the prior native Hyper-V guest. The ACRN v3.0 hardware check requires them. [ACRN hardware-check source](https://github.com/projectacrn/acrn-hypervisor/blob/v3.0/hypervisor/arch/x86/cpu_caps.c) · [ACRN QEMU/KVM guide](https://projectacrn.github.io/3.3/tutorials/acrn_on_qemu.html)

## 2. VMware Workstation with nested virtualization

**Documented compatibility blocker.** Workstation was absent from the installed-app inventory and command search. Workstation Pro is available at no charge, with a proprietary licence. Broadcom documents that Workstation cannot enable the listed guest nesting scenarios while host Hyper-V is enabled, and that its supported guest nesting scenarios are limited to particular Hyper-V uses. The current host is running Hyper-V and VBS. There was no install or VM launch for this option, so there are no measured VMware VMX/APIC register values. [Workstation licensing FAQ](https://www.vmware.com/docs/desktop-hypervisor-faqs) · [Broadcom nested virtualization support](https://knowledge.broadcom.com/external/article?articleId=313547)

## 3. Xen as the alternative hypervisor

**Nested Xen runs on this host.** A QEMU/KVM guest with four vCPUs booted Alpine Xen 4.21.2 and the Alpine Linux 6.18.60 control domain. Xen initialized VMX, EPT, unrestricted guest and hardware-assisted paging despite the absent ACRN APIC controls. Its VMX setup treats the relevant APIC acceleration controls as optional. The ISO build had no Null Scheduler, so this lab used Credit2 and disjoint CPU pools. [Xen VMX initialization](https://github.com/xen-project/xen/blob/RELEASE-4.21.2/xen/arch/x86/hvm/vmx/vmcs.c) · [HVM guest requirements](https://handbook.xenproject.org/users/guests/hvm-guests.html) · [CPU-pool configuration](https://xenbits.xen.org/docs/4.21-testing/man/xlcpupool.cfg.5.html)

The Xen control domain was assigned vCPUs 0–1 and the `OpenRT64` pool received vCPUs 2–3. A BIOS HVM guest pinned to vCPU 2 ran the boot sector and printed `VMX=0`. That guest was configured without nested virtualization. Xen's `xl info` reported `pv hvm hap`. The smoke run verified one live guest vCPU, hard affinity to vCPU 2, successful destruction of the guest and a clean control-domain shutdown. The console log is `xen-hvm-smoke.log` under `build/lab/acrn-gate`. Pools are disjoint within the outer VM. The outer vCPUs remain under Hyper-V and KVM, so this evidence does not qualify physical CPU isolation or predict hard real-time jitter.

The Alpine Xen ISO `alpine-xen-3.24.4-x86_64.iso` matched the published SHA-256 `9af4af245fe59279b0d09b019b505b002e526de85fac5b632ea002e7710702a1`. The smoke runner uses the verified ISO, an extracted `boot/xen.gz` decompressed to `xen.bin`, and the ISO's `boot/vmlinuz-lts` and `boot/initramfs-lts`. It also needs Alpine's `mtools`. The outer VM uses no NIC and receives a file-backed FAT snapshot for its inputs. Dom0 installs the Xen toolstack from the ISO into its disposable RAM filesystem. [Alpine Xen ISO](https://alpinelinux.org/downloads/)

```powershell
wsl.exe -d OpenRT64-Lab --exec /bin/sh -c 'modprobe kvm_intel nested=1 && python3 tools/qemu/xen_wsl.py build/lab/acrn-gate/alpine-xen-3.24.4-x86_64.iso build/lab/acrn-gate/xen-boot/boot'
```

A GRUB Multiboot ISO booted the actual 1 ms Zephyr image in Xen, on a single vCPU in the same pool. Preemption, mutex inheritance, IRQ events, fixed memory, the bounded queue and the SDK ring passed on both runs. The watchdog passed on the first run. On the rerun its notification arrived during a window where the supervisor expected it to be absent, and the preemption test condition within the watchdog case failed. The pinned guest failed both periodic cases on both runs.

| Xen Zephyr run | Nominal on time / late / skipped | Injected overrun on time / late / skipped |
| --- | --- | --- |
| First | 4 / 2 / 18 | 4 / 2 / 18 |
| Rerun | 3 / 2 / 19 | 3 / 8 / 13 |

The logs `xen-zephyr-first.log` and `xen-zephyr-smoke.log` contain the individual traces. The source-controlled runner returned exit 1 for the rerun after clean guest destruction and Xen control-domain shutdown. The traces do not isolate the cause among nested vCPU scheduling, emulated timing and interrupt delivery.

To recreate the Zephyr ISO after the native `--target periodic` build, use WSL Alpine packages `grub-bios` and `xorriso`. Copy `build/lab/periodic/zephyr/zephyr-qemu.elf` to `boot/zephyr.elf` in an ISO staging directory. Use the GRUB menu below, build a file-backed ISO with `grub-mkrescue -o build/lab/acrn-gate/zephyr-hvm.iso <staging-directory>`, and append `--zephyr-iso build/lab/acrn-gate/zephyr-hvm.iso` to the Xen runner.

```text
serial --unit=0 --speed=115200
terminal_output serial
set timeout=0
menuentry OpenRT64 {
  multiboot /boot/zephyr.elf
  boot
}
```

Xen remains the local functional-integration route. Guest UEFI, vTPM and the Windows 11 HVM guest need qualification. Native deployment would still need a Xen build selected for static isolation, verified whole-core assignment, timer and interrupt routing, PCIe IOMMU isolation, and hardware timing evidence.

### Xen UEFI and TPM preflight on the second workstation

On 2 December 2026, the Windows 11 build 26200 workstation with an i7-13650HX reported that WSL was absent. QEMU 11.1.0 TCG and WHPX with `kernel-irqchip=off` both ran the CPU probe and returned `VMX=0`. WHPX with `-cpu host` stopped with `Unexpected VP exit code 4` before the probe finished. This prevented a nested Xen HVM run on this workstation. The logs are `xen-uefi-host-tcg.log`, `xen-uefi-host-whpx-userspace.log` and `xen-uefi-host-whpx.log` under `build/lab/acrn-gate`.

On 14 December 2026, a read-only Windows feature query on the i7 laptop reported both WSL and Virtual Machine Platform disabled. The lab staged the SHA-256-verified Alpine Xen ISO and Alpine 3.24.4 mini root filesystem under `D:\OpenRT64-QEMU-Lab\downloads`, and unpacked the Xen boot files under `xen-uefi-media\boot`. A disposable offline Alpine VM verified the `ovmf-xen-0.0.202605-r0` package using its bundled signing keys. The extracted Xen firmware is `xen-uefi-media\xen-ovmf.bin` with SHA-256 `7284064a7ed8462868f5869d7176c6b44cd50d6fd45023fa064fc89d87b45303`. See `xen-uefi-media\firmware-verification.log` under the lab directory. The staged media are ready for the Xen UEFI boot probe on a nested-KVM host. The firmware verification did not exercise UEFI, TPM, or the Windows guest. [Alpine OVMF package](https://pkgs.alpinelinux.org/package/v3.24/community/x86_64/ovmf-xen) · [Microsoft WSL setup](https://learn.microsoft.com/en-us/windows/wsl/install)

The new EFI application validates the UEFI system table and records whether it finds a checksum-valid ACPI `TPM2` table. When the firmware exposes the TCG2 protocol, it submits `TPM2_GetCapability` and checks for family `2.0`. It emits separate serial markers for boot, ACPI and command results. [TCG2 protocol definition](https://github.com/tianocore/edk2/blob/master/MdePkg/Include/Protocol/Tcg2Protocol.h)

Build the media and run the UEFI control from PowerShell using MinGW-w64 GCC and the native QEMU lab. `--build-only` skips the standalone boot.

```powershell
$lab = if ($env:OPENRT64_LAB_DIR) { $env:OPENRT64_LAB_DIR } else { '.\build\lab' }
$py = Join-Path $lab 'venv\Scripts\python.exe'
$qemu = Join-Path $lab 'zephyr-sdk-1.0.1\hosttools\qemu\qemu-system-x86_64.exe'
& $py .\tools\qemu\uefi_control.py $qemu (Join-Path $lab 'uefi-control')
```

| Standalone control | Observed result |
| --- | --- |
| OVMF without a TPM | QEMU 10.0.2 TCG booted `uefi-probe.qcow2` and returned guest exit 65. The probe reported the ACPI `TPM2` table and TCG2 protocol absent, as expected. |
| OVMF with TPM 2.0 | Inside a disposable Alpine virt 3.24.4 VM, Linux QEMU `11.0.5-r0` and `swtpm 0.10.2-r0` booted the same image through OVMF and CRB. The probe found a valid ACPI `TPM2` table and retrieved the `2.0` family property through TCG2. The control returned exit 0 after checking guest exit 65 and the serial markers. |

Both Windows QEMU builds rejected `-tpmdev`. The TPM-positive control used the Windows QEMU 11.1.0 build to host the disposable Linux VM. The Linux test guest ran without a NIC. `uefi-control.log` and `alpine-tpm-control.log` are under `D:\OpenRT64-QEMU-Lab\uefi-control`. [QEMU TPM emulator interface](https://www.qemu.org/docs/master/specs/tpm.html)

```sh
sh tools/qemu/uefi_tpm_control.sh /path/to/uefi-probe.qcow2 \
  /path/to/edk2-x86_64-code.fd /path/to/edk2-i386-vars.fd /path/to/results
```

On a Linux host with working nested KVM, the Xen runner can boot the same image after the existing BIOS smoke. Use a Xen-specific OVMF image for this check. For example, with the verified Alpine Xen ISO and extracted kernel files:

```sh
python3 tools/qemu/xen_wsl.py build/lab/acrn-gate/alpine-xen-3.24.4-x86_64.iso \
  build/lab/acrn-gate/xen-boot/boot --uefi-disk /path/to/uefi-probe.qcow2 \
  --ovmf /path/to/xen-ovmf.bin
```

For the TPM-positive Xen variant, supply the signed `swtpm` APK and its dependencies from the matching Alpine branch with `--tpm-apks /path/to/apks`. The disposable dom0 installs them offline. The runner starts `swtpm` with a private state directory, passes CRB to `qemu-xen`, and sets the guest's `platform/tpm_version` to `2` while it is paused. The firmware-level test requires a Xen OVMF build that exposes TCG2. The stock EDK II Xen firmware layout lacks the TCG2 modules, so an OS-level CRB test is another route if the package lacks the protocol. The Xen options passed Python and shell syntax checks. Neither variant has a nested runtime result, and Windows 11 guest compatibility, Secure Boot and timing remain open. [Xen 4.21 XenStore setting](https://github.com/xen-project/xen/blob/RELEASE-4.21.2/docs/misc/xenstore-paths.pandoc#L247) · [EDK II Xen firmware layout](https://github.com/tianocore/edk2/blob/edk2-stable202605/OvmfPkg/OvmfXen.fdf)

## 4. Free remote Linux with nested virtualization

**GitHub Actions is a candidate for a remote gate.** GitHub documents hardware acceleration for Android on x64 Linux runners and shows setup of `/dev/kvm` on its standard two-vCPU jobs. Standard hosted jobs are free for public repositories. This establishes a plausible way to run the probe. The provider does not document the two ACRN APIC controls, and its two-vCPU runner allocation differs from the four-vCPU upstream ACRN lab example. The immediate endpoint test would use `vmx_gate.py` with `--accel kvm --irqchip split --iommu` and record both the QEMU diagnostics and the guest register values. No remote job, repository publication, account creation, or paid provisioning was performed. [GitHub hardware acceleration announcement](https://github.blog/changelog/2024-04-02-github-actions-hardware-accelerated-android-virtualization-now-available/) · [Hosted runner requirements](https://docs.github.com/en/actions/reference/runners/github-hosted-runners) · [Actions billing](https://docs.github.com/en/actions/concepts/billing-and-usage)

Google Cloud's recurring free Compute Engine tier is `e2-micro`, and Google excludes E2 from nested virtualization. Azure's free VM SKUs are `B1s`, ARM `B2pts v2` and AMD `B2ats v2`. The last two cannot present the Intel VMX interface required here. The reviewed Azure material did not establish an ACRN-capable B1s path. A time-limited credit does not provide a recurring zero-cost lab. A remote pass could support functional testing of ACRN and its device model, with physical qualification still tied to the workstation. [Google free tier](https://docs.cloud.google.com/free/docs/free-cloud-features#compute) · [Google nesting restrictions](https://docs.cloud.google.com/compute/docs/instances/nested-virtualization/overview) · [Azure free services](https://azure.microsoft.com/en-us/pricing/purchase-options/azure-account)

## 5. Recoverable internal-disk ACRN boot

**Blocked by the operating constraints and the emulator gate.** The documented path starts ACRN through UEFI and GRUB Multiboot2, using a hypervisor binary, configuration and a Service VM kernel. No supported path was verified that starts this chain ahead of the current Windows installation while leaving internal EFI files, boot configuration and partitions untouched. Booting Windows from a file-backed virtual disk does not make that file a UEFI boot device for ACRN. [ACRN GRUB boot guide](https://projectacrn.github.io/latest/tutorials/using_grub.html) · [ACRN Secure Boot guide](https://projectacrn.github.io/latest/tutorials/acrn-secure-boot-with-grub.html)

Read-only checks showed Windows RE enabled, and the OS volume fully encrypted with BitLocker protection status reported as off. Independent recovery media and a restore rehearsal are unverified. A future proposal would have to show a preserved native Windows entry, recoverability even if a bootloader fails, and a tested QEMU ACRN path before any physical boot procedure could be considered. [Windows Recovery Environment](https://support.microsoft.com/en-us/windows/experience/backup-recovery/windows-recovery-environment)
