"""Exercise EtherCAT over a loopback-only QEMU Ethernet link."""
# SPDX-License-Identifier: MIT

import json
import select
import socket
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

from control import receive_exact
from ethercat_slave import (ACK, ALCTL, ALSTAT, AL_SM_WATCHDOG, BWR, BRD, DLALIAS, FPRD, FPWR, INIT, LRW,
                            OP, PDO_BYTES, PDO_CHANNEL, PDO_CHANNEL_BYTES, SAFE_OP, SAFE_OUTPUT, TYPE,
                            WATCHDOG_MISSED_OUTPUTS, Datagram, SyntheticSlave)

PDO_RX_FRAME_BUDGET = 4
PDO_WIRE_INDEX_FIRST = 16
PDO_WIRE_INDEX_COUNT = 256 - PDO_WIRE_INDEX_FIRST
PDO_WARMUP_EXCHANGES = 3
MIN_ETHERNET_FRAME = 60
MAX_ETHERNET_FRAME = 1514


def receive_frame(peer):
    if peer.type == socket.SOCK_DGRAM:
        # Allow one extra byte to detect truncated oversized datagrams.
        frame = peer.recv(MAX_ETHERNET_FRAME + 1)
        length = len(frame)
    else:
        length, = struct.unpack("!I", receive_exact(peer, 4))
        frame = None
    if not MIN_ETHERNET_FRAME <= length <= MAX_ETHERNET_FRAME:
        raise RuntimeError(f"Unexpected Ethernet frame length {length}.")
    return receive_exact(peer, length) if frame is None else frame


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
    if peer.type == socket.SOCK_DGRAM:
        if peer.send(frame) != len(frame):
            raise RuntimeError("Could not send the complete Ethernet datagram.")
    else:
        peer.sendall(struct.pack("!I", len(frame)) + frame)


def send_paced_frames(peer, frames):
    # Let QEMU's e1000 RX path hand each frame to the guest before sending the next.
    for index, frame in enumerate(frames):
        if index:
            time.sleep(0.005)
        send_frame(peer, frame)


def exchange_raw(peer):
    reply = status_reply(receive_request(peer, 0x41), 2, 1)
    send_frame(peer, reply)
    receive_request(peer, 0x42)
    send_frame(peer, reply)


def next_transaction(peer, previous, used_indices, retry_reply=None):
    last_reply = time.monotonic()
    while True:
        request = receive_request(peer)
        if request == previous:
            now = time.monotonic()
            if retry_reply is not None and now - last_reply >= 0.010:
                send_frame(peer, retry_reply)
                last_reply = now
            continue  # SOEM retransmits the same datagram until its timeout.
        if request[17] in used_indices:
            raise RuntimeError(f"Unexpected reuse of EtherCAT index {request[17]}.")
        used_indices.add(request[17])
        return request


def exchange_soem(peer, *, timing=False, warmup=False, pool_test=False, fixture_log=None, previous_boot_prime=None,
                  wire_trace=False, fixture_wait=False, pcap_enabled=True):
    first = receive_request(peer)
    used_indices = {first[17]}
    reply = status_reply(first, 2, 1)
    send_frame(peer, reply)
    silent = next_transaction(peer, first, used_indices, retry_reply=reply)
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
    previous, startup_prime = exchange_pdo(peer, slave, previous, repeated_cycles=24 if timing else 256,
                                           previous_boot_prime=previous_boot_prime)
    fixture_trace = []
    try:
        if timing:
            if pool_test:
                previous = exchange_tx_pool_probe(peer, slave, previous)
            previous = exchange_pdo_timing(peer, slave, previous, fixture_trace,
                                           inject_faults=False, warmup=warmup, wire_trace=wire_trace,
                                           fixture_wait=fixture_wait)
            previous = exchange_pdo_timing(peer, slave, previous, fixture_trace,
                                           inject_faults=True, warmup=warmup, wire_trace=wire_trace,
                                           fixture_wait=fixture_wait)
        else:
            previous = exchange_pdo_reuse_holdoff(peer, slave, previous)
            previous = exchange_pdo_socket_reopen(peer, slave, previous)
            previous = exchange_pdo_outage(peer, slave, previous, 0x41, 0x4e, stale_samples=True)
            previous = exchange_pdo_outage(peer, slave, previous, 0x31, 0x4b, block_outputs=True)
            previous = exchange_pdo_outage(peer, slave, previous, 0x61, 0x6b,
                                           recovery_fault=retry_al_status, invalid_replies=True)
            previous = exchange_pdo_outage(peer, slave, previous, 0x51, 0x5b, recovery_fault=late_safe_op_status)
            previous = exchange_pdo_outage(peer, slave, previous, 0x71, None)
        expect_empty_scan(peer, previous)
    finally:
        if fixture_log is not None:
            capture = fixture_trace
            if fixture_wait or not pcap_enabled:
                capture = {"pcap": pcap_enabled, "receive_wait": fixture_wait, "frames": fixture_trace}
            fixture_log.write_text(json.dumps(capture), encoding="utf-8")
    for row in fixture_trace:
        if row["slot"] is not None and row["sent_ns"] is not None:
            turnaround_ns = row["sent_ns"] - row["received_ns"]
            print(f"PDO FIXTURE {row['phase']} slot={row['slot']} turnaround_ns={turnaround_ns}")
    return startup_prime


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


