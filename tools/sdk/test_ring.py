"""Verify C SDK frame ordering and restart behavior using Windows shared mappings."""
# SPDX-License-Identifier: MIT

import argparse
from contextlib import contextmanager
import ctypes
import mmap
from pathlib import Path
import socket
import struct
import subprocess
import sys
import tempfile
import time
import uuid


ROOT = Path(__file__).resolve().parents[2]
BUILD = ROOT / "build" / "sdk"
DLL = BUILD / "openrt64-sdk.dll"
CAPACITY = 8
COUNT = 10000
FRAME = struct.Struct("<4sBBHII")
CHANNEL_BYTES = 640
EXCHANGES = 256
OK, FULL, EMPTY, _, RESETTING, RECONNECT = range(6)


class ChannelClient(ctypes.Structure):
    _fields_ = [("epoch", ctypes.c_uint32), ("ready", ctypes.c_bool)]


def load_sdk():
    library = ctypes.CDLL(str(DLL))
    library.openrt64_ring_init.argtypes = [ctypes.c_void_p]
    library.openrt64_ring_init.restype = None
    for function in (library.openrt64_ring_push, library.openrt64_ring_pop):
        function.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        function.restype = ctypes.c_int
    library.openrt64_channel_init.argtypes = [ctypes.c_void_p]
    library.openrt64_channel_init.restype = None
    library.openrt64_channel_start_server.argtypes = [ctypes.c_void_p]
    library.openrt64_channel_start_server.restype = None
    library.openrt64_channel_connect.argtypes = [ctypes.c_void_p, ctypes.POINTER(ChannelClient)]
    for function in (library.openrt64_channel_send, library.openrt64_channel_receive):
        function.argtypes = [ctypes.c_void_p, ctypes.POINTER(ChannelClient), ctypes.c_void_p]
    library.openrt64_channel_poll.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32),
    ]
    library.openrt64_channel_check_reply_space.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    library.openrt64_channel_reply.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p]
    return library


def payload(index):
    return FRAME.pack(b"OR64", 1, 2, 0, index, index ^ 0x88776655)


def retry(function, *arguments, busy_codes, deadline):
    while True:
        result = function(*arguments)
        if result == OK:
            return
        if result not in busy_codes or time.monotonic() > deadline:
            raise RuntimeError(f"{function.__name__} failed with result {result}.")
        time.sleep(0.0001)


def consume(tag):
    library = load_sdk()
    with mmap.mmap(-1, 256, tagname=tag) as view:
        ring = ctypes.addressof(ctypes.c_char.from_buffer(view))
        out = ctypes.create_string_buffer(FRAME.size)
        deadline = time.monotonic() + 15
        for index in range(COUNT):
            retry(library.openrt64_ring_pop, ring, out, busy_codes=(EMPTY,), deadline=deadline)
            if out.raw != payload(index):
                raise RuntimeError(f"Value out of order or corrupted at message {index}.")


def channel_client(tag, port):
    library = load_sdk()
    client = ChannelClient()
    deadline = time.monotonic() + 15
    with mmap.mmap(-1, CHANNEL_BYTES, tagname=tag) as view:
        channel = ctypes.addressof(ctypes.c_char.from_buffer(view))
        if library.openrt64_channel_connect(channel, ctypes.byref(client)) != OK:
            raise RuntimeError("The Windows client could not start a new channel epoch.")

        if port == 0:
            # Leave one in-flight request and a full request queue for the restart.
            for index in range(CAPACITY + 2):
                retry(library.openrt64_channel_send, channel, ctypes.byref(client), payload(index),
                      busy_codes=(FULL, RESETTING), deadline=deadline)
            return

        out = ctypes.create_string_buffer(FRAME.size)
        if (library.openrt64_channel_send(channel, ctypes.byref(client), payload(1000)) != RESETTING
                or library.openrt64_channel_receive(channel, ctypes.byref(client), out) != RESETTING):
            raise RuntimeError("The replacement client could access the queues before acknowledgment.")
        with socket.create_connection(("127.0.0.1", port), timeout=5) as ready:
            ready.sendall(b"R")

        for index in range(1000, 1000 + EXCHANGES):
            retry(library.openrt64_channel_send, channel, ctypes.byref(client), payload(index),
                  busy_codes=(FULL, RESETTING), deadline=deadline)
            retry(library.openrt64_channel_receive, channel, ctypes.byref(client), out,
                  busy_codes=(EMPTY,), deadline=deadline)
            if out.raw != payload(index):
                raise RuntimeError(f"Stale or corrupted channel reply for message {index}.")


