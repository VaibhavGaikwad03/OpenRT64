"""Exercise the OpenRT64 management protocol over an isolated QEMU serial link."""
# SPDX-License-Identifier: MIT

import socket
import struct
import subprocess
import time


FRAME = struct.Struct("<4sBBHII")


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


def run_control(cmd, log):
    with socket.socket() as listener, log.open("wb") as serial:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(15)
        port = listener.getsockname()[1]
        cmd = [*cmd, "-chardev", f"socket,id=control,host=127.0.0.1,port={port},nodelay=on",
               "-serial", "chardev:control"]
        with subprocess.Popen(cmd, stdout=serial, stderr=subprocess.STDOUT) as process:
            try:
                peer, _ = listener.accept()
                with peer:
                    peer.settimeout(5)
                    until = time.monotonic() + 10
                    while b"OPENRT64 CONTROL READY" not in log.read_bytes():
                        if process.poll() is not None or time.monotonic() >= until:
                            raise RuntimeError("The control guest did not report readiness.")
                        time.sleep(0.025)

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
                    if expect_reply(peer, 0x7f, 6) != 1:
                        raise RuntimeError("Unexpected protocol error code for a nonzero request value.")
                    request(peer, 0x21, 7)
                    if expect_reply(peer, 0x7f, 7) != 1:
                        raise RuntimeError("Unexpected protocol error code for an unknown operation.")
                    request(peer, 2, 8, split=True)
                    final = expect_reply(peer, 2, 8)
                    if final < after:
                        raise RuntimeError("The guest release counter went backward.")
            finally:
                if process.poll() is None:
                    process.kill()
                process.wait()

    print(f"Control PASS tick_rate={rate} releases_before={before} releases_after={after} "
          f"releases_final={final} malformed_and_unknown_cases=4. See {log}", flush=True)