def pdo_with_input_value(data, value):
    return data[:PDO_CHANNEL_BYTES] + bytes((value,)) + data[PDO_CHANNEL_BYTES + 1:]


def exchange_pdo(peer, slave, previous, *, repeated_cycles, previous_boot_prime):
    # SAFE-OP priming, then OP success, reply loss, low WKC and recovery.
    commands = (0x00, 0x12, 0x27, 0x36, 0x48, *(0x80 + cycle % 0x80 for cycle in range(repeated_cycles)))
    cycle = 0
    dropped = None
    startup_prime = None
    stale_prime_sent = False
    for _ in range(512):
        frame = receive_frame(peer)
        if frame == previous:
            continue
        previous = frame
        request = Datagram.parse(frame)
        if request.command != LRW:
            if stale_prime_sent and cycle == 0:
                raise RuntimeError("The guest left startup priming after receiving the previous boot's sample.")
            if request.index >= PDO_WIRE_INDEX_FIRST:
                raise RuntimeError(f"Control datagram used PDO wire index {request.index}.")
            send_frame(peer, slave.exchange(request))
            continue
        expected_index = PDO_WIRE_INDEX_FIRST + (cycle + stale_prime_sent) % PDO_WIRE_INDEX_COUNT
        if request.index != expected_index:
            raise RuntimeError(f"PDO cycle {cycle} expected wire index {expected_index}, got {request.index}.")
        data = slave.process_data(request)
        if data[0] != commands[cycle]:
            raise RuntimeError(f"PDO cycle {cycle} expected output 0x{commands[cycle]:02x}, got 0x{data[0]:02x}.")
        if cycle == 0 and startup_prime is None:
            startup_prime = data[PDO_CHANNEL_BYTES:]
            if previous_boot_prime is not None:
                value, session, sequence = PDO_CHANNEL.unpack(startup_prime)
                old_value, old_session, old_sequence = PDO_CHANNEL.unpack(previous_boot_prime)
                if value != old_value or sequence != old_sequence or session == old_session:
                    raise RuntimeError("Consecutive boot primes must differ only in their boot session.")
                send_frame(peer, request.reply(data[:PDO_CHANNEL_BYTES] + previous_boot_prime, 3))
                stale_prime_sent = True
                continue
        if cycle == 2:
            dropped = request.reply(data, 3)
        elif cycle == 3:
            send_frame(peer, request.reply(pdo_with_input_value(data, 0xe1), 2))
        else:
            reply = request.reply(data, 3)
            if cycle == 4:
                wrong_address = bytearray(request.reply(pdo_with_input_value(data, 0x7f), 3))
                wrong_address[18] ^= 1  # Same index and format, different logical address.
                invalid = [dropped] + [wrong_address] * (PDO_RX_FRAME_BUDGET - 2)
                send_paced_frames(peer, [*invalid, reply])
            else:
                send_frame(peer, reply)
        cycle += 1
        if cycle == len(commands):
            if stale_prime_sent:
                print("SOEM fixture verified a previous-boot prime was ignored and zero output was retried.",
                      flush=True)
            frames = cycle + stale_prime_sent
            print(f"SOEM fixture verified {frames} PDO outputs, withheld one reply, returned WKC 2, "
                  f"and injected late and wrong-address LRW replies.", flush=True)
            print(f"SOEM fixture PDO wire indexes distinct={min(frames, PDO_WIRE_INDEX_COUNT)} "
                  f"wraps={(frames - 1) // PDO_WIRE_INDEX_COUNT} frames={frames}.", flush=True)
            return previous, startup_prime
    raise RuntimeError(f"PDO exchange stopped after {cycle} cycles.")


