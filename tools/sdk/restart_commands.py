"""Verify SDK command recovery after abrupt Windows client and server exits."""
# SPDX-License-Identifier: MIT

import argparse
from contextlib import contextmanager
import ctypes
import mmap
import multiprocessing
import subprocess
import sys
import time
import uuid

from soak_commands import (
    CONFIRMED, GET_PERIOD, POLL_SECONDS, SET_PERIOD, UNCONFIRMED, WAITING_REPLY,
    WAITING_SEND, Command, Message, command_sdk,
)
from test_ring import (
    CAPACITY, CHANNEL_BYTES, EMPTY, FRAME, FULL, OK, RESETTING, ChannelClient,
    build_sdk, load_sdk, retry,
)


TIMEOUT = 10
DEFAULT_PERIOD = 100
CHANGED_PERIOD = 250
FAULT_SEQUENCE = 65
LAST_RECOVERY_SEQUENCE = 128
STALE_SEQUENCE = 1000
SERVER_CUTS = ("before-apply", "after-apply", "after-reply")


def expect(actual, expected, action):
    if actual != expected:
        raise RuntimeError(f"{action}: got {actual!r}, expected {expected!r}.")


@contextmanager
def mapped_channel(tag):
    with mmap.mmap(-1, CHANNEL_BYTES, tagname=tag) as mapping:
        yield ctypes.addressof(ctypes.c_char.from_buffer(mapping))


@contextmanager
def endpoint(context, target, *arguments):
    stopping = context.Event()
    reader, writer = context.Pipe(duplex=False)
    process = context.Process(target=target, args=(*arguments, stopping, writer), daemon=True)
    try:
        process.start()
        writer.close()
        yield process, reader, stopping
    finally:
        if process.pid is not None and process.is_alive():
            stopping.set()
            process.join(TIMEOUT)
            if process.is_alive():
                process.kill()
                process.join()
        process.close()
        reader.close()
        writer.close()


def stopped_at(process, reader, checkpoint):
    if not reader.poll(TIMEOUT):
        raise RuntimeError(f"Process {process.pid} did not reach {checkpoint}.")
    try:
        return reader.recv()
    except EOFError:
        raise RuntimeError(f"Process {process.pid} exited before {checkpoint}.") from None


def kill(process):
    if not process.is_alive():
        raise RuntimeError(f"Process {process.pid} exited before fault injection.")
    process.kill()
    process.join(TIMEOUT)
    if process.exitcode in (None, 0):
        raise RuntimeError(f"Process {process.pid} did not terminate abruptly.")


class Session:
    def __init__(self, channel):
        self.channel = channel
        self.sdk = command_sdk()
        self.client = ChannelClient()
        self.client_pointer = ctypes.byref(self.client)
        expect(self.sdk.openrt64_channel_connect(channel, self.client_pointer), OK, "Connect")

    def begin(self, opcode, sequence, value=0):
        command = Command()
        request = Message(opcode, sequence, value)
        expect(self.sdk.openrt64_command_init(ctypes.byref(command), ctypes.byref(request)),
               WAITING_SEND, f"Initialize command {sequence}")
        return command

    def poll(self, command):
        return self.sdk.openrt64_command_poll(ctypes.byref(command), self.channel, self.client_pointer)

    def await_result(self, command, expected, *, waiting):
        deadline = time.monotonic() + TIMEOUT
        result = self.poll(command)
        while result in waiting and time.monotonic() < deadline:
            time.sleep(POLL_SECONDS)
            result = self.poll(command)
        expect(result, expected, f"Complete command {command.request.sequence}")

    def check(self, opcode, sequence, expected, value=0):
        command = self.begin(opcode, sequence, value)
        self.await_result(command, CONFIRMED, waiting=(WAITING_SEND, WAITING_REPLY))
        expect(command.reply_value, expected, f"Read reply for command {sequence}")

    def submit_fault(self, opcode, value=0):
        command = self.begin(opcode, FAULT_SEQUENCE, value)
        self.await_result(command, WAITING_REPLY, waiting=(WAITING_SEND,))
        deadline = time.monotonic() + TIMEOUT
        for sequence in range(STALE_SEQUENCE, STALE_SEQUENCE + CAPACITY):
            stale = FRAME.pack(b"OR64", 1, SET_PERIOD, 0, sequence, 999)
            retry(self.sdk.openrt64_channel_send, self.channel, self.client_pointer, stale,
                  busy_codes=(FULL,), deadline=deadline)
        return command


def serve(tag, cut, resume, stopping, report):
    sdk = load_sdk()
    frame = ctypes.create_string_buffer(FRAME.size)
    epoch = ctypes.c_uint32()
    last_epoch = last_sequence = requests = 0
    period = DEFAULT_PERIOD
    with mapped_channel(tag) as channel:
        sdk.openrt64_channel_start_server(channel)
        report.send("started")
        while not stopping.is_set():
            result = sdk.openrt64_channel_poll(channel, frame, ctypes.byref(epoch))
            if result in (EMPTY, RESETTING):
                time.sleep(POLL_SECONDS)
                continue
            expect(result, OK, "Poll server request")
            magic, version, opcode, reserved, sequence, value = FRAME.unpack(frame.raw)
            expect((magic, version, reserved), (b"OR64", 1, 0), "Request framing")
            if epoch.value != last_epoch:
                last_epoch, last_sequence = epoch.value, 0
            if not last_sequence < sequence <= LAST_RECOVERY_SEQUENCE:
                raise RuntimeError(f"Duplicate, out-of-order or stale request {sequence} in epoch {epoch.value}.")
            last_sequence = sequence
            requests += 1
            at_cut = cut if epoch.value == 1 and sequence == FAULT_SEQUENCE else None
            if at_cut != "before-apply":
                if opcode == SET_PERIOD and 10 <= value <= 1000:
                    period = value
                else:
                    expect((opcode, value), (GET_PERIOD, 0), "Read request")
                if at_cut != "after-apply":
                    reply = FRAME.pack(b"OR64", 1, opcode | 0x80, 0, sequence, period)
                    expect(sdk.openrt64_channel_reply(channel, epoch.value, reply), OK, "Publish reply")
            if at_cut:
                report.send((at_cut, epoch.value, period, requests))
                while not resume.wait(0.1):
                    if stopping.is_set():
                        return
        report.send(requests)