@contextmanager
def run_channel_client(tag, port):
    with subprocess.Popen([sys.executable, __file__, "--channel", tag, str(port)]) as process:
        try:
            yield
            if process.wait(timeout=15) != 0:
                raise RuntimeError("The Windows channel client failed.")
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()


def verify_channel(library):
    tag = f"Local\\OpenRT64-channel-{uuid.uuid4()}"
    out = ctypes.create_string_buffer(FRAME.size)
    epoch = ctypes.c_uint32()
    with mmap.mmap(-1, CHANNEL_BYTES, tagname=tag) as view:
        channel = ctypes.addressof(ctypes.c_char.from_buffer(view))
        library.openrt64_channel_init(channel)
        with run_channel_client(tag, 0):
            deadline = time.monotonic() + 15
            retry(library.openrt64_channel_poll, channel, out, ctypes.byref(epoch),
                  busy_codes=(EMPTY, RESETTING), deadline=deadline)
            if epoch.value != 1 or out.raw != payload(0):
                raise RuntimeError("The original client's first request was corrupted.")
            if library.openrt64_channel_reply(channel, epoch.value, out) != OK:
                raise RuntimeError("The original client's reply could not be queued.")
            retry(library.openrt64_channel_poll, channel, out, ctypes.byref(epoch),
                  busy_codes=(EMPTY,), deadline=deadline)
            if epoch.value != 1 or out.raw != payload(1):
                raise RuntimeError("The original client's in-flight request was corrupted.")
            previous_epoch, previous_reply = epoch.value, out.raw

        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            listener.settimeout(15)
            with run_channel_client(tag, listener.getsockname()[1]):
                ready, _ = listener.accept()
                with ready:
                    ready.settimeout(5)
                    if ready.recv(1) != b"R":
                        raise RuntimeError("The replacement did not request a new epoch.")
                for _ in range(CAPACITY + 1):  # One discard per poll, then acknowledgment.
                    if library.openrt64_channel_poll(channel, out, ctypes.byref(epoch)) != RESETTING:
                        raise RuntimeError("The server dispatched a request queued before restart.")
                if library.openrt64_channel_reply(channel, previous_epoch, previous_reply) != RESETTING:
                    raise RuntimeError("The server published an old in-flight reply after reset.")

                deadline = time.monotonic() + 15
                for index in range(1000, 1000 + EXCHANGES):
                    retry(library.openrt64_channel_poll, channel, out, ctypes.byref(epoch),
                          busy_codes=(EMPTY,), deadline=deadline)
                    if epoch.value != 2 or out.raw != payload(index):
                        raise RuntimeError(f"Stale or corrupted channel request for message {index}.")
                    if library.openrt64_channel_reply(channel, epoch.value, out) != OK:
                        raise RuntimeError(f"Could not reply to channel request {index}.")

    print(f"Windows channel restart PASS, {CAPACITY} stale requests, one queued reply and one "
          f"in-flight reply discarded, {EXCHANGES} ordered new exchanges.", flush=True)


