"""Use the OpenRT64 management protocol over an isolated QEMU serial link."""
# SPDX-License-Identifier: MIT

from contextlib import contextmanager
from itertools import count
import socket
import struct
import subprocess
import sys
import time


FRAME = struct.Struct("<4sBBHII")
TELEMETRY_PERIOD = 0x03
SET_TELEMETRY_PERIOD = 0x04
TELEMETRY_COUNT = 0x05
SEMANTIC_ERROR = 0x7f


def request(peer, opcode, sequence, value=0, version=1, reserved=0, split=False):
    frame = FRAME.pack(b"OR64", version, opcode, reserved, sequence, value)
    if split:
        peer.sendall(frame[:5])
        time.sleep(0.02)
        frame = frame[5:]
    peer.sendall(frame)


def expect_reply(peer, opcode, sequence):
    frame = receive_exact(peer, FRAME.size)
    magic, version, reply, reserved, echoed, value = FRAME.unpack(frame)
    if (magic, version, reply, reserved, echoed) != (b"OR64", 1, opcode | 0x80, 0, sequence):
        raise RuntimeError(f"Unexpected control response {frame.hex()}.")
    return value


def receive_exact(peer, count):
    frame = bytearray()
    while len(frame) < count:
        fragment = peer.recv(count - len(frame))
        if not fragment:
            raise RuntimeError("The QEMU lab link closed during a response.")
        frame.extend(fragment)
    return frame


def check_telemetry(peer):
    sequence = 9

    def exchange(opcode, value=0, *, error=False):
        nonlocal sequence
        request(peer, opcode, sequence, value)
        result = expect_reply(peer, SEMANTIC_ERROR if error else opcode, sequence)
        sequence += 1
        return result

    if exchange(TELEMETRY_PERIOD) != 100:
        raise RuntimeError("Unexpected initial telemetry period.")
    for invalid in (0, 9, 1001, 0xffffffff):
        if exchange(SET_TELEMETRY_PERIOD, invalid, error=True) != 1:
            raise RuntimeError(f"Unexpected error for telemetry period {invalid}.")
    if exchange(TELEMETRY_PERIOD, 1, error=True) != 1 or exchange(TELEMETRY_PERIOD) != 100:
        raise RuntimeError("Invalid telemetry requests changed the configuration.")

    releases_before = exchange(2)
    if exchange(SET_TELEMETRY_PERIOD, 1000) != 1000 or exchange(TELEMETRY_PERIOD) != 1000:
        raise RuntimeError("The maximum telemetry period did not take effect.")
    slow = exchange(TELEMETRY_COUNT)
    time.sleep(0.15)
    slow_after = exchange(TELEMETRY_COUNT)
    releases_after = exchange(2)
    if not 0 < releases_after - releases_before < 1000 or slow_after != slow:
        raise RuntimeError("The slow telemetry interval did not hold while the release counter advanced.")

    if exchange(SET_TELEMETRY_PERIOD, 10) != 10 or exchange(TELEMETRY_PERIOD) != 10:
        raise RuntimeError("The minimum telemetry period did not take effect.")
    fast = exchange(TELEMETRY_COUNT)
    time.sleep(0.15)
    increment = (exchange(TELEMETRY_COUNT) - fast) & 0xffffffff
    if increment == 0 or exchange(SET_TELEMETRY_PERIOD, 100) != 100 or exchange(TELEMETRY_PERIOD) != 100:
        raise RuntimeError("Fast telemetry did not advance or the default could not be restored.")
    return increment


@contextmanager
def control_guest(cmd, log):
    with socket.socket() as listener, log.open("wb") as serial:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(15)
        port = listener.getsockname()[1]
        cmd = [*cmd, "-chardev", f"socket,id=control,host=127.0.0.1,port={port},nodelay=on",
               "-serial", "chardev:control"]
        with subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=serial,
                              stderr=subprocess.STDOUT) as process:
            try:
                peer, _ = listener.accept()
                with peer:
                    peer.settimeout(5)
                    until = time.monotonic() + 10
                    while b"OPENRT64 CONTROL READY" not in log.read_bytes():
                        if process.poll() is not None or time.monotonic() >= until:
                            raise RuntimeError("The control guest did not report readiness.")
                        time.sleep(0.025)

                    yield peer
            finally:
                if process.poll() is None:
                    process.kill()
                process.wait()


