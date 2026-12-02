"""Exercise EtherCAT AL-status reads over a loopback-only QEMU Ethernet link."""
# SPDX-License-Identifier: MIT

import socket
import struct
import subprocess

from control import receive_exact


def receive_request(peer, index=None):
    length, = struct.unpack("!I", receive_exact(peer, 4))
    if length != 60:
        raise RuntimeError(f"Unexpected Ethernet frame length {length}.")
    frame = receive_exact(peer, length)
    if index is None:
        index = frame[17]
    expected = bytes((0x88, 0xa4, 0x0e, 0x10, 0x07, index, 0, 0, 0x30, 1, 2, 0, 0, 0))
    if frame[:6] != b"\xff" * 6 or frame[12:26] != expected or any(frame[26:]):
        raise RuntimeError(f"Unexpected EtherCAT request {frame.hex()}.")
    return frame


def status_reply(request, status, wkc):
    # The Zephyr e1000 driver does not enable broadcast reception.
    return request[6:12] + request[6:26] + struct.pack("<HH", status, wkc) + request[30:]


def send_frame(peer, frame):
    peer.sendall(struct.pack("!I", len(frame)) + frame)


def exchange_raw(peer):
    reply = status_reply(receive_request(peer, 0x41), 2, 1)
    send_frame(peer, reply)
    receive_request(peer, 0x42)
    send_frame(peer, reply)


def next_transaction(peer, previous, used_indices):
    while True:
        request = receive_request(peer)
        if request == previous:
            continue  # SOEM retransmits the same datagram until its timeout.
        if request[17] in used_indices:
            raise RuntimeError(f"Unexpected reuse of EtherCAT index {request[17]}.")
        used_indices.add(request[17])
        return request


def exchange_soem(peer):
    first = receive_request(peer)
    used_indices = {first[17]}
    reply = status_reply(first, 2, 1)
    send_frame(peer, reply)
    silent = next_transaction(peer, first, used_indices)
    stale = next_transaction(peer, silent, used_indices)
    send_frame(peer, reply)
    # This frame has the active index but declares the wrong EtherCAT length.
    malformed = bytearray(status_reply(stale, 2, 1))
    malformed[14] -= 1
    send_frame(peer, malformed)
    recovery = next_transaction(peer, stale, used_indices)
    send_frame(peer, status_reply(recovery, 4, 2))


def run_ethernet(cmd, log, pass_status, exchange, marker):
    with socket.socket() as listener, log.open("wb") as serial:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(15)
        port = listener.getsockname()[1]
        cmd = [*cmd, "-netdev", f"socket,id=wire,connect=127.0.0.1:{port}",
               "-device", "e1000,netdev=wire"]
        with subprocess.Popen(cmd, stdout=serial, stderr=subprocess.STDOUT) as process:
            try:
                peer, _ = listener.accept()
                with peer:
                    peer.settimeout(5)
                    peer.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    exchange(peer)
                    code = process.wait(timeout=10)
            finally:
                if process.poll() is None:
                    process.kill()
                process.wait()

    output = log.read_text(encoding="utf-8", errors="replace")
    print(output, end="", flush=True)
    if code != pass_status or output.splitlines().count(marker) != 1:
        raise RuntimeError(f"Unexpected Ethernet test result ({code}). See {log}")
