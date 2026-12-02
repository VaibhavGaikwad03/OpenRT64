"""Verify nested Xen HVM guests from read-only Alpine Xen media under KVM."""
# SPDX-License-Identifier: MIT

import argparse
import os
from pathlib import Path
import select
import subprocess
import sys
import time

from vmx_gate import LAB, build_probe


def wait_for(stream, log, marker, timeout):
    deadline = time.monotonic() + timeout
    tail = b""
    while (remaining := deadline - time.monotonic()) > 0:
        if not select.select([stream], [], [], remaining)[0]:
            break
        block = os.read(stream.fileno(), 4096)
        if not block:
            break
        log.write(block)
        log.flush()
        tail += block
        if marker in tail:
            return
        tail = tail[-len(marker):]
    raise RuntimeError(f"Xen console did not reach {marker.decode('ascii')!r}.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("iso", type=Path, help="verified Alpine Xen ISO")
    parser.add_argument("boot_dir", type=Path, help="directory containing xen.bin, vmlinuz-lts, initramfs-lts")
    guest = parser.add_mutually_exclusive_group()
    guest.add_argument("--zephyr-iso", type=Path, help="BIOS Multiboot ISO for the periodic guest")
    guest.add_argument("--uefi-disk", type=Path, help="qcow2 image built by uefi_control.py")
    parser.add_argument("--ovmf", type=Path, help="Xen OVMF firmware image for --uefi-disk")
    parser.add_argument("--tpm-apks", type=Path, help="offline swtpm APKs and dependencies for the EFI probe")
    args = parser.parse_args()
    iso, boot = args.iso.resolve(), args.boot_dir.resolve()
    if sys.platform != "linux" or not Path("/dev/kvm").exists():
        parser.error("Run from an x86-64 Linux environment with /dev/kvm available.")
    if not all(path.is_file() for path in
               (iso, boot / "xen.bin", boot / "vmlinuz-lts", boot / "initramfs-lts")):
        parser.error("The verified ISO and extracted boot files are required.")
    if args.zephyr_iso and not args.zephyr_iso.is_file():
        parser.error("The Zephyr ISO does not exist.")
    if bool(args.uefi_disk) != bool(args.ovmf) or (args.tpm_apks and not args.uefi_disk):
        parser.error("Use --uefi-disk with --ovmf and optionally --tpm-apks.")
    if args.uefi_disk and not all(path.is_file() for path in (args.uefi_disk, args.ovmf)):
        parser.error("The EFI probe disk and Xen OVMF file are required.")
    packages = sorted(args.tpm_apks.glob("*.apk")) if args.tpm_apks else []
    if args.tpm_apks and not packages:
        parser.error("The offline package directory must contain the swtpm APKs.")
    out = LAB / "acrn-gate"
    out.mkdir(parents=True, exist_ok=True)
    probe = build_probe(out, xen_hvm_smoke=True)
    script = Path(__file__).with_name("xen_dom0_probe.sh")
    kind = "xen-hvm-smoke"
    if args.uefi_disk:
        kind = "xen-uefi-tpm" if packages else "xen-uefi"
    elif args.zephyr_iso:
        kind = "xen-zephyr-smoke"
    payload = out / f"{kind}-payload.img"
    files = [(probe, "probe.img"), (script, "probe.sh")]
    if args.zephyr_iso:
        files.append((args.zephyr_iso, "zephyr.iso"))
    if args.uefi_disk:
        files.extend(((args.uefi_disk, "uefi.qcow2"), (args.ovmf, "ovmf.bin"),
                      (script.with_name("xen_dom0_uefi.sh"), "uefi.sh")))
    extra = sum(path.stat().st_size for path, _ in files) + sum(path.stat().st_size for path in packages)
    with payload.open("wb") as disk:
        disk.truncate((16 * 1024 * 1024) + extra)
    subprocess.run(["mformat", "-i", payload, "::"], check=True)
    for path, name in files:
        subprocess.run(["mcopy", "-i", payload, path, f"::{name}"], check=True)
    if packages:
        subprocess.run(["mmd", "-i", payload, "::packages"], check=True)
        subprocess.run(["mcopy", "-i", payload, *packages, "::packages/"], check=True)

    cmd = [
        "qemu-system-x86_64", "-no-user-config", "-accel", "kvm", "-machine", "q35,kernel-irqchip=split",
        "-cpu", "host,+vmx,enforce", "-smp", "4", "-m", "4096", "-display", "none",
        "-serial", "stdio", "-monitor", "none", "-nic", "none", "-no-reboot", "-cdrom", iso,
        "-drive", f"file={payload},format=raw,if=ide,snapshot=on", "-kernel", boot / "xen.bin",
        "-append", "console=com1 com1=115200,8n1 loglvl=info sched=credit2 dom0_mem=2048M dom0_max_vcpus=2",
        "-initrd", f"{boot / 'vmlinuz-lts'} modules=loop,,squashfs,,sd-mod,,sr-mod,,iso9660 "
                   f"console=hvc0 xencons=tty,{boot / 'initramfs-lts'}",
    ]
    log_path = out / f"{kind}.log"
    print(f"Writing Xen console to {log_path}", flush=True)
    with log_path.open("wb") as log:
        with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as qemu:
            try:
                wait_for(qemu.stdout, log, b"localhost login:", 45)
                qemu.stdin.write(b"root\n")
                qemu.stdin.flush()
                wait_for(qemu.stdout, log, b"localhost:~#", 10)
                qemu.stdin.write(b"mkdir -p /mnt/lab && mount -t vfat -o ro /dev/sda /mnt/lab "
                                 b"&& sh /mnt/lab/probe.sh\n")
                qemu.stdin.flush()
                wait_for(qemu.stdout, log, b"\nOPENRT64_XEN_HVM_PASS", 90 if args.uefi_disk else 45)
                final, _ = qemu.communicate(timeout=20)
                log.write(final)
                if qemu.returncode != 0:
                    raise RuntimeError(f"The outer Xen VM exited with status {qemu.returncode}.")
            finally:
                if qemu.poll() is None:
                    qemu.kill()
                    final, _ = qemu.communicate()
                    log.write(final)
    print("Xen HVM boot, disjoint vCPU pools, guest destroy and control-domain shutdown passed.")
    if args.uefi_disk:
        lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
        if "OPENRT64_XEN_UEFI_PASS" not in lines:
            raise RuntimeError(f"The Xen OVMF check did not pass. See {log_path}.")
        print("The nested Xen OVMF probe passed" + (" with TPM 2.0." if packages else "."))
    if args.zephyr_iso:
        lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
        if "OPENRT64_XEN_ZEPHYR_PASS" not in lines:
            result = "reported failures" if "OPENRT64_XEN_ZEPHYR_FAIL" in lines else "did not finish"
            raise RuntimeError(f"The Zephyr periodic HVM guest {result}. See {log_path}.")
        print("The Zephyr periodic HVM guest reported all checks passed.")


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        sys.exit(str(error))
