"""Exercise the nonblocking SDK between Windows processes, optionally under CPU load."""
# SPDX-License-Identifier: MIT

import argparse
from contextlib import ExitStack
import ctypes
from hashlib import pbkdf2_hmac
from math import ceil
import mmap
import multiprocessing
import os
import statistics
import subprocess
import sys
import time
import uuid

from test_ring import CAPACITY, CHANNEL_BYTES, EMPTY, FRAME, OK, RESETTING, ChannelClient, build_sdk, load_sdk


WAITING_SEND, WAITING_REPLY, CONFIRMED = 1, 2, 3
NOT_SENT, UNCONFIRMED = 5, 6
GET_PERIOD, SET_PERIOD = 3, 4
POLL_SECONDS = 0.0002
BATCH = 256
FILLER, DROP_REPLY, FORBIDDEN = 1 << 29, 1 << 30, 1 << 31
SEQUENCE_MASK = FILLER - 1


class Message(ctypes.Structure):
    _fields_ = [("opcode", ctypes.c_uint8), ("sequence", ctypes.c_uint32), ("value", ctypes.c_uint32)]


class Command(ctypes.Structure):
    _fields_ = [("request", Message), ("epoch", ctypes.c_uint32),
                ("reply_value", ctypes.c_uint32), ("result", ctypes.c_int)]


def command_sdk():
    sdk = load_sdk()
    sdk.openrt64_command_init.argtypes = [ctypes.POINTER(Command), ctypes.POINTER(Message)]
    sdk.openrt64_command_poll.argtypes = [
        ctypes.POINTER(Command), ctypes.c_void_p, ctypes.POINTER(ChannelClient),
    ]
    sdk.openrt64_command_stop.argtypes = [ctypes.POINTER(Command)]
    return sdk


def serve(tag, stopping, pause, parked, output):
    sdk = load_sdk()
    frame = ctypes.create_string_buffer(FRAME.size)
    epoch = ctypes.c_uint32()
    last_sequence = 0
    period = 100
    requests = dropped = fillers = 0
    try:
        with mmap.mmap(-1, CHANNEL_BYTES, tagname=tag) as mapping:
            channel = ctypes.addressof(ctypes.c_char.from_buffer(mapping))
            while not stopping.is_set():
                if pause.is_set():
                    parked.set()
                    while pause.is_set() and not stopping.is_set():
                        time.sleep(POLL_SECONDS)
                    parked.clear()
                    continue

                result = sdk.openrt64_channel_poll(channel, frame, ctypes.byref(epoch))
                if result in (EMPTY, RESETTING):
                    time.sleep(POLL_SECONDS)
                    continue
                if result != OK:
                    raise RuntimeError(f"Server poll failed with status {result}.")

                magic, version, opcode, reserved, sequence, value = FRAME.unpack(frame.raw)
                ordinal = sequence & SEQUENCE_MASK
                if (magic, version, reserved) != (b"OR64", 1, 0) or ordinal <= last_sequence or sequence & FORBIDDEN:
                    raise RuntimeError(f"Corrupted, duplicate, out-of-order or cancelled request {sequence:#x}.")
                last_sequence = ordinal
                requests += 1
                if opcode == SET_PERIOD and 10 <= value <= 1000 and not sequence & FILLER:
                    period = value
                elif opcode != GET_PERIOD or value != 0 or sequence & DROP_REPLY:
                    raise RuntimeError(f"Unexpected opcode or value for request {sequence:#x}.")
                if sequence & DROP_REPLY:
                    dropped += 1
                elif sequence & FILLER:
                    fillers += 1
                else:
                    response = FRAME.pack(b"OR64", 1, opcode | 0x80, 0, sequence, period)
                    if sdk.openrt64_channel_reply(channel, epoch.value, response) != OK:
                        raise RuntimeError(f"Server could not publish reply for request {sequence:#x}.")
        output.send((requests, dropped, fillers))
    finally:
        output.close()


def apply_load(stopping, ready, cpu_seconds, index, max_seconds):
    started = time.process_time()
    deadline = time.monotonic() + max_seconds
    ready.set()
    while not stopping.is_set() and time.monotonic() < deadline:
        pbkdf2_hmac("sha256", b"openrt64", b"lab workload", 50_000)
    cpu_seconds[index] = time.process_time() - started


def stop_process(process, stopping):
    stopping.set()
    process.join(5)
    if process.is_alive():
        process.terminate()
        process.join(5)
    process.close()


def summarize(values):
    ordered = sorted(values)
    p99 = ordered[ceil(len(ordered) * 0.99) - 1]
    return f"min_ms={ordered[0]:.3f} median_ms={statistics.median(ordered):.3f} p99_ms={p99:.3f} max_ms={ordered[-1]:.3f}"