def verify_server_restart(library):
    client = ChannelClient()
    out = ctypes.create_string_buffer(FRAME.size)
    epoch = ctypes.c_uint32()
    connect = library.openrt64_channel_connect
    start = library.openrt64_channel_start_server
    send = library.openrt64_channel_send
    receive = library.openrt64_channel_receive
    poll = library.openrt64_channel_poll
    reply = library.openrt64_channel_reply
    with mmap.mmap(-1, CHANNEL_BYTES) as view:
        channel = ctypes.addressof(ctypes.c_char.from_buffer(view))
        library.openrt64_channel_init(channel)
        if connect(channel, ctypes.byref(client)) != OK:
            raise RuntimeError("Could not connect before the first server start.")
        start(channel)
        if (poll(channel, out, ctypes.byref(epoch)) != RESETTING
                or send(channel, ctypes.byref(client), payload(0)) != OK
                or poll(channel, out, ctypes.byref(epoch)) != OK
                or epoch.value != 1 or reply(channel, epoch.value, out) != OK):
            raise RuntimeError("The first server did not acknowledge a waiting client.")
        for index in range(CAPACITY):
            if send(channel, ctypes.byref(client), payload(index + 1)) != OK:
                raise RuntimeError("Could not fill the request ring before restart.")

        start(channel)
        start(channel)  # A second restart before reconnect must preserve the fence.
        if (poll(channel, out, ctypes.byref(epoch)) != RESETTING
                or send(channel, ctypes.byref(client), payload(100)) != RECONNECT
                or receive(channel, ctypes.byref(client), out) != RECONNECT
                or reply(channel, 1, payload(0)) != RESETTING):
            raise RuntimeError("The pre-restart session retained access after server startup.")
        if connect(channel, ctypes.byref(client)) != OK or client.epoch != 2:
            raise RuntimeError("Could not request a new session after restart.")
        start(channel)  # An unacknowledged new epoch can survive another startup.
        for _ in range(CAPACITY):
            if (poll(channel, out, ctypes.byref(epoch)) != RESETTING
                    or send(channel, ctypes.byref(client), payload(100)) != RESETTING):
                raise RuntimeError("The server acknowledged before draining the old requests.")
        if (poll(channel, out, ctypes.byref(epoch)) != RESETTING
                or receive(channel, ctypes.byref(client), out) != EMPTY
                or send(channel, ctypes.byref(client), payload(100)) != OK
                or poll(channel, out, ctypes.byref(epoch)) != OK
                or epoch.value != 2 or out.raw != payload(100)):
            raise RuntimeError("The new epoch did not reconnect cleanly after repeated restarts.")
    print("Windows channel server restart PASS, old queues fenced and waiting epoch recovered.", flush=True)


@contextmanager
def run_ivshmem_peer(peer, backing, mode, marker, *arguments, exit_code=0):
    log = backing.parent / f"{mode}.log"
    with log.open("w") as output, subprocess.Popen(
            [peer, backing, mode, *arguments], stdout=output, stderr=subprocess.STDOUT) as process:
        try:
            yield log
            result = process.wait(timeout=15)
            text = log.read_text(encoding="ascii")
            if result != exit_code or marker not in text:
                raise RuntimeError(f"Windows IVSHMEM {mode} failed.\n{text}")
            print(text, end="", flush=True)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()


def verify_ivshmem_peer(library, sdk):
    tools = Path(__file__).resolve().parent
    peer = BUILD / "ivshmem-peer.exe"
    subprocess.run(["gcc.exe", "-std=c17", "-O2", "-Wall", "-Wextra", "-Werror", "-municode",
                    "-I", sdk / "include", tools / "ivshmem_peer.c", tools / "ivshmem_windows.c",
                    sdk / "src" / "wire.c", sdk / "src" / "ring.c", sdk / "src" / "channel.c",
                    sdk / "src" / "command.c",
                    "-lcfgmgr32", "-o", peer], check=True)

    with tempfile.TemporaryDirectory(dir=BUILD) as scratch:
        # Use a Unicode path to exercise the Windows entry point and file APIs.
        backing = Path(scratch) / "partagé.bin"
        backing.write_bytes(bytes(CHANNEL_BYTES - 1))
        denied = subprocess.run([peer, backing, "init"], capture_output=True, text=True, timeout=10)
        if denied.returncode != 1 or "backing file too small" not in denied.stderr:
            raise RuntimeError("The Windows peer did not reject an undersized backing file.")
        backing.write_bytes(bytes(4096))
        subprocess.run([peer, backing, "init"], check=True, timeout=10)
        with backing.open("r+b") as file, mmap.mmap(file.fileno(), 0) as view:
            channel = ctypes.addressof(ctypes.c_char.from_buffer(view))
            exchange_ivshmem_peer(library, peer, backing, channel)
            verify_telemetry_commands(library, peer, backing, channel)

    print("Windows IVSHMEM peer file-mapping tests PASS.", flush=True)


