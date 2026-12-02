"""Build a file-backed x64 EFI probe and verify it under standalone Windows QEMU."""
# SPDX-License-Identifier: MIT

import argparse
from pathlib import Path
import shutil
import subprocess
import sys


def build_media(qemu, output):
    stage = output / "esp"
    boot = stage / "EFI" / "BOOT"
    boot.mkdir(parents=True, exist_ok=True)
    subprocess.run([
        "gcc.exe", "-std=c17", "-O2", "-Wall", "-Wextra", "-Werror", "-ffreestanding",
        "-mno-red-zone", "-fno-stack-protector", "-nostdlib",
        "-Wl,--subsystem,10,--entry,efi_main,--enable-reloc-section",
        Path(__file__).with_name("uefi_probe.c"), "-o", boot / "BOOTX64.EFI",
    ], check=True)
    disk = output / "uefi-probe.qcow2"
    subprocess.run([qemu.with_name("qemu-img.exe"), "convert", "-f", "vvfat", "-O", "qcow2", "-c",
                    f"fat:ro:{stage.as_posix()}", disk], check=True)
    return disk


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("qemu", type=Path, help="Windows QEMU executable with bundled OVMF firmware")
    parser.add_argument("output", type=Path, help="directory for the probe image, private vars and console log")
    parser.add_argument("--build-only", action="store_true", help="prepare media for the Xen or Linux control run")
    args = parser.parse_args()
    qemu, output = args.qemu.resolve(), args.output.resolve()
    disk = build_media(qemu, output)
    print(f"EFI boot media: {disk}", flush=True)
    if args.build_only:
        return

    firmware = qemu.parent / "share"
    vars_file = output / "uefi-control-vars.fd"
    shutil.copyfile(firmware / "edk2-i386-vars.fd", vars_file)
    log = output / "uefi-control.log"
    with log.open("wb") as serial:
        result = subprocess.run([
            qemu, "-no-user-config", "-L", firmware, "-machine", "q35", "-accel", "tcg",
            "-m", "256", "-display", "none", "-serial", "stdio", "-monitor", "none", "-nic", "none",
            "-no-reboot", "-device", "isa-debug-exit,iobase=0xf4,iosize=4",
            "-drive", f"if=pflash,format=raw,readonly=on,file={firmware.as_posix()}/edk2-x86_64-code.fd",
            "-drive", f"if=pflash,format=raw,file={vars_file.as_posix()}",
            "-drive", f"if=ide,format=qcow2,snapshot=on,file={disk.as_posix()}",
        ], stdout=serial, stderr=subprocess.STDOUT, timeout=40)
    output_text = log.read_text(encoding="utf-8", errors="replace")
    print(output_text, end="")
    expected = ("OPENRT64_UEFI_PASS", "OPENRT64_TPM2_ACPI_ABSENT", "OPENRT64_TPM2_UNAVAILABLE")
    if result.returncode != 65 or any(output_text.splitlines().count(line) != 1 for line in expected):
        raise RuntimeError(f"UEFI/no-TPM control did not pass. See {log}.")


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        sys.exit(str(error))