def originate(tag, stopping, report):
    with mapped_channel(tag) as channel:
        session = Session(channel)
        for sequence in range(1, FAULT_SEQUENCE):
            session.check(GET_PERIOD, sequence, DEFAULT_PERIOD)
        session.submit_fault(SET_PERIOD, CHANGED_PERIOD)
        report.send(session.client.epoch)
        while not stopping.is_set():
            time.sleep(0.05)


def verify_recovery(endpoint_state, session, first_sequence, period, previous_requests):
    server, report, stopping = endpoint_state
    for sequence in range(first_sequence, LAST_RECOVERY_SEQUENCE + 1):
        session.check(GET_PERIOD, sequence, period)
    stopping.set()
    total = previous_requests + LAST_RECOVERY_SEQUENCE - first_sequence + 1
    expect(stopped_at(server, report, "final request count"), total, "Count served requests")
    server.join(TIMEOUT)
    expect(server.exitcode, 0, "Stop server")


def verify_server_exit(context, tag, channel, cut):
    resume = context.Event()
    with endpoint(context, serve, tag, cut, resume) as (server, report, _):
        expect(stopped_at(server, report, "startup"), "started", "Start original server")
        session = Session(channel)
        expected = CHANGED_PERIOD if cut == "after-reply" else DEFAULT_PERIOD
        if cut == "after-reply":
            # A delayed read has the same opcode and sequence as the recovery read.
            session.check(SET_PERIOD, 1, CHANGED_PERIOD, CHANGED_PERIOD)
        else:
            session.check(GET_PERIOD, 1, DEFAULT_PERIOD)
        for sequence in range(2, FAULT_SEQUENCE):
            session.check(GET_PERIOD, sequence, expected)
        opcode, value = (GET_PERIOD, 0) if cut == "after-reply" else (SET_PERIOD, CHANGED_PERIOD)
        command = session.submit_fault(opcode, value)
        period = DEFAULT_PERIOD if cut == "before-apply" else CHANGED_PERIOD
        expect(stopped_at(server, report, "server fault checkpoint"),
               (cut, 1, period, FAULT_SEQUENCE), "Server cut")
        kill(server)

    with endpoint(context, serve, tag, None, resume) as replacement:
        server, report, _ = replacement
        expect(stopped_at(server, report, "startup"), "started", "Start replacement server")
        expect(session.poll(command), UNCONFIRMED, "Poll old in-flight command")
        fresh = Session(channel)
        expect(fresh.client.epoch, 2, "Recovery epoch")
        verify_recovery(replacement, fresh, FAULT_SEQUENCE, DEFAULT_PERIOD, 0)


def verify_client_exit(context, tag, channel):
    resume = context.Event()
    with endpoint(context, serve, tag, "after-reply", resume) as surviving:
        server, report, _ = surviving
        expect(stopped_at(server, report, "startup"), "started", "Start server")
        with endpoint(context, originate, tag) as (original, original_report, _):
            expect(stopped_at(original, original_report, "request submission"), 1, "Original epoch")
            expect(stopped_at(server, report, "server fault checkpoint"),
                   ("after-reply", 1, CHANGED_PERIOD, FAULT_SEQUENCE), "Server cut")
            kill(original)
        fresh = Session(channel)
        expect(fresh.client.epoch, 2, "Replacement epoch")
        resume.set()
        verify_recovery(surviving, fresh, 1, CHANGED_PERIOD, FAULT_SEQUENCE)


def run(repeat):
    context = multiprocessing.get_context("spawn")
    started = time.monotonic()
    for scenario in (*SERVER_CUTS, "client-exit"):
        for _ in range(repeat):
            tag = f"Local\\OpenRT64-command-restart-{uuid.uuid4()}"
            with mapped_channel(tag) as channel:
                load_sdk().openrt64_channel_init(channel)
                if scenario == "client-exit":
                    verify_client_exit(context, tag, channel)
                else:
                    verify_server_exit(context, tag, channel, scenario)
        print(f"SDK restart PASS scenario={scenario} repetitions={repeat} stale_requests_per_exit={CAPACITY}",
              flush=True)
    print(f"SDK restart suite PASS forced_exits={repeat * (len(SERVER_CUTS) + 1)} "
          f"elapsed_s={time.monotonic() - started:.2f}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeat", type=int, default=5, help="repetitions per fault checkpoint (default: 5)")
    args = parser.parse_args()
    if sys.platform != "win32":
        parser.error("This test needs Windows named mappings.")
    if not 1 <= args.repeat <= 100:
        parser.error("Use 1 to 100 repetitions per checkpoint.")
    try:
        build_sdk()
        run(args.repeat)
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        sys.exit(str(error))
