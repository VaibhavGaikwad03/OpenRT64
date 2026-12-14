"""Run the live IVSHMEM control lab in a disposable Alpine VM on Windows."""
# SPDX-License-Identifier: MIT

import argparse
import hashlib
from pathlib import Path
import queue
import shutil
import subprocess
import sys
import threading
import time

from run import LAB, ROOT, build


ALPINE_ISO = "alpine-virt-3.24.4-x86_64.iso"
ALPINE_SHA256 = "157d353f8e54252cad2d9812a0d56bb7fa2231fc154a110e1d180d7480ef8b4f"


def create_input(qemu, images, work):
    stage = work / "input"
    (stage / "include").mkdir(parents=True, exist_ok=True)
    shutil.copytree(ROOT / "sdk" / "include" / "openrt64", stage / "include" / "openrt64",
                    dirs_exist_ok=True)
    for name in ("channel.c", "command.c", "ring.c", "wire.c"):
        shutil.copyfile(ROOT / "sdk" / "src" / name, stage / name)
    for name in ("ivshmem_peer.c", "ivshmem_peer.h"):
        shutil.copyfile(ROOT / "tools" / "sdk" / name, stage / name)
    script = Path(__file__).with_name("ivshmem_linux.sh")
    (stage / script.name).write_text(script.read_text(encoding="utf-8"), encoding="utf-8", newline="\n")
    for image, name in zip(images, ("zephyr-locore.elf", "zephyr-main.elf"), strict=True):
        shutil.copyfile(image, stage / name)
    media = work / "input.qcow2"
    subprocess.run([qemu.with_name("qemu-img.exe"), "convert", "-f", "vvfat", "-O", "qcow2", "-c",
                    f"fat:ro:{stage.as_posix()}", media], check=True)
    return media


def alpine_command(qemu, media, payload):
    return [
        qemu, "-L", qemu.parent / "share",
        "-machine", "q35", "-accel", "tcg", "-smp", "2", "-m", "2048",
        "-no-reboot", "-display", "none", "-serial", "stdio", "-monitor", "none",
        "-nic", "user,model=virtio-net-pci", "-cdrom", media / ALPINE_ISO,
        "-kernel", media / "boot" / "vmlinuz-virt",
        "-initrd", media / "boot" / "initramfs-virt",
        "-append", "modules=loop,squashfs,sd-mod,sr-mod,iso9660,virtio_blk,virtio_net console=ttyS0,115200",
        "-drive", f"if=virtio,format=qcow2,readonly=on,file={payload.as_posix()}",
    ]


