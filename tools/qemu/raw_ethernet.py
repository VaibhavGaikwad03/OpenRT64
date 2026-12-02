"""Exercise EtherCAT over a loopback-only QEMU Ethernet link."""
# SPDX-License-Identifier: MIT

import socket
import struct
import subprocess

from control import receive_exact
from ethercat_slave import ACK, ALCTL, BWR, BRD, DLALIAS, INIT, LRW, TYPE, Datagram, SyntheticSlave


def receive_frame(peer):
    length, = struct.unpack("!I", receive_exact(peer, 4))
    if not 60 <= length <= 1514:
        raise RuntimeError(f"Unexpected Ethernet frame length {length}.")
    return receive_exact(peer, length)


def receive_request(peer, index=None):
    frame = receive_frame(peer)
    if index is None:
        index = frame[17]
    expected = bytes((0x88, 0xa4, 0x0e, 0x10, 0x07, index, 0, 0, 0x30, 1, 2, 0, 0, 0))
    if len(frame) != 60 or frame[:6] != b"\xff" * 6 or frame[12:26] != expected or any(frame[26:]):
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
    slave = SyntheticSlave()
    previous = exchange_discovery(peer, slave, recovery)
    previous = exchange_pdo(peer, slave, previous)
    expect_empty_scan(peer, previous)


def exchange_discovery(peer, slave, previous):
    replies = {}
    injected = False
    for _ in range(512):
        frame = receive_frame(peer)
        if frame == previous:
            continue
        previous = frame
        request = Datagram.parse(frame)
        reply = slave.exchange(request)
        key = (request.index, request.command, len(request.data))
        if not injected and key in replies:
            earlier_register, earlier_reply = replies[key]
            if earlier_register != request.register:
                # Reuse a genuine earlier reply with the same index, command and length.
                send_frame(peer, earlier_reply)
                injected = True
                print(f"SOEM fixture replayed register 0x{earlier_register:04x} during "
                      f"0x{request.register:04x} read/write at reused index {request.index}.", flush=True)
        replies[key] = (request.register, reply)
        send_frame(peer, reply)
        if slave.preop_observed:
            if not injected:
                raise RuntimeError("Discovery never reused an index for a different register.")
            return previous
    raise RuntimeError("The discovery guest never read back PRE-OP.")


def exchange_pdo(peer, slave, previous):
    # SAFE-OP priming, then OP success, reply loss, low WKC, recovery and index wrap.
    commands = (0x00, 0x12, 0x27, 0x36, 0x48, *range(0x80, 0x80 + 24))
    cycle = 0
    dropped = None
    for _ in range(512):
        frame = receive_frame(peer)
        if frame == previous:
            continue
        previous = frame
        request = Datagram.parse(frame)
        if request.command != LRW:
            send_frame(peer, slave.exchange(request))
            continue
        data = slave.process_data(request)
        if data[0] != commands[cycle]:
            raise RuntimeError(f"PDO cycle {cycle} expected output 0x{commands[cycle]:02x}, got 0x{data[0]:02x}.")
        if cycle == 2:
            dropped = request.reply(data, 3)
        elif cycle == 3:
            send_frame(peer, request.reply(bytes((data[0], 0xe1)), 2))
        else:
            if cycle == 4:
                send_frame(peer, dropped)  # Delayed LRW reply from the lost cycle.
                wrong_address = bytearray(request.reply(bytes((data[0], 0x7f)), 3))
                wrong_address[18] ^= 1  # Same index and format, different logical address.
                send_frame(peer, wrong_address)
            send_frame(peer, request.reply(data, 3))
        cycle += 1
        if cycle == len(commands):
            print(f"SOEM fixture verified {cycle} PDO outputs, withheld one reply, returned WKC 2, "
                  f"and injected late and wrong-address LRW replies.", flush=True)
            return previous
    raise RuntimeError(f"PDO exchange stopped after {cycle} cycles.")


def expect_empty_scan(peer, previous):
    expected = ((BWR, DLALIAS, b"\0"),
                (BWR, ALCTL, struct.pack("<H", ACK | INIT)),
                (BWR, ALCTL, struct.pack("<H", ACK | INIT)),
                (BRD, TYPE, b"\0\0"))
    for _ in range(128):
        frame = receive_frame(peer)
        if frame == previous:
            continue
        previous = frame
        request = Datagram.parse(frame)
        if request.position != 0 or (request.command, request.register, request.data) != expected[0]:
            raise RuntimeError(f"Unexpected no-slave scan datagram: {frame.hex()}.")
        expected = expected[1:]
        if not expected:
            return  # Leave this read and its retransmissions unanswered.
    raise RuntimeError("The no-slave scan never reached its discovery read.")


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
