"""Build and run the OpenRT64 QEMU lab on Windows."""
# SPDX-License-Identifier: MIT

import argparse
from contextlib import contextmanager, ExitStack
from functools import partial
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
from audit_periodic import audit_periodic, describe_periodic
from control import run_console, run_control
from correlate_pdo import audit_wire, describe_tx_stages, slots_for
from raw_ethernet import exchange_raw, exchange_soem, run_ethernet


ROOT = Path(__file__).resolve().parents[2]
LAB = Path(os.environ.get("OPENRT64_LAB_DIR") or ROOT / "build" / "lab").resolve()
SDK = LAB / "zephyr-sdk-1.0.1"
ZEPHYR = LAB / "zephyr"
QEMU = SDK / "hosttools" / "qemu"
QEMU_BINARY = QEMU / "qemu-system-x86_64.exe"
VENV = LAB / "venv" / "Scripts"
SOEM = LAB / "soem-v2.0.0"
SOEM_REVISION = "304d1c05eab77dc0d426f1a5cf09c8cc7dc03713"
QEMU_PASS_STATUS = (0x20 << 1) | 1
TEST_NAMES = (
    "periodic_nominal", "periodic_overrun", "preemption", "priority_inheritance",
    "interrupt_event", "fixed_memory", "bounded_queue", "shared_ring", "channel_restart", "watchdog",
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
    subprocess.run(cmd, cwd=app, env=env, stdin=subprocess.DEVNULL, check=True)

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


def guest_command(images, cpu_count, *, rdrand=False, qemu=QEMU_BINARY, accelerator="tcg",
                  whpx_irqchip="off"):
    locore, main = images
    cpu = "qemu64,+x2apic,mmx,mmxext,sse,sse2" + (",+rdrand" if rdrand else "")
    machine = "q35,acpi=off"
    if accelerator == "whpx":
        machine += f",kernel-irqchip={whpx_irqchip}"
    elif accelerator == "tcg":
        accelerator = "tcg,thread=single"
    return [
        qemu, "-L", qemu.parent / "share",
        "-machine", machine, "-accel", accelerator,
        "-cpu", cpu, "-m", "32", "-smp", cpu_count,
        "-display", "none", "-serial", "stdio", "-monitor", "none", "-nic", "none",
        "-no-reboot", "-device", "isa-debug-exit,iobase=0xf4,iosize=0x04",
        "-device", f"loader,file={main.as_posix()}", "-kernel", locore,
    ]


def run_guest(images, log, smoke, *, period_us=None):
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
        try:
            audit = audit_periodic(lines, expected_period_us=period_us)
        except ValueError as error:
            raise RuntimeError(f"Invalid periodic capture in {log}. {error}") from error
        print(*describe_periodic(audit), sep="\n", flush=True)
        passed = process.returncode == QEMU_PASS_STATUS and lines.count("OPENRT64 RESULT PASS") == 1
        passed = passed and all(lines.count(f"OPENRT64 PASS {name}") == 1 for name in TEST_NAMES)
        passed = passed and audit.passed
    if not passed:
        raise RuntimeError(f"Unexpected guest result (QEMU exit {process.returncode}). See {log}")
    print(f"Saved serial log to {log}", flush=True)


def stop_worker(worker):
    if worker.poll() is None:
        worker.terminate()
    worker.wait()


@contextmanager
def cpu_load(workers):
    # Give every worker a lifetime limit even if the runner is interrupted.
    workload = (
        "from hashlib import pbkdf2_hmac\n"
        "from time import monotonic\n"
        "deadline = monotonic() + 60\n"
        "while monotonic() < deadline:\n"
        "    pbkdf2_hmac('sha256', b'openrt64', b'lab workload', 50000)\n"
    )
    # Launch the worker itself so Windows cleanup does not target a venv launcher.
    python = Path(sys.base_prefix) / "python.exe"
    with ExitStack() as cleanup:
        processes = []
        for _ in range(workers):
            worker = subprocess.Popen([python, "-c", workload])
            cleanup.callback(stop_worker, worker)
            processes.append(worker)
        yield
        if any(worker.poll() is not None for worker in processes):
            raise RuntimeError("A CPU load worker exited before the timing boot finished.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target",
                        choices=("all", "smoke", "periodic", "fast", "control", "ethernet", "soem", "soem-timing"),
                        default="all", help="select a guest (the GPLv3 SOEM lab is opt-in)")
    parser.add_argument("--clean", action="store_true", help="configure and compile selected guests from scratch")
    parser.add_argument("--repeat", type=int, choices=range(1, 21), default=1, metavar="1..20",
                        help="number of periodic or SOEM guest boots")
    parser.add_argument("--control-console", action="store_true",
                        help="open an operator console for the control guest")
    parser.add_argument("--soem-sleep-release", action="store_true",
                        help="compare tick-sleep releases in the SOEM timing guest")
    parser.add_argument("--soem-period-us", type=int, choices=(100, 1000), default=1000,
                        help="scheduled SOEM timing period in microseconds (default: 1000)")
    parser.add_argument("--soem-warmup", action="store_true",
                        help="verify three zero-output exchanges before each SOEM timing phase")
    parser.add_argument("--soem-accel", choices=("tcg", "whpx"), default="tcg",
                        help="accelerator for the SOEM guests (default: tcg)")
    parser.add_argument("--soem-whpx-irqchip", choices=("off", "on"),
                        help="compare QEMU and WHPX local APIC emulation (WHPX default: off)")
    parser.add_argument("--soem-qemu", type=Path, metavar="EXE",
                        help="Windows QEMU executable for the SOEM guests")
    parser.add_argument("--soem-transport", choices=("tcp", "udp"),
                        help="host loopback transport for the SOEM fixture (default: tcp)")
    max_workers = os.cpu_count() or 1
    parser.add_argument("--soem-load-workers", type=int, default=0, metavar="N",
                        help=f"CPU load workers per SOEM timing boot (0 to {max_workers})")
    parser.add_argument("--soem-host-trace", action="store_true",
                        help="record Windows thread counters and loopback timestamps")
    parser.add_argument("--soem-tx-trace", action="store_true",
                        help="record guest e1000 transmit stages in a separate timing build")
    parser.add_argument("--soem-tx-clock", choices=("hpet", "tsc"),
                        help="clock for e1000 transmit checkpoints (default: hpet)")
    parser.add_argument("--soem-tx-socket", action="store_true",
                        help="break down packet allocation and copy with the TSC transmit probes")
    parser.add_argument("--soem-tx-no-wait", action="store_true",
                        help="use fail-fast allocation on nonblocking raw packet sends")
    parser.add_argument("--soem-tx-pool-test", action="store_true",
                        help="exhaust transmit buffers and packet objects before the scheduling phases")
    parser.add_argument("--soem-rx-trace", action="store_true",
                        help="trace e1000 interrupt, RX worker and delivery to the SOEM socket")
    parser.add_argument("--soem-wire-trace", action="store_true",
                        help="capture QEMU frames and late guest e1000 descriptor observations")
    parser.add_argument("--soem-rx-path-trace", action="store_true",
                        help="follow each guest PDO descriptor through RX worker, AF_PACKET and SOEM")
    parser.add_argument("--soem-rx-poll-trace", action="store_true",
                        help="trace cyclic SOEM wait budget, socket polls and exit reason")
    parser.add_argument("--soem-model-trace", action="store_true",
                        help="capture e1000 model writeback and RX pin edges using patched Windows QEMU")
    parser.add_argument("--soem-model-tx-trace", action="store_true",
                        help="trace the e1000 TDT handler and network send in the WHPX model capture")
    parser.add_argument("--soem-model-net-trace", action="store_true",
                        help="time the PCAP filter and Windows UDP send inside the QEMU transmit call")
    parser.add_argument("--soem-fixture-wait-trace", action="store_true",
                        help="trace UDP fixture select entry, readiness and receive return")
    parser.add_argument("--soem-no-pcap", action="store_true",
                        help="omit the QEMU PCAP filter and audit fixture and e1000 model evidence")
    args = parser.parse_args()
    if args.control_console and args.target != "control":
        parser.error("--control-console requires --target control")
    if args.soem_sleep_release and args.target != "soem-timing":
        parser.error("--soem-sleep-release requires --target soem-timing")
    if args.soem_period_us != 1000 and args.target != "soem-timing":
        parser.error("A 100 us period requires --target soem-timing")
    if args.soem_warmup and args.target != "soem-timing":
        parser.error("--soem-warmup requires --target soem-timing")
    custom_qemu = args.soem_qemu is not None
    if (custom_qemu or args.soem_accel != "tcg") and args.target not in ("soem", "soem-timing"):
        parser.error("--soem-accel and --soem-qemu apply to --target soem or soem-timing")
    if args.soem_whpx_irqchip is not None and (args.target not in ("soem", "soem-timing") or
                                             args.soem_accel != "whpx"):
        parser.error("--soem-whpx-irqchip requires --soem-accel whpx with --target soem or soem-timing")
    if args.soem_transport is not None and args.target not in ("soem", "soem-timing"):
        parser.error("--soem-transport applies to --target soem or soem-timing")
    soem_qemu = args.soem_qemu.resolve() if custom_qemu else QEMU_BINARY
    if custom_qemu and not soem_qemu.is_file():
        parser.error(f"QEMU executable unavailable: {soem_qemu}")
    if not 0 <= args.soem_load_workers <= max_workers:
        parser.error(f"--soem-load-workers must be between 0 and {max_workers}")
    if args.soem_load_workers and args.target != "soem-timing":
        parser.error("--soem-load-workers requires --target soem-timing")
    if args.soem_host_trace and args.target != "soem-timing":
        parser.error("--soem-host-trace requires --target soem-timing")
    if args.soem_tx_trace and args.target != "soem-timing":
        parser.error("--soem-tx-trace requires --target soem-timing")
    tx_tsc = args.soem_tx_clock == "tsc"
    if args.soem_tx_clock is not None and not args.soem_tx_trace:
        parser.error("--soem-tx-clock requires --soem-tx-trace")
    if args.soem_tx_socket and not tx_tsc:
        parser.error("--soem-tx-socket requires --soem-tx-clock tsc")
    if args.soem_rx_trace and not tx_tsc:
        parser.error("--soem-rx-trace requires --soem-tx-trace and --soem-tx-clock tsc")
    if args.soem_wire_trace and not args.soem_rx_trace:
        parser.error("--soem-wire-trace requires --soem-rx-trace")
    if args.soem_rx_path_trace and not args.soem_wire_trace:
        parser.error("--soem-rx-path-trace requires --soem-wire-trace")
    if args.soem_rx_poll_trace and not args.soem_rx_path_trace:
        parser.error("--soem-rx-poll-trace requires --soem-rx-path-trace")
    if args.soem_model_tx_trace and not (args.soem_model_trace and args.soem_accel == "whpx"):
        parser.error("--soem-model-tx-trace requires --soem-model-trace and --soem-accel whpx")
    if args.soem_model_net_trace and not (args.soem_model_tx_trace and args.soem_transport == "udp"):
        parser.error("--soem-model-net-trace requires --soem-model-tx-trace and --soem-transport udp")
    if (args.soem_fixture_wait_trace or args.soem_no_pcap) and not args.soem_model_net_trace:
        parser.error("--soem-fixture-wait-trace and --soem-no-pcap require --soem-model-net-trace")
    if args.soem_model_trace:
        if not args.soem_wire_trace or not custom_qemu:
            parser.error("--soem-model-trace requires --soem-wire-trace and a patched --soem-qemu")
        events = subprocess.check_output([soem_qemu, "-trace", "help"], text=True).split()
        required_events = {"e1000_openrt64_rx", "e1000_openrt64_irq"}
        if args.soem_model_tx_trace:
            required_events.add("e1000_openrt64_tx")
        if args.soem_model_net_trace:
            required_events.add("e1000_openrt64_net")
        if not required_events.issubset(events):
            parser.error("--soem-model-trace requires the OpenRT64 QEMU e1000 trace patch")
    if args.soem_tx_no_wait and args.target not in ("soem", "soem-timing"):
        parser.error("--soem-tx-no-wait applies to --target soem or soem-timing")
    if args.soem_tx_pool_test and args.target != "soem-timing":
        parser.error("--soem-tx-pool-test requires --target soem-timing")
    if " " in str(LAB):
        parser.error("Set OPENRT64_LAB_DIR to a lab directory without spaces and run setup.ps1 there. "
                     "The pinned Zephyr compiler flags use unquoted paths inside the lab.")
    if not (LAB / ".west" / "config").exists() or not QEMU_BINARY.exists():
        parser.error("Run tools/qemu/setup.ps1 first.")

    logs = LAB / "logs"
    logs.mkdir(exist_ok=True)
    if args.target in ("all", "smoke"):
        images = build(ZEPHYR / "samples" / "hello_world", LAB / "smoke", args.clean)
        run_guest(images, logs / "smoke.log", smoke=True)
    if args.target in ("all", "periodic"):
        images = build(ROOT / "rtos" / "periodic", LAB / "periodic", args.clean)
        for index in range(1, args.repeat + 1):
            run_guest(images, logs / f"periodic-{index:02}.log", smoke=False, period_us=1000)
    if args.target in ("all", "fast"):
        app = ROOT / "rtos" / "periodic"
        images = build(app, LAB / "periodic-fast", args.clean,
                       ("-DOPENRT64_PERIOD_US=100", "-DEXTRA_CONF_FILE=advanced.conf"))
        for index in range(1, args.repeat + 1):
            run_guest(images, logs / f"periodic-fast-{index:02}.log", smoke=False, period_us=100)
    if args.target in ("all", "control"):
        images = build(ROOT / "rtos" / "control", LAB / "control", args.clean)
        cmd = guest_command(images, "1")
        if args.control_console:
            run_console(cmd, logs / "control-console.log")
        else:
            run_control(cmd, logs / "control.log")
    if args.target in ("all", "ethernet"):
        images = build(ROOT / "rtos" / "raw_ethernet", LAB / "raw-ethernet", args.clean)
        run_ethernet(guest_command(images, "1"), logs / "raw-ethernet.log", QEMU_PASS_STATUS,
                     exchange_raw, "OPENRT64 RAW ETHERNET PASS")
    if args.target in ("soem", "soem-timing"):
        if custom_qemu or args.soem_accel != "tcg":
            version = subprocess.check_output([soem_qemu, "--version"], text=True).splitlines()[0]
            print(f"SOEM accelerator={args.soem_accel} {version} ({soem_qemu})", flush=True)
        whpx_irqchip = args.soem_whpx_irqchip or "off"
        if args.soem_accel == "whpx":
            print(f"SOEM WHPX kernel-irqchip={whpx_irqchip}", flush=True)
        timing = args.target == "soem-timing"
        name = args.target if timing else "soem-zephyr"
        fast = args.soem_period_us == 100
        if fast:
            name += "-100us"
        if args.soem_sleep_release:
            name += "-sleep"
        if args.soem_warmup:
            name += "-warmup"
        if args.soem_tx_trace:
            name += "-tx-tsc" if tx_tsc else "-tx"
        if args.soem_tx_socket:
            name += "-socket"
        if args.soem_tx_no_wait:
            name += "-no-wait"
        if args.soem_tx_pool_test:
            name += "-pool"
        if args.soem_rx_trace:
            name += "-rx"
        if args.soem_wire_trace:
            name += "-wire"
        if args.soem_rx_path_trace:
            name += "-rx-path"
        if args.soem_rx_poll_trace:
            name += "-rx-poll"
        build_args = ["-DEXTRA_CONF_FILE=lab.conf", f"-DSOEM_SOURCE_DIR={pinned_soem().as_posix()}",
                      f"-DOPENRT64_SOEM_TIMING={'ON' if timing else 'OFF'}",
                      f"-DOPENRT64_SOEM_SPIN_RELEASE={'OFF' if args.soem_sleep_release else 'ON'}",
                      f"-DOPENRT64_SOEM_WARMUP={'ON' if args.soem_warmup else 'OFF'}",
                      f"-DOPENRT64_SOEM_TX_TRACE={'ON' if args.soem_tx_trace else 'OFF'}",
                      f"-DOPENRT64_SOEM_TX_TSC={'ON' if tx_tsc else 'OFF'}",
                      f"-DOPENRT64_SOEM_TX_SOCKET={'ON' if args.soem_tx_socket else 'OFF'}",
                      f"-DOPENRT64_SOEM_TX_NO_WAIT={'ON' if args.soem_tx_no_wait else 'OFF'}",
                      f"-DOPENRT64_SOEM_TX_POOL_TEST={'ON' if args.soem_tx_pool_test else 'OFF'}",
                      f"-DOPENRT64_SOEM_RX_TRACE={'ON' if args.soem_rx_trace else 'OFF'}",
                      f"-DOPENRT64_SOEM_WIRE_TRACE={'ON' if args.soem_wire_trace else 'OFF'}",
                      f"-DOPENRT64_SOEM_RX_PATH_TRACE={'ON' if args.soem_rx_path_trace else 'OFF'}",
                      f"-DOPENRT64_SOEM_RX_POLL_TRACE={'ON' if args.soem_rx_poll_trace else 'OFF'}",
                      f"-DOPENRT64_SOEM_PERIOD_US={args.soem_period_us}"]
        if fast:
            build_args.append("-DCONFIG_SYS_CLOCK_TICKS_PER_SEC=100000")
        if args.soem_rx_trace:
            control_block_size = 48 if args.soem_rx_path_trace else 40
            build_args.extend(("-DCONFIG_NET_PKT_CONTROL_BLOCK=y",
                               f"-DCONFIG_NET_PKT_CONTROL_BLOCK_SIZE={control_block_size}"))
        images = build(ROOT / "rtos" / "soem", LAB / name, args.clean, build_args,
                       conf="../raw_ethernet/prj.conf")
        log_name = f"{name}-load{args.soem_load_workers}" if args.soem_load_workers else name
        if custom_qemu:
            log_name += f"-{args.soem_accel}"
        elif args.soem_accel == "whpx":
            log_name += "-whpx-sdk"
        if whpx_irqchip == "on":
            log_name += "-irqchip-on"
        if args.soem_transport is not None:
            log_name += f"-{args.soem_transport}"
        if args.soem_host_trace:
            log_name += "-host"
        if args.soem_model_trace:
            log_name += "-model"
        if args.soem_model_tx_trace:
            log_name += "-tx"
        if args.soem_model_net_trace:
            log_name += "-net"
        if args.soem_fixture_wait_trace:
            log_name += "-wait"
        if args.soem_no_pcap:
            log_name += "-no-pcap"
        if timing:
            print(f"SOEM timing period_us={args.soem_period_us} load_workers={args.soem_load_workers} "
                  f"logical_cpus={max_workers}", flush=True)
        failed = 0
        previous_boot_prime = None
        command = guest_command(images, "1", rdrand=True, qemu=soem_qemu, accelerator=args.soem_accel,
                                whpx_irqchip=whpx_irqchip)
        for index in range(1, args.repeat + 1):
            marker = "OPENRT64 SOEM TIMING CAPTURED" if timing else "OPENRT64 SOEM PASS"
            log = logs / f"{log_name}-{index:02}.log"
            fixture_log = thread_log = None
            capture_path = log.with_suffix(".pcap") if args.soem_wire_trace else None
            pcap = None if args.soem_no_pcap else capture_path
            model_log = log.with_suffix(".e1000.log") if args.soem_model_trace else None
            boot_command = command.copy()
            if model_log:
                boot_command.extend(("-D", model_log, "-trace", "enable=e1000_openrt64_rx",
                                     "-trace", "enable=e1000_openrt64_irq"))
                if args.soem_model_tx_trace:
                    boot_command.extend(("-trace", "enable=e1000_openrt64_tx"))
                if args.soem_model_net_trace:
                    boot_command.extend(("-trace", "enable=e1000_openrt64_net"))
            if args.soem_host_trace or args.soem_wire_trace:
                fixture_log = log.with_suffix(".fixture.json")
            if args.soem_host_trace:
                thread_log = log.with_suffix(".threads.json")
            try:
                if fixture_log is not None:
                    for output in filter(None, (log, fixture_log, thread_log, capture_path, model_log)):
                        output.unlink(missing_ok=True)
                with cpu_load(args.soem_load_workers):
                    startup_prime = run_ethernet(
                        boot_command, log, QEMU_PASS_STATUS,
                        partial(exchange_soem, timing=timing, warmup=args.soem_warmup,
                                pool_test=args.soem_tx_pool_test, fixture_log=fixture_log,
                                previous_boot_prime=previous_boot_prime, wire_trace=args.soem_wire_trace,
                                fixture_wait=args.soem_fixture_wait_trace, pcap_enabled=not args.soem_no_pcap),
                        marker, thread_log=thread_log, accelerator=args.soem_accel,
                        transport=args.soem_transport or "tcp", pcap=pcap)
                    if not timing:
                        previous_boot_prime = startup_prime
                if tx_tsc:
                    lines = log.read_text(encoding="utf-8").splitlines()
                    try:
                        for phase in ("nominal", "fault"):
                            describe_tx_stages(lines, phase, slots_for(lines, phase), require_tsc=True,
                                               require_socket=args.soem_tx_socket, require_rx=args.soem_rx_trace)
                    except (KeyError, ValueError) as error:
                        raise RuntimeError(f"Invalid TSC timing trace for {phase}: {error}") from error
                    if args.soem_wire_trace:
                        try:
                            audit_wire(log, lines, required=True, require_model=args.soem_model_trace,
                                       require_transmit=args.soem_model_tx_trace,
                                       require_network=args.soem_model_net_trace, expect_pcap=not args.soem_no_pcap,
                                       expect_wait=args.soem_fixture_wait_trace, require_rx_path=args.soem_rx_path_trace,
                                       require_rx_poll=args.soem_rx_poll_trace)
                        except (KeyError, ValueError) as error:
                            raise RuntimeError(f"Invalid QEMU PDO capture: {error}") from error
            except (OSError, RuntimeError, subprocess.SubprocessError) as error:
                if not timing:
                    raise
                failed += 1
                print(f"SOEM timing boot {index} failed ({error}). Guest log: {log}", flush=True)
        if failed:
            raise RuntimeError(f"SOEM timing captured {args.repeat - failed}/{args.repeat} boots.")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        sys.exit(str(error))