def exchange_tx_pool_probe(peer, slave, previous):
    before = Datagram.parse(previous)
    for advance in (1, 2, 2):
        frame = receive_frame(peer)
        request = Datagram.parse(frame)
        _, previous_session, previous_sequence = PDO_CHANNEL.unpack_from(before.data)
        expected_index = PDO_WIRE_INDEX_FIRST + (before.index - PDO_WIRE_INDEX_FIRST + advance) % PDO_WIRE_INDEX_COUNT
        if request.command != LRW or slave.state != OP or len(request.data) != PDO_BYTES:
            raise RuntimeError("Expected an OP process-data request in the TX pool test.")
        output, session, sequence = PDO_CHANNEL.unpack_from(request.data)
        if (output != SAFE_OUTPUT or session != previous_session or sequence != previous_sequence + advance or
                request.index != expected_index):
            raise RuntimeError("TX pool test expected zero output and no wire frame from the failed send.")
        send_frame(peer, request.reply(slave.process_data(request), 3))
        before = request
    print("SOEM fixture verified zero output before and after TX pool exhaustion and no failed send on the wire.",
          flush=True)
    return frame


def recovery_request(peer, slave, previous, *, state=None):
    command, register, data = ((FPRD, ALSTAT, bytes(6)) if state is None else
                               (FPWR, ALCTL, struct.pack("<H", state)))
    for retries in range(8):
        frame = receive_frame(peer)
        if frame == previous:
            continue
        request = Datagram.parse(frame)
        if (request.command, request.position, request.register, request.data) != (
            command, slave.station, register, data
        ):
            raise RuntimeError(f"Unexpected frame while waiting for recovery register 0x{register:04x}: {frame.hex()}.")
        return request, retries
    raise RuntimeError(f"No new recovery request for register 0x{register:04x} after retransmissions.")


def retry_al_status(peer, slave, previous):
    request, _ = recovery_request(peer, slave, previous)
    if receive_frame(peer) != request.frame:
        raise RuntimeError("Initial recovery AL-status read did not retry after its withheld reply.")
    send_frame(peer, slave.exchange(request))
    print(f"SOEM fixture AL-status retry index={request.index} withheld=1 replied=1.", flush=True)
    return request.frame


def late_safe_op_status(peer, slave, previous):
    initial, _ = recovery_request(peer, slave, previous)
    send_frame(peer, slave.exchange(initial))
    safe_op, _ = recovery_request(peer, slave, initial.frame, state=SAFE_OP)
    send_frame(peer, slave.exchange(safe_op))

    expired, _ = recovery_request(peer, slave, safe_op.frame)
    if slave.state != SAFE_OP or slave.al_status_code != 0 or slave.output != SAFE_OUTPUT:
        raise RuntimeError("The fixture must hold clean SAFE-OP while its reply is withheld.")
    late_reply = slave.exchange(expired)
    probe, expired_retries = recovery_request(peer, slave, expired.frame)
    if probe.index == expired.index:
        raise RuntimeError("The new AL-status read reused the withheld reply's index.")

    # The new read proves that the original transaction has returned to its caller.
    # Supply only the old reply. Any state write or PDO before the next read fails the fixture.
    send_frame(peer, late_reply)
    fresh, probe_retries = recovery_request(peer, slave, probe.frame)
    if fresh.index in (expired.index, probe.index):
        raise RuntimeError("The clean AL-status recovery attempt reused a test index.")
    send_frame(peer, slave.exchange(fresh))
    print(f"SOEM fixture late SAFE-OP AL-status old_index={expired.index} probe_index={probe.index} "
          f"fresh_index={fresh.index} expired_retries={expired_retries} probe_retries={probe_retries}.", flush=True)
    return fresh.frame


def exchange_pdo_reuse_holdoff(peer, slave, previous):
    initial, _ = recovery_request(peer, slave, previous)
    if slave.state != OP:
        raise RuntimeError("Expected OP before the index holdoff recovery check.")
    send_frame(peer, slave.exchange(initial))
    safe_op, _ = recovery_request(peer, slave, initial.frame, state=SAFE_OP)
    send_frame(peer, slave.exchange(safe_op))
    readback, _ = recovery_request(peer, slave, safe_op.frame)
    if slave.state != SAFE_OP or slave.output != SAFE_OUTPUT:
        raise RuntimeError("The index holdoff recovery did not bring the simulated slave to SAFE-OP.")
    send_frame(peer, slave.exchange(readback))
    # Both early priming attempts must be suppressed before the next recovery begins.
    retry, _ = recovery_request(peer, slave, readback.frame)
    send_frame(peer, slave.exchange(retry))
    return exchange_pdo_outage(peer, slave, retry.frame, None, 0x2b)