def fill_ivshmem_queues(library, channel, expected_epoch, deadline):
    epoch = ctypes.c_uint32()
    frame = ctypes.create_string_buffer(FRAME.size)
    poll = library.openrt64_channel_poll
    reply = library.openrt64_channel_reply
    for sequence in range(CAPACITY + 1):
        retry(poll, channel, frame, ctypes.byref(epoch), busy_codes=(EMPTY, RESETTING),
              deadline=deadline)
        if epoch.value != expected_epoch or FRAME.unpack(frame.raw) != (b"OR64", 1, 1, 0, sequence, 0):
            raise RuntimeError("The native peer submitted an unexpected request while filling the queues.")
        response = FRAME.pack(b"OR64", 1, 0x81, 0, sequence, 10000)
        expected = FULL if sequence == CAPACITY else OK
        if (library.openrt64_channel_check_reply_space(channel, epoch.value) != expected
                or reply(channel, epoch.value, response) != expected):
            raise RuntimeError("The native peer's reply queue did not produce the expected backpressure.")
    return response


def answer_ivshmem_queries(library, channel, expected_epoch, deadline):
    epoch = ctypes.c_uint32()
    frame = ctypes.create_string_buffer(FRAME.size)
    queries = [(1, sequence) for sequence in range(1000, 1000 + EXCHANGES)]
    queries.extend([(2, 2000), (2, 2001)])
    for opcode, sequence in queries:
        retry(library.openrt64_channel_poll, channel, frame, ctypes.byref(epoch), busy_codes=(EMPTY, RESETTING),
              deadline=deadline)
        if epoch.value != expected_epoch or FRAME.unpack(frame.raw) != (b"OR64", 1, opcode, 0, sequence, 0):
            raise RuntimeError("The native peer submitted a stale or unexpected request.")
        cycles = (time.monotonic_ns() // 1_000_000) & 0xffffffff
        response = FRAME.pack(b"OR64", 1, opcode | 0x80, 0, sequence, 10000 if opcode == 1 else cycles)
        if library.openrt64_channel_reply(channel, epoch.value, response) != OK:
            raise RuntimeError("Could not reply to the native Windows peer.")


def exchange_ivshmem_peer(library, peer, backing, channel):
    epoch = ctypes.c_uint32()
    frame = ctypes.create_string_buffer(FRAME.size)
    poll = library.openrt64_channel_poll
    reply = library.openrt64_channel_reply
    full = "OPENRT64 IVSHMEM BACKPRESSURE PASS requests=8 replies=8 pending=1"
    with run_ivshmem_peer(peer, backing, "original", full):
        pending = fill_ivshmem_queues(library, channel, 1, time.monotonic() + 15)

    with run_ivshmem_peer(peer, backing, "replacement",
                          f"OPENRT64 IVSHMEM RESTART PASS epoch=2 ordered={EXCHANGES}"):
        deadline = time.monotonic() + 15
        while (result := reply(channel, 1, pending)) != RESETTING:
            if result != FULL or time.monotonic() > deadline:
                raise RuntimeError("The native replacement did not invalidate the pending reply.")
            time.sleep(0.001)
        if library.openrt64_channel_check_reply_space(channel, 1) != RESETTING:
            raise RuntimeError("The reply-space check accepted the previous epoch.")

        for _ in range(CAPACITY + 1):
            if poll(channel, frame, ctypes.byref(epoch)) != RESETTING:
                raise RuntimeError("The native replacement published before the queue reset.")

        answer_ivshmem_queries(library, channel, 2, deadline)

    with run_ivshmem_peer(peer, backing, "server-restart",
                          f"OPENRT64 IVSHMEM SERVER RESTART PASS epoch=4 ordered={EXCHANGES}") as log:
        deadline = time.monotonic() + 15
        fill_ivshmem_queues(library, channel, 3, deadline)
        while full not in log.read_text(encoding="ascii"):
            if time.monotonic() > deadline:
                raise RuntimeError("The peer did not fill both queues before server startup.")
            time.sleep(0.001)
        library.openrt64_channel_start_server(channel)
        answer_ivshmem_queries(library, channel, 4, deadline)


def verify_telemetry_commands(library, peer, backing, channel):
    epoch = ctypes.c_uint32()
    frame = ctypes.create_string_buffer(FRAME.size)
    poll = library.openrt64_channel_poll
    reply = library.openrt64_channel_reply

    def expect_request(opcode, value):
        retry(poll, channel, frame, ctypes.byref(epoch), busy_codes=(EMPTY, RESETTING),
              deadline=time.monotonic() + 5)
        if FRAME.unpack(frame.raw) != (b"OR64", 1, opcode, 0, 1, value):
            raise RuntimeError("The Windows telemetry command submitted the wrong request.")

    for arguments in ((), ("",), ("9",), ("1001",), ("-20",), ("10x",), ("999999999999999999999",)):
        invalid = subprocess.run([peer, backing, "set-period", *arguments], capture_output=True,
                                 text=True, timeout=5)
        if invalid.returncode != 1 or "set-period expects" not in invalid.stderr:
            raise RuntimeError(f"The Windows peer accepted invalid period arguments {arguments!r}.")
    if poll(channel, frame, ctypes.byref(epoch)) != EMPTY:
        raise RuntimeError("Period argument validation touched the channel.")

    cases = (
        ("set-period", ("10",), 0x04, 10, 10, "telemetry_period_ms=10\n"),
        ("set-period", ("1000",), 0x04, 1000, 1000, "telemetry_period_ms=1000\n"),
        ("get-period", (), 0x03, 0, 1000, "telemetry_period_ms=1000\n"),
        ("get-count", (), 0x05, 0, 0xffffffff, "telemetry_count=4294967295\n"),
    )
    for mode, arguments, opcode, request_value, reply_value, output in cases:
        with run_ivshmem_peer(peer, backing, mode, output, *arguments):
            expect_request(opcode, request_value)
            response = FRAME.pack(b"OR64", 1, opcode | 0x80, 0, 1, reply_value)
            if reply(channel, epoch.value, response) != OK:
                raise RuntimeError("Could not publish a Windows telemetry reply.")

    with run_ivshmem_peer(peer, backing, "set-period", "guest rejected the telemetry command", "400", exit_code=1):
        expect_request(0x04, 400)
        if reply(channel, epoch.value, FRAME.pack(b"OR64", 1, 0xff, 0, 1, 1)) != OK:
            raise RuntimeError("Could not publish a telemetry rejection.")

    unknown = "IVSHMEM UNKNOWN: period write was submitted without a confirmed reply"
    with run_ivshmem_peer(peer, backing, "set-period", unknown, "450", exit_code=2):
        expect_request(0x04, 450)
        if reply(channel, epoch.value, FRAME.pack(b"OR64", 1, 0x84, 0, 2, 450)) != OK:
            raise RuntimeError("Could not publish a miscorrelated telemetry reply.")

    with run_ivshmem_peer(peer, backing, "set-period", unknown, "500", exit_code=2):
        expect_request(0x04, 500)
        library.openrt64_channel_start_server(channel)
    with run_ivshmem_peer(peer, backing, "get-period", "telemetry_period_ms=100\n"):
        expect_request(0x03, 0)
        if reply(channel, epoch.value, FRAME.pack(b"OR64", 1, 0x83, 0, 1, 100)) != OK:
            raise RuntimeError("Could not publish the telemetry read after server startup.")

    with run_ivshmem_peer(peer, backing, "set-period", unknown, "550", exit_code=2):
        expect_request(0x04, 550)  # Model a write applied by the server with a lost acknowledgment.
    if poll(channel, frame, ctypes.byref(epoch)) != EMPTY:
        raise RuntimeError("The native peer retried a submitted period write.")
    with run_ivshmem_peer(peer, backing, "get-period", "telemetry_period_ms=550\n"):
        expect_request(0x03, 0)
        if reply(channel, epoch.value, FRAME.pack(b"OR64", 1, 0x83, 0, 1, 550)) != OK:
            raise RuntimeError("Could not publish the telemetry read after a lost acknowledgment.")

    with run_ivshmem_peer(peer, backing, "set-period", "could not be submitted", "600", exit_code=1):
        pass  # Leave the new session unacknowledged through the command deadline.
    if poll(channel, frame, ctypes.byref(epoch)) != RESETTING or poll(channel, frame, ctypes.byref(epoch)) != EMPTY:
        raise RuntimeError("A telemetry write was queued before its session was acknowledged.")

    print("Windows IVSHMEM telemetry commands PASS, including rejection, restart and timeout.", flush=True)


def build_sdk():
    BUILD.mkdir(exist_ok=True, parents=True)
    sdk = ROOT / "sdk"
    import_lib = BUILD / "libopenrt64-sdk.dll.a"
    subprocess.run(["gcc.exe", "-std=c17", "-O2", "-Wall", "-Wextra", "-Werror", "-shared",
                    "-I", sdk / "include", sdk / "src" / "wire.c", sdk / "src" / "ring.c",
                    sdk / "src" / "channel.c", sdk / "src" / "command.c",
                    f"-Wl,--out-implib,{import_lib}", "-o", DLL], check=True)
    return sdk, import_lib


def verify():
    sdk, import_lib = build_sdk()
    cpp_test = BUILD / "cpp-smoke.exe"
    subprocess.run(["g++.exe", "-std=c++17", "-Wall", "-Wextra", "-Werror", "-I", sdk / "include",
                    Path(__file__).with_name("smoke.cpp"), import_lib, "-o", cpp_test], check=True)
    subprocess.run([cpp_test], check=True)
    print("Windows C++17 SDK ring and nonblocking command round trips PASS.", flush=True)
    library = load_sdk()
    tag = f"Local\\OpenRT64-{uuid.uuid4()}"
    with mmap.mmap(-1, 256, tagname=tag) as view:
        ring = ctypes.addressof(ctypes.c_char.from_buffer(view))
        library.openrt64_ring_init(ring)
        for index in range(CAPACITY):
            if library.openrt64_ring_push(ring, payload(index)) != 0:
                raise RuntimeError("The ring filled before reaching capacity.")
        if library.openrt64_ring_push(ring, payload(CAPACITY)) != 1:
            raise RuntimeError("The full ring accepted a frame before the child started.")
        with subprocess.Popen([sys.executable, __file__, "--child", tag]) as process:
            try:
                deadline = time.monotonic() + 15
                for index in range(CAPACITY, COUNT):
                    retry(library.openrt64_ring_push, ring, payload(index),
                          busy_codes=(FULL,), deadline=deadline)
                if process.wait(timeout=15) != 0:
                    raise RuntimeError("The Windows consumer failed.")
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()
        out = ctypes.create_string_buffer(FRAME.size)
        if library.openrt64_ring_pop(ring, out) != 2:
            raise RuntimeError("The Windows consumer left frames unread.")

    print(f"Windows shared ring PASS, {COUNT} ordered frames and full/empty handling.", flush=True)
    verify_channel(library)
    verify_server_restart(library)
    verify_ivshmem_peer(library, sdk)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    peer = parser.add_mutually_exclusive_group()
    peer.add_argument("--child", help=argparse.SUPPRESS)
    peer.add_argument("--channel", nargs=2, help=argparse.SUPPRESS)
    args = parser.parse_args()
    try:
        if args.channel:
            channel_client(args.channel[0], int(args.channel[1]))
        elif args.child:
            consume(args.child)
        else:
            verify()
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        sys.exit(str(error))
