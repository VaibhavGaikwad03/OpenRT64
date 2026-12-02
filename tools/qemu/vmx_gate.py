"""Check Intel VMX, EPT and basic ACRN APIC virtualization in a disposable QEMU guest."""
# SPDX-License-Identifier: MIT

import argparse
from pathlib import Path
import re
import shutil
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[2]
LAB = ROOT / "build" / "lab"
SDK = LAB / "zephyr-sdk-1.0.1"
WINDOWS = sys.platform == "win32"
DEFAULT_QEMU = (SDK / "hosttools" / "qemu" / "qemu-system-x86_64.exe"
                if WINDOWS else "qemu-system-x86_64")
PROBE_EXIT = (0x20 << 1) | 1


def build_probe(out, xen_hvm_smoke=False):
    source = Path(__file__).with_name("vmx_probe.S")
    toolchain = SDK / "gnu" / "x86_64-zephyr-elf" / "bin"
    assembler, linker, objcopy = (
        toolchain / f"x86_64-zephyr-elf-{name}.exe" if WINDOWS else name
        for name in ("as", "ld", "objcopy")
    )
    name = "xen-hvm-probe" if xen_hvm_smoke else "probe"
    obj, elf, disk = (out / f"{name}.{ext}" for ext in ("o", "elf", "img"))
    defines = ["--defsym", "XEN_HVM_SMOKE=1"] if xen_hvm_smoke else []
    subprocess.run([assembler, "--32", *defines, source, "-o", obj], check=True)
    subprocess.run([
        linker, "-m", "elf_i386", "-Ttext", "0x7c00",
        "-e", "_start", obj, "-o", elf,
    ], check=True)
    subprocess.run([
        objcopy, "-O", "binary", "-j", ".text", elf, disk,
    ], check=True)
    sector = disk.read_bytes()
    if len(sector) != 512 or sector[-2:] != bytes((0x55, 0xAA)):
        raise RuntimeError("The VMX probe did not build into a valid BIOS boot sector.")
    with disk.open("ab") as image:
        image.truncate(1024 * 1024)
    return disk


def guest_result(output, code):
    if code != PROBE_EXIT:
        return "Guest probe did not complete."
    if "VMX=0" in output.splitlines():
        return "The guest CPUID VMX bit is clear."
    if "VMX=1" not in output.splitlines():
        return "Guest VMX status is missing."
    values = {
        name: int(value, 16)
        for name, value in re.findall(
            r"^(FEATURE_CONTROL|VMX_BASIC|VMX_PRIMARY|VMX_SECONDARY|VMX_EPT_VPID)=0x([0-9a-f]{16})$",
            output, re.M
        )
    }
    if not values.get("VMX_BASIC"):
        return "IA32_VMX_BASIC is absent or zero."
    if "FEATURE_CONTROL" not in values or (values["FEATURE_CONTROL"] & 0x5) == 0x1:
        return "VMX outside SMX is locked off or the feature-control register is unavailable."
    primary = values.get("VMX_PRIMARY", 0) >> 32
    secondary = values.get("VMX_SECONDARY", 0) >> 32
    if not primary & (1 << 31):
        return "Secondary VMX controls are unavailable."
    if not secondary & (1 << 1):
        return "The EPT execution control is unavailable."
    if not secondary & (1 << 7):
        return "The unrestricted-guest execution control is unavailable."
    ept = values.get("VMX_EPT_VPID", 0)
    if not (ept & (1 << 6) and ept & (1 << 14)):
        return "The EPT capability register lacks four-level walks or write-back support."
    required_apicv = (
        ("TPR shadow", primary & (1 << 21)),
        ("virtualize APIC accesses", secondary & 1),
        ("virtualize x2APIC mode", secondary & (1 << 4)),
    )
    missing = [name for name, available in required_apicv if not available]
    if missing:
        return "Missing ACRN basic APIC virtualization controls: " + ", ".join(missing) + "."
    return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--qemu", default=DEFAULT_QEMU)
    parser.add_argument("--accel", choices=("tcg", "whpx", "kvm"), required=True)
    parser.add_argument("--cpu", help="QEMU CPU model and optional features")
    parser.add_argument("--irqchip", choices=("on", "off", "split"))
    parser.add_argument("--iommu", action="store_true",
                        help="instantiate the emulated Intel IOMMU from the ACRN QEMU recipe")
    parser.add_argument("--label", required=True, help="name of the diagnostic log")
    args = parser.parse_args()
    if not re.fullmatch(r"[A-Za-z0-9_-]+", args.label):
        parser.error("Use letters, numbers, underscores or hyphens in --label.")
    qemu = shutil.which(args.qemu)
    if qemu is None:
        parser.error(f"QEMU executable unavailable: {args.qemu}")
    qemu = Path(qemu).resolve()
    cpu = args.cpu or ("host,+vmx,enforce" if args.accel == "kvm" else "qemu64,+vmx")

    out = LAB / "acrn-gate"
    out.mkdir(parents=True, exist_ok=True)
    log = out / f"{args.label}.log"
    disk = build_probe(out)
    machine = "q35" + (f",kernel-irqchip={args.irqchip}" if args.irqchip else "")
    cmd = [
        qemu, "-no-user-config", "-accel", args.accel,
        "-machine", machine, "-cpu", cpu, "-smp", "4" if args.accel == "kvm" else "2", "-m", "64",
        "-display", "none", "-serial", "stdio", "-monitor", "none", "-nic", "none",
        "-drive", f"file={disk.as_posix()},format=raw,if=ide,snapshot=on",
        "-boot", "order=c", "-no-reboot", "-device", "isa-debug-exit,iobase=0xf4,iosize=0x04",
    ]
    if WINDOWS:
        cmd[1:1] = ["-L", qemu.parent / "share"]
    if args.iommu:
        cmd.extend(["-device", "intel-iommu,intremap=on,caching-mode=on,aw-bits=48"])

    print(subprocess.check_output([qemu, "--version"], text=True).splitlines()[0])
    with log.open("wb") as output:
        try:
            code = subprocess.run(cmd, stdout=output, stderr=subprocess.STDOUT, timeout=20).returncode
        except subprocess.TimeoutExpired:
            code = None
    text = log.read_text(encoding="utf-8", errors="replace")
    print(text, end="")
    print(f"QEMU exit={code if code is not None else 'timeout'}")
    reason = guest_result(text, code)
    print(reason or "Guest VMX, EPT and basic ACRN APIC virtualization capability checks passed.")
    print(f"Log {log}")
    return int(reason is not None)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        sys.exit(str(error))