def following_pdo_index(index):
    return PDO_WIRE_INDEX_FIRST + (index - PDO_WIRE_INDEX_FIRST + 1) % PDO_WIRE_INDEX_COUNT


def exchange_pdo_socket_reopen(peer, slave, previous):
    next_index = following_pdo_index(Datagram.parse(previous).index)
    safe_op, _ = recovery_request(peer, slave, previous, state=SAFE_OP)
    send_frame(peer, slave.exchange(safe_op))
    readback, _ = recovery_request(peer, slave, safe_op.frame)
    reply = slave.exchange(readback)
    if slave.state != SAFE_OP or slave.output != SAFE_OUTPUT:
        raise RuntimeError("The simulated slave must reach SAFE-OP before socket reopen.")
    send_frame(peer, reply)

    # Model already-in-flight receive traffic while the replacement socket is quarantined.
    time.sleep(0.050)
    send_paced_frames(peer, [reply] * 3)
    readable, _, _ = select.select([peer], [], [], 0.120)
    if readable or slave.state != SAFE_OP or slave.output != SAFE_OUTPUT:
        raise RuntimeError("EtherCAT traffic resumed before the socket quiet window.")

    previous = exchange_pdo_outage(peer, slave, readback.frame, None, 0x2d, next_index=next_index)
    print(f"SOEM fixture verified socket reopen with safe outputs and preserved PDO index {next_index}.",
          flush=True)
    return previous


def exchange_pdo_outage(peer, slave, previous, first, resumed, *, block_outputs=False, recovery_fault=None,
                        invalid_replies=False, next_index=None, stale_samples=False):
    missed = () if first is None else range(first, first + 3)
    prime_start = len(missed)
    commands = (*missed, SAFE_OUTPUT, SAFE_OUTPUT)
    if resumed is not None:
        commands += (SAFE_OUTPUT, resumed)
    bad_primes = 2 if resumed is None else 1
    after_reopen = next_index is not None
    prior_output = slave.output
    cached_input, cached_safe_input = slave.pdo_input, slave.safe_pdo_input
    if stale_samples and (cached_input is None or cached_safe_input is None):
        raise RuntimeError("The stale-input case needs previous application and safe-output samples.")
    cycle = 0
    for _ in range(64):
        frame = receive_frame(peer)
        if frame == previous:
            continue
        previous = frame
        request = Datagram.parse(frame)
        if request.command != LRW:
            if cycle < prime_start:
                raise RuntimeError("The master handled the outage before three invalid cycles.")
            send_frame(peer, slave.exchange(request))
            continue

        if after_reopen:
            if request.index != next_index:
                raise RuntimeError(f"PDO after socket reopen expected index {next_index}, got {request.index}.")
            next_index = following_pdo_index(next_index)
        output = commands[cycle]
        if (request.position, request.register, len(request.data)) != (0, 0, PDO_BYTES) or request.data[0] != output:
            raise RuntimeError(f"PDO outage cycle {cycle} expected output 0x{output:02x}: {frame.hex()}.")

        if cycle < prime_start:
            if block_outputs:
                slave.miss_output()
                watchdog_tripped = cycle + 1 >= WATCHDOG_MISSED_OUTPUTS
                expected_output = SAFE_OUTPUT if watchdog_tripped else prior_output
            else:
                data = slave.process_data(request)
                expected_output = output
                if invalid_replies:
                    malformed = bytearray(request.reply(data, 3))
                    malformed[14] -= 1  # Deliberately inconsistent length in the synthetic reply.
                    send_paced_frames(peer, [malformed] * PDO_RX_FRAME_BUDGET)
                elif stale_samples:
                    send_frame(peer, request.reply(request.data[:PDO_CHANNEL_BYTES] + cached_input, 3))
            if slave.output != expected_output:
                raise RuntimeError(f"Unexpected applied output during PDO outage cycle {cycle}.")
        elif cycle < prime_start + bad_primes:
            if slave.state != SAFE_OP or not slave.safe_op_observed or slave.output != SAFE_OUTPUT:
                raise RuntimeError("The first recovery PDO arrived before clean SAFE-OP with safe output.")
            if stale_samples:
                # The safe value is correct, but the slave's sampled sequence is still old.
                send_frame(peer, request.reply(request.data[:PDO_CHANNEL_BYTES] + cached_safe_input, 3))
            else:
                send_frame(peer, request.reply(pdo_with_input_value(request.data, 0xe1), 2))
        else:
            expected_state = SAFE_OP if cycle == prime_start + 1 else OP
            if slave.state != expected_state:
                raise RuntimeError(f"Unexpected slave state {slave.state} in recovery cycle {cycle}.")
            data = slave.process_data(request)
            if slave.output != output:
                raise RuntimeError(f"Unexpected applied output after PDO outage cycle {cycle}.")
            send_frame(peer, request.reply(data, 3))

        cycle += 1
        if cycle == prime_start:
            state = (SAFE_OP, AL_SM_WATCHDOG) if block_outputs else (OP, 0)
            if (slave.state, slave.al_status_code) != state:
                raise RuntimeError("The slave reported the wrong state after sustained PDO loss.")
            if recovery_fault is not None:
                previous = recovery_fault(peer, slave, previous)
        if cycle == len(commands):
            if resumed is None:
                print("SOEM fixture verified SAFE-OP with safe outputs after failed priming.", flush=True)
            elif stale_samples:
                print("SOEM fixture supplied three old application samples and one old safe sample with WKC 3, "
                      "then verified fresh zero-output qualification and recovery.", flush=True)
            elif first is None and not after_reopen:
                print("SOEM fixture saw no early PDO output and verified recovery after the index holdoff.",
                      flush=True)
            elif not after_reopen:
                case = "blocked outputs and watchdog trip" if block_outputs else "lost replies with outputs applied"
                print(f"SOEM fixture verified PDO recovery after {case}.", flush=True)
            return previous
    raise RuntimeError(f"PDO outage exchange stopped after {cycle} cycles.")