def run_control(cmd, log):
    with control_guest(cmd, log) as peer:
        request(peer, 1, 0x01020304, split=True)
        rate = expect_reply(peer, 1, 0x01020304)
        if rate != 10000:
            raise RuntimeError(f"Unexpected guest tick rate {rate}.")
        request(peer, 2, 2)
        before = expect_reply(peer, 2, 2)
        time.sleep(0.15)
        request(peer, 2, 3)
        after = expect_reply(peer, 2, 3)
        if after <= before:
            raise RuntimeError("The periodic count did not increase during peer silence.")

        request(peer, 1, 4, version=2)
        request(peer, 1, 5, reserved=1)
        request(peer, 1, 6, value=1)
        if expect_reply(peer, SEMANTIC_ERROR, 6) != 1:
            raise RuntimeError("Unexpected protocol error code for a nonzero request value.")
        request(peer, 0x21, 7)
        if expect_reply(peer, SEMANTIC_ERROR, 7) != 1:
            raise RuntimeError("Unexpected protocol error code for an unknown operation.")
        request(peer, 2, 8, split=True)
        final = expect_reply(peer, 2, 8)
        if final < after:
            raise RuntimeError("The guest release counter went backward.")
        telemetry_increment = check_telemetry(peer)

    print(f"Control PASS tick_rate={rate} releases_before={before} releases_after={after} "
          f"releases_final={final} malformed_and_unknown_cases=4 "
          f"telemetry_slow_increment=0 telemetry_fast_increment={telemetry_increment}. See {log}", flush=True)


CONTROL_COMMANDS = "Enter status, get-period, get-count, set-period MS (10..1000), help, or exit."


def run_console(cmd, log):
    interactive = sys.stdin.isatty()
    with control_guest(cmd, log) as peer:
        sequences = count(1)

        def exchange(opcode, value=0):
            sequence = next(sequences) & 0xffffffff
            request(peer, opcode, sequence, value)
            return expect_reply(peer, opcode, sequence)

        print(f"OpenRT64 control guest ready. Logging to {log}", flush=True)
        if interactive:
            print(CONTROL_COMMANDS)
        while True:
            try:
                words = input("openrt64> " if interactive else "").split()
            except EOFError:
                return
            if not words:
                continue
            if words == ["exit"]:
                return
            if words == ["help"]:
                print(CONTROL_COMMANDS, flush=True)
            elif words == ["status"]:
                rate = exchange(1)
                releases = exchange(2)
                print(f"tick_rate_hz={rate} release_count={releases}", flush=True)
            elif words == ["get-period"]:
                period = exchange(TELEMETRY_PERIOD)
                print(f"telemetry_period_ms={period}", flush=True)
            elif words == ["get-count"]:
                samples = exchange(TELEMETRY_COUNT)
                print(f"telemetry_count={samples}", flush=True)
            elif (len(words) == 2 and words[0] == "set-period" and len(words[1]) <= 4
                  and words[1].isascii() and words[1].isdigit() and 10 <= int(words[1]) <= 1000):
                period = int(words[1])
                try:
                    if exchange(SET_TELEMETRY_PERIOD, period) != period:
                        raise RuntimeError("The acknowledgment echoed a different period.")
                except (OSError, RuntimeError) as error:
                    raise RuntimeError(f"Period write outcome is unknown. Ending the demo. {error}") from error
                print(f"telemetry_period_ms={period}", flush=True)
            elif interactive:
                print(f"Invalid command. {CONTROL_COMMANDS}", file=sys.stderr)
            else:
                raise RuntimeError(f"Invalid command: {' '.join(words)}. {CONTROL_COMMANDS}")