def exercise(channel, pause, parked, seconds):
    sdk = command_sdk()
    client = ChannelClient()
    client_pointer = ctypes.byref(client)
    command = Command()
    command_pointer = ctypes.byref(command)
    normal = []
    full = []
    recovery = []
    sequence = 0
    period = 100

    def connect():
        if sdk.openrt64_channel_connect(channel, client_pointer) != OK:
            raise RuntimeError("Could not connect a fresh SDK command session.")

    def begin(opcode, value, flags=0):
        nonlocal sequence
        sequence += 1
        request = Message(opcode, sequence | flags, value)
        if sdk.openrt64_command_init(command_pointer, ctypes.byref(request)) != WAITING_SEND:
            raise RuntimeError(f"Could not initialize command {sequence}.")

    def poll():
        return sdk.openrt64_command_poll(command_pointer, channel, client_pointer)

    def finish(timeout_seconds, expected):
        started = time.perf_counter_ns()
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            previous = command.result
            result = poll()
            if result not in (WAITING_SEND, WAITING_REPLY):
                break
            if result == previous:
                time.sleep(POLL_SECONDS)
        result = sdk.openrt64_command_stop(command_pointer)
        if result != expected:
            raise RuntimeError(f"Command {sequence} ended with status {result}, expected {expected}.")
        return (time.perf_counter_ns() - started) / 1_000_000

    def check_value():
        if command.reply_value != period:
            raise RuntimeError(f"Command {sequence} returned {command.reply_value}, expected {period}.")

    connect()
    started = time.monotonic()
    while time.monotonic() < started + seconds or not full:
        for index in range(BATCH):
            if index % 8 == 0:
                period = 10 if period != 10 else 1000
                begin(SET_PERIOD, period)
            else:
                begin(GET_PERIOD, 0)
            normal.append(finish(2, CONFIRMED))
            check_value()

        pause.set()
        try:
            if not parked.wait(3):
                raise RuntimeError("Server did not acknowledge the pause.")
            for _ in range(CAPACITY):
                sequence += 1
                frame = FRAME.pack(b"OR64", 1, GET_PERIOD, 0, sequence | FILLER, 0)
                if sdk.openrt64_channel_send(channel, client_pointer, frame) != OK:
                    raise RuntimeError("Could not fill the request queue.")
            begin(SET_PERIOD, 30, FORBIDDEN)
            finish(0.01, NOT_SENT)
            begin(GET_PERIOD, 0)
            if poll() != WAITING_SEND:
                raise RuntimeError("The saturated request queue accepted a command.")
        finally:
            pause.clear()
        full.append(finish(2, CONFIRMED))
        check_value()

        period = 250 if period != 250 else 500
        begin(SET_PERIOD, period, DROP_REPLY)
        if poll() != WAITING_REPLY:
            raise RuntimeError("The write with a withheld reply was not submitted.")
        finish(0.05, UNCONFIRMED)
        connect()
        begin(GET_PERIOD, 0)
        recovery.append(finish(2, CONFIRMED))
        check_value()

    return time.monotonic() - started, normal, full, recovery


def run(seconds, workers):
    context = multiprocessing.get_context("spawn")
    stopping, pause, parked = (context.Event() for _ in range(3))
    tag = f"Local\\OpenRT64-command-soak-{uuid.uuid4()}"
    cpu_seconds = context.Array("d", workers)
    load = []

    with mmap.mmap(-1, CHANNEL_BYTES, tagname=tag) as mapping, ExitStack() as cleanup:
        channel = ctypes.addressof(ctypes.c_char.from_buffer(mapping))
        load_sdk().openrt64_channel_init(channel)
        reader, writer = context.Pipe(duplex=False)
        cleanup.callback(reader.close)
        cleanup.callback(writer.close)
        server = context.Process(target=serve, args=(tag, stopping, pause, parked, writer), daemon=True)
        server.start()
        cleanup.callback(stop_process, server, stopping)
        writer.close()

        for index in range(workers):
            ready = context.Event()
            worker = context.Process(target=apply_load, args=(stopping, ready, cpu_seconds, index, seconds + 30),
                                     daemon=True)
            worker.start()
            cleanup.callback(stop_process, worker, stopping)
            load.append(worker)
            if not ready.wait(5):
                raise RuntimeError("A CPU load worker did not start.")

        elapsed, normal, full, recovery = exercise(channel, pause, parked, seconds)
        if any(not worker.is_alive() for worker in load):
            raise RuntimeError("A CPU load worker stopped before the exercise completed.")
        stopping.set()
        server.join(5)
        if server.exitcode != 0 or not reader.poll():
            raise RuntimeError(f"The server did not report a clean result (exit {server.exitcode}).")
        requests, dropped, fillers = reader.recv()
        for worker in load:
            worker.join(5)
            if worker.exitcode != 0:
                raise RuntimeError(f"A CPU load worker did not stop cleanly (exit {worker.exitcode}).")

    faults = len(full)
    expected_requests = len(normal) + faults * (CAPACITY + 3)
    if (requests, dropped, fillers) != (expected_requests, faults, faults * CAPACITY):
        raise RuntimeError(f"Server counts disagree with the client (requests={requests}, dropped={dropped}, "
                           f"fillers={fillers}, expected_requests={expected_requests}).")

    print(f"SDK soak PASS elapsed_s={elapsed:.2f} workers={workers} worker_cpu_s={sum(cpu_seconds):.2f} "
          f"server_requests={requests} duplicates=0", flush=True)
    print(f"Ordinary commands count={len(normal)} {summarize(normal)}")
    print(f"Full queue episodes={faults} filler_requests={fillers} cancelled_before_send={faults} {summarize(full)}")
    print(f"Lost write acknowledgments={dropped} readbacks_after_reconnect={len(recovery)} {summarize(recovery)}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=int, default=30, help="minimum native traffic duration (default: 30)")
    parser.add_argument("--workers", type=int, default=0, help="number of competing native CPU workers (default: 0)")
    args = parser.parse_args()
    if sys.platform != "win32":
        parser.error("This test needs Windows named mappings.")
    if not 1 <= args.seconds <= 300 or not 0 <= args.workers <= (os.cpu_count() or 1):
        parser.error("Use 1 to 300 seconds and at most one load worker per logical processor.")
    try:
        build_sdk()
        run(args.seconds, args.workers)
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        sys.exit(str(error))