def run_alpine(command, log, repeat):
    chunks = queue.Queue()
    with log.open("wb") as serial, subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as vm:
        def capture_console():
            while chunk := vm.stdout.read1(4096):
                serial.write(chunk)
                serial.flush()
                chunks.put(chunk)
            chunks.put(b"")

        def wait_for(marker, seconds):
            tail = b""
            deadline = time.monotonic() + seconds
            while (remaining := deadline - time.monotonic()) > 0:
                try:
                    chunk = chunks.get(timeout=remaining)
                except queue.Empty:
                    break
                if not chunk:
                    break
                tail += chunk
                if marker in tail:
                    return
                if b"\nFAILED_OPENRT64" in tail:
                    break
                tail = tail[-512:]
            raise RuntimeError(f"Alpine did not report {marker.strip().decode()}. See {log}.")

        def send(line):
            # Pace the emulated serial console so the guest receives the entire command.
            for byte in line.encode("ascii") + b"\n":
                vm.stdin.write(bytes([byte]))
                vm.stdin.flush()
                time.sleep(0.008)

        def run_command(line, marker, seconds):
            # Keep literal markers out of the console's echoed command line.
            send(f"{line} && printf '%s_OPENRT64\\n' {marker} || printf '%s_OPENRT64\\n' FAILED")
            wait_for(f"\n{marker}_OPENRT64".encode("ascii"), seconds)

        reader = threading.Thread(target=capture_console)
        reader.start()
        try:
            wait_for(b"localhost login:", 120)
            send("root")
            wait_for(b"localhost:~#", 20)
            run_command("mkdir -p /mnt/input && mount -t vfat -o ro /dev/vda1 /mnt/input "
                        "&& test -r /mnt/input/ivshmem_linux.sh", "MEDIA_READY", 25)
            run_command("ip link set eth0 up && udhcpc -i eth0 -q -n "
                        "&& printf '%s\\n' https://dl-cdn.alpinelinux.org/alpine/v3.24/main "
                        "https://dl-cdn.alpinelinux.org/alpine/v3.24/community >/etc/apk/repositories "
                        "&& apk add --no-progress qemu-system-x86_64 gcc musl-dev",
                        "TOOLS_READY", 300)
            print("Alpine tools ready. Running the Zephyr boots.", flush=True)
            run_command(f"sh /mnt/input/ivshmem_linux.sh /mnt/input {repeat}", "LAB_READY",
                        50 + 295 * repeat)
            send("poweroff")
            if vm.wait(timeout=30) != 0:
                raise RuntimeError(f"Alpine did not shut down cleanly. See {log}.")
        finally:
            if vm.poll() is None:
                vm.kill()
                vm.wait()
            reader.join()

    records = log.read_text(encoding="utf-8", errors="replace").splitlines()
    markers = ("OPENRT64 IVSHMEM UNAVAILABLE", "OPENRT64 IVSHMEM READY bytes=4096",
               "OPENRT64 IVSHMEM BACKPRESSURE PASS", "OPENRT64 IVSHMEM RESTART PASS",
               "OPENRT64 IVSHMEM SERVER RESTART PASS",
               "OPENRT64 IVSHMEM TELEMETRY PASS",
               "OPENRT64 IVSHMEM TELEMETRY BACKPRESSURE PASS",
               "telemetry_period_ms=250", "telemetry_count=", "telemetry_period_ms=100",
               "OPENRT64 IVSHMEM TELEMETRY COMMANDS PASS",
               "OPENRT64 IVSHMEM BOOT PASS")
    counts = (1, 2 * repeat, 2 * repeat, repeat, repeat, repeat, repeat, 2 * repeat,
              repeat, repeat, repeat, repeat)
    for marker, count in zip(markers, counts, strict=True):
        matching = [line for line in records if line.startswith(marker)]
        if len(matching) != count:
            raise RuntimeError(f"Unexpected count for {marker}. See {log}.")
        print("\n".join(matching), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("alpine_media", type=Path, help=f"directory holding {ALPINE_ISO} and its boot files")
    parser.add_argument("--windows-qemu", required=True, type=Path, help="Windows QEMU with user networking")
    parser.add_argument("--clean", action="store_true", help="rebuild the Zephyr guest from scratch")
    parser.add_argument("--repeat", type=int, choices=range(1, 11), default=3, metavar="1..10")
    args = parser.parse_args()
    media = args.alpine_media.resolve()
    qemu = args.windows_qemu.resolve()
    netdevs = subprocess.check_output([qemu, "-netdev", "help"], text=True, stderr=subprocess.STDOUT)
    if "user" not in netdevs.splitlines():
        raise RuntimeError("Windows QEMU needs user networking to install packages in Alpine.")
    with (media / ALPINE_ISO).open("rb") as iso:
        if hashlib.file_digest(iso, "sha256").hexdigest() != ALPINE_SHA256:
            raise RuntimeError(f"{ALPINE_ISO} does not match the pinned SHA-256.")

    work = LAB / "ivshmem-live"
    work.mkdir(parents=True, exist_ok=True)
    images = build(ROOT / "rtos" / "control", LAB / "control-ivshmem", args.clean,
                   ("-DEXTRA_CONF_FILE=ivshmem.conf", "-DDTC_OVERLAY_FILE=ivshmem.overlay"))
    payload = create_input(qemu, images, work)
    log = work / "alpine-ivshmem.log"
    run_alpine(alpine_command(qemu, media, payload), log, args.repeat)
    print(f"IVSHMEM lab passed. See {log}.", flush=True)


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        sys.exit(str(error))