def trace_timing_frame(peer, trace, phase, request, received_ns, *, slot=None, reply=None, action="reply",
                       wire_trace=False, wait=None):
    row = {
        "phase": phase, "slot": slot, "index": request.index, "command": request.command,
        "register": request.register, "received_ns": received_ns, "action": action,
        "send_ns": None, "sent_ns": None,
    }
    trace.append(row)
    if reply is not None:
        row["send_ns"] = time.perf_counter_ns()
        send_frame(peer, reply)
        row["sent_ns"] = time.perf_counter_ns()
    if wire_trace:
        row["request_frame"] = request.frame.hex()
        row["reply_frame"] = reply.hex() if reply is not None else None
    if wait is not None:
        row["wait_enter_ns"], row["ready_ns"] = wait


def exchange_pdo_timing(peer, slave, previous, fixture_trace, *, inject_faults, warmup, wire_trace=False,
                        fixture_wait=False):
    first = 0x80 if inject_faults else 0x20
    phase = "fault" if inject_faults else "nominal"
    previous_slot = -1
    exchanges = dropped = low_wkc = 0
    warmed = 0
    recovering = False
    safe_prime = False
    for _ in range(128):
        wait = None
        if fixture_wait:
            timeout = peer.gettimeout()
            enter = time.perf_counter_ns()
            readable, _, _ = select.select([peer], [], [], timeout)
            ready = time.perf_counter_ns()
            if not readable:
                raise TimeoutError("Fixture waited for a scheduled PDO frame.")
            wait = (enter, ready)
        frame = receive_frame(peer)
        received_ns = time.perf_counter_ns()
        if frame == previous:
            trace_timing_frame(peer, fixture_trace, phase, Datagram.parse(frame), received_ns,
                               action="duplicate")
            continue
        previous = frame
        request = Datagram.parse(frame)
        if warmup and warmed < PDO_WARMUP_EXCHANGES:
            if request.command != LRW or request.data[:1] != bytes((SAFE_OUTPUT,)) or slave.state != OP:
                raise RuntimeError(f"Expected a zero-output OP exchange before the {phase} phase.")
            data = slave.process_data(request)
            trace_timing_frame(peer, fixture_trace, phase, request, received_ns,
                               reply=request.reply(data, 3), action="warmup")
            warmed += 1
            continue
        if request.command != LRW:
            if not recovering and (request.command, request.register) != (FPRD, ALSTAT):
                raise RuntimeError(f"Unexpected control request during the {phase} PDO phase.")
            recovering = True
            trace_timing_frame(peer, fixture_trace, phase, request, received_ns, reply=slave.exchange(request))
            continue

        data = slave.process_data(request)
        if recovering:
            if data[0] != SAFE_OUTPUT or slave.output != SAFE_OUTPUT:
                raise RuntimeError("Scheduled PDO recovery sent an active output.")
            if slave.state == SAFE_OP:
                safe_prime = True
            elif not safe_prime:
                raise RuntimeError("Scheduled PDO recovery entered OP without priming.")
            trace_timing_frame(peer, fixture_trace, phase, request, received_ns, reply=request.reply(data, 3))
            if slave.state == OP:
                print(f"SOEM fixture timing {phase} exchanges={exchanges} dropped={dropped} "
                      f"low_wkc={low_wkc} safe_recovery=1 warmup={warmed}.", flush=True)
                return previous
            continue

        slot = data[0] - first
        if not previous_slot < slot < 64:
            raise RuntimeError(f"Duplicate, unordered or invalid PDO slot {slot} in {phase}.")
        previous_slot = slot
        exchanges += 1
        if inject_faults and slot == 6:
            dropped += 1
            trace_timing_frame(peer, fixture_trace, phase, request, received_ns, slot=slot, action="drop",
                               wire_trace=wire_trace, wait=wait)
            continue
        if inject_faults and slot == 4:
            low_wkc += 1
            reply = request.reply(pdo_with_input_value(data, 0xe1), 2)
        else:
            reply = request.reply(data, 3)
        trace_timing_frame(peer, fixture_trace, phase, request, received_ns, slot=slot, reply=reply,
                           wire_trace=wire_trace, wait=wait)
    raise RuntimeError(f"Scheduled PDO phase {phase} did not complete.")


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


