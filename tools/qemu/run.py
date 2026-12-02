"""Build and run the OpenRT64 QEMU lab on Windows."""
# SPDX-License-Identifier: MIT

import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
from control import run_control
from raw_ethernet import exchange_raw, exchange_soem, run_ethernet


ROOT = Path(__file__).resolve().parents[2]
LAB = Path(os.environ.get("OPENRT64_LAB_DIR") or ROOT / "build" / "lab").resolve()
SDK = LAB / "zephyr-sdk-1.0.1"
ZEPHYR = LAB / "zephyr"
QEMU = SDK / "hosttools" / "qemu"
VENV = LAB / "venv" / "Scripts"
SOEM = LAB / "soem-v2.0.0"
SOEM_REVISION = "304d1c05eab77dc0d426f1a5cf09c8cc7dc03713"
QEMU_PASS_STATUS = (0x20 << 1) | 1
TEST_NAMES = (
    "periodic_nominal", "periodic_overrun", "preemption", "priority_inheritance",
    "interrupt_event", "fixed_memory", "bounded_queue", "shared_ring", "watchdog",
)


def pinned_soem():
    if not SOEM.exists():
        subprocess.run([
            "git", "clone", "--quiet", "--depth", "1", "--branch", "v2.0.0",
            "https://github.com/OpenEtherCATsociety/SOEM.git", SOEM,
        ], check=True)
    revision = subprocess.check_output(["git", "-C", SOEM, "rev-parse", "HEAD"], text=True).strip()
    if revision != SOEM_REVISION:
        raise RuntimeError(f"Expected SOEM {SOEM_REVISION} in {SOEM}; found {revision}.")
    return SOEM


def build(app, out, clean, cmake_args=(), *, conf="prj.conf"):
    cache = out / "CMakeCache.txt"
    if cache.exists():
        prefix = "CMAKE_CACHEFILE_DIR:INTERNAL="
        for line in cache.read_text(encoding="utf-8").splitlines():
            if line.startswith(prefix) and Path(line.removeprefix(prefix)) != out:
                # West's pristine command uses absolute paths from this cache.
                if out.resolve() != LAB.resolve() / out.name:
                    raise RuntimeError(f"Refusing to reset a build directory outside the lab: {out}")
                print(f"Rebuilding relocated lab output {out}", flush=True)
                shutil.rmtree(out)
                break

    env = dict(os.environ)
    env.update(
        PATH=f"{VENV}{os.pathsep}{env['PATH']}",
        QEMU_BIN_PATH=str(QEMU),
        ZEPHYR_BASE=str(ZEPHYR),
        ZEPHYR_SDK_INSTALL_DIR=str(SDK),
        ZEPHYR_TOOLCHAIN_VARIANT="zephyr",
    )
    source_flags = ()
    if " " in str(app):
        # Zephyr embeds __FILE__ in some assembler section names.
        source_flags = (f'-DEXTRA_CFLAGS="-fmacro-prefix-map={app.as_posix()}=CMAKE_SOURCE_DIR"',)
    cmd = [
        VENV / "west.exe", "build", "--board", "qemu_x86_64",
        "--pristine", "always" if clean else "auto", "--build-dir", out,
        # Zephyr 4.4.1 splits configuration filenames on spaces before resolving them.
        app, "--", f"-DCONF_FILE={conf}",
        f"-DZEPHYR_BASE:PATH={ZEPHYR.as_posix()}",
        f"-DPython3_EXECUTABLE={(VENV / 'python.exe').as_posix()}", *source_flags, *cmake_args,
    ]
    # West computes the source path relative to its working directory on Windows.
    subprocess.run(cmd, cwd=app, env=env, check=True)

    # The pinned x86-64 board uses two ELF32 containers to keep the multiboot
    # loader away from the BIOS region. Run objcopy directly on Windows.
    objcopy = SDK / "gnu" / "x86_64-zephyr-elf" / "bin" / "x86_64-zephyr-elf-objcopy.exe"
    image = out / "zephyr"
    merged = image / "zephyr-qemu.elf"
    locore = image / "zephyr-qemu-locore.elf"
    main = image / "zephyr-qemu-main.elf"
    subprocess.run([objcopy, "-O", "elf32-i386", image / "zephyr.elf", merged], check=True)
    subprocess.run([objcopy, "-j", ".locore", merged, locore], check=True)
    subprocess.run([objcopy, "-R", ".locore", merged, main], check=True)
    return locore, main


def guest_command(images, cpu_count):
    locore, main = images
    return [
        QEMU / "qemu-system-x86_64.exe", "-L", QEMU / "share",
        "-machine", "q35,acpi=off", "-accel", "tcg,thread=single",
        "-cpu", "qemu64,+x2apic,mmx,mmxext,sse,sse2", "-m", "32", "-smp", cpu_count,
        "-display", "none", "-serial", "stdio", "-monitor", "none", "-nic", "none",
        "-no-reboot", "-device", "isa-debug-exit,iobase=0xf4,iosize=0x04",
        "-device", f"loader,file={main.as_posix()}", "-kernel", locore,
    ]


def run_guest(images, log, smoke):
    cmd = guest_command(images, "2" if smoke else "1")
    if not smoke:
        cmd.extend(("-icount", "shift=5,align=off,sleep=off", "-rtc", "clock=vm"))

    deadline = time.monotonic() + 45
    with log.open("wb") as serial:
        with subprocess.Popen(cmd, stdout=serial, stderr=subprocess.STDOUT) as process:
            try:
                if smoke:
                    while process.poll() is None and time.monotonic() < deadline:
                        if b"Hello World!" in log.read_bytes():
                            break
                        time.sleep(0.1)
                else:
                    process.wait(timeout=45)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()

    output = log.read_text(encoding="utf-8", errors="replace")
    print(output, end="", flush=True)
    if smoke:
        passed = "*** Booting Zephyr OS build" in output and "Hello World!" in output
    else:
        lines = output.splitlines()
        passed = process.returncode == QEMU_PASS_STATUS and lines.count("OPENRT64 RESULT PASS") == 1
        passed = passed and all(lines.count(f"OPENRT64 PASS {name}") == 1 for name in TEST_NAMES)
    if not passed:
        raise RuntimeError(f"Unexpected guest result (QEMU exit {process.returncode}). See {log}")
    print(f"Saved serial log to {log}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target",
                        choices=("all", "smoke", "periodic", "fast", "control", "ethernet", "soem"),
                        default="all", help="select a guest (the GPLv3 SOEM lab is opt-in)")
    parser.add_argument("--clean", action="store_true", help="configure and compile selected guests from scratch")
    parser.add_argument("--repeat", type=int, choices=range(1, 21), default=1, metavar="1..20",
                        help="number of periodic or SOEM guest boots")
    args = parser.parse_args()
    if " " in str(LAB):
        parser.error("Set OPENRT64_LAB_DIR to a lab directory without spaces and run setup.ps1 there. "
                     "The pinned Zephyr compiler flags use unquoted paths inside the lab.")
    if not (LAB / ".west" / "config").exists() or not (QEMU / "qemu-system-x86_64.exe").exists():
        parser.error("Run tools/qemu/setup.ps1 first.")

    logs = LAB / "logs"
    logs.mkdir(exist_ok=True)
    if args.target in ("all", "smoke"):
        images = build(ZEPHYR / "samples" / "hello_world", LAB / "smoke", args.clean)
        run_guest(images, logs / "smoke.log", smoke=True)
    if args.target in ("all", "periodic"):
        images = build(ROOT / "rtos" / "periodic", LAB / "periodic", args.clean)
        for index in range(1, args.repeat + 1):
            run_guest(images, logs / f"periodic-{index:02}.log", smoke=False)
    if args.target in ("all", "fast"):
        app = ROOT / "rtos" / "periodic"
        images = build(app, LAB / "periodic-fast", args.clean,
                       ("-DOPENRT64_PERIOD_US=100", "-DEXTRA_CONF_FILE=advanced.conf"))
        for index in range(1, args.repeat + 1):
            run_guest(images, logs / f"periodic-fast-{index:02}.log", smoke=False)
    if args.target in ("all", "control"):
        images = build(ROOT / "rtos" / "control", LAB / "control", args.clean)
        run_control(guest_command(images, "1"), logs / "control.log")
    if args.target in ("all", "ethernet"):
        images = build(ROOT / "rtos" / "raw_ethernet", LAB / "raw-ethernet", args.clean)
        run_ethernet(guest_command(images, "1"), logs / "raw-ethernet.log", QEMU_PASS_STATUS,
                     exchange_raw, "OPENRT64 RAW ETHERNET PASS")
    if args.target == "soem":
        images = build(ROOT / "rtos" / "soem", LAB / "soem-zephyr", args.clean,
                       ("-DEXTRA_CONF_FILE=lab.conf", f"-DSOEM_SOURCE_DIR={pinned_soem().as_posix()}"),
                       conf="../raw_ethernet/prj.conf")
        for index in range(1, args.repeat + 1):
            run_ethernet(guest_command(images, "1"), logs / f"soem-zephyr-{index:02}.log",
                         QEMU_PASS_STATUS, exchange_soem, "OPENRT64 SOEM PASS")


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        sys.exit(str(error))