def run_ethernet(cmd, log, pass_status, exchange, marker, *, thread_log=None, accelerator="tcg", transport="tcp",
                 pcap=None):
    udp = transport == "udp"
    with socket.socket(type=socket.SOCK_DGRAM if udp else socket.SOCK_STREAM) as endpoint, log.open("wb") as serial:
        endpoint.bind(("127.0.0.1", 0))
        endpoint.settimeout(15)
        port = endpoint.getsockname()[1]
        if udp:
            backend = ("dgram,id=wire,local.type=inet,local.host=127.0.0.1,local.port=0,"
                       f"remote.type=inet,remote.host=127.0.0.1,remote.port={port}")
        else:
            endpoint.listen(1)
            backend = f"socket,id=wire,connect=127.0.0.1:{port}"
        cmd = [*cmd, "-netdev", backend, "-device", "e1000,netdev=wire"]
        if pcap is not None:
            filename = str(pcap).replace(",", ",,")
            cmd.extend(("-object", f"filter-dump,id=pdo-capture,netdev=wire,file={filename},maxlen=1518"))
        if thread_log is not None:
            cmd.extend(("-name", "debug-threads=on"))
        with subprocess.Popen(cmd, stdout=serial, stderr=subprocess.STDOUT) as process:
            sampler = None
            try:
                if udp:
                    # QEMU binds its own ephemeral port. Keep its first frame queued
                    # and restrict the fixture to that sender for the rest of the boot.
                    _, address = endpoint.recvfrom(MAX_ETHERNET_FRAME + 1, socket.MSG_PEEK)
                    endpoint.connect(address)
                    peer = endpoint
                else:
                    peer, _ = endpoint.accept()
                with peer:
                    peer.settimeout(5)
                    if not udp:
                        peer.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    if thread_log is not None:
                        sampler = subprocess.Popen([
                            Path(sys.base_prefix) / "python.exe",
                            Path(__file__).with_name("host_thread_trace.py"),
                            str(process.pid), str(threading.get_native_id()), thread_log, accelerator,
                        ])
                    result = exchange(peer)
                    code = process.wait(timeout=10)
            finally:
                if process.poll() is None:
                    process.kill()
                process.wait()
                if sampler is not None:
                    try:
                        sampler_code = sampler.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        sampler.kill()
                        sampler.wait()
                        raise
            if sampler is not None and sampler_code != 0:
                raise RuntimeError(f"Windows thread sampler failed for {log}.")

    output = log.read_text(encoding="utf-8", errors="replace")
    print(output, end="", flush=True)
    if code != pass_status or output.splitlines().count(marker) != 1:
        raise RuntimeError(f"Unexpected Ethernet test result ({code}). See {log}")
    return result
