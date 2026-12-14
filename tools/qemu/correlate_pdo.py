"""Audit SOEM guest timing and align Windows host traces within packet timing bounds."""
# SPDX-License-Identifier: MIT

import argparse
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from itertools import groupby, pairwise
import json
from pathlib import Path
import re
from statistics import median
import struct

from ethercat_slave import ALSTAT, Datagram, FPRD, LRW, PDO_BYTES, PDO_CHANNEL, PDO_CHANNEL_BYTES


# The pinned QEMU HPET ticks every 10 ns.
HPET_TICK_NS = 10
NS_PER_SECOND = 1_000_000_000
QPC_ROUNDING_NS = 100
E1000_ICR_RXT0 = 1 << 7
PCAP_RECORD_HEADER_BYTES = 16


@dataclass(frozen=True)
class ModelReceive:
    ingress: int
    dd_start: int
    writeback: int
    high: bool
    asserted: int | None


@dataclass(frozen=True)
class ModelSample:
    offset_upper: int
    fixture_send: int
    cutoff: int
    receive: ModelReceive
    observation: tuple[int, int] | None


@dataclass(frozen=True)
class ModelNetworkSend:
    dump_enter: int
    write_enter: int
    write_exit: int
    dump_exit: int
    udp_enter: int
    udp_exit: int


@dataclass(frozen=True)
class ModelTransmit:
    entered: int
    submit: int
    submitted: int
    finished: int
    network: ModelNetworkSend | None = None


@dataclass(frozen=True)
class TransmitSample:
    model: ModelTransmit
    guest_ticks: int
    before: tuple[int, int]
    after: tuple[int, int]
    fixture_received: int
    cutoff: int
    fixture_wait: tuple[int, int] | None


def frame_fingerprint(frame):
    value = 14695981039346656037
    for byte in frame:
        value = ((value ^ byte) * 1099511628211) & ((1 << 64) - 1)
    return value


def read_model_trace(path, *, require_network=False, pcap_enabled=True):
    """Read e1000 writebacks, pin edges and optional transmit stage records."""
    with path.open("rb") as fp:
        raw = fp.read(1024 * 1024 + 1)
    if not raw or len(raw) > 1024 * 1024 or not raw.endswith(b"\n"):
        raise ValueError("Missing, oversized or truncated e1000 model trace.")
    frames, edges = {}, {}
    transmits = defaultdict(list)
    network_count = 0
    for line in raw.decode("ascii").splitlines():
        network = re.fullmatch(
            r"e1000_openrt64_net fingerprint=([0-9a-f]{16}) size=(\d+) dump_enter=(\d+) "
            r"write_enter=(\d+) write_exit=(\d+) dump_exit=(\d+) udp_enter=(\d+) udp_exit=(\d+) "
            r"written=(-?\d+) sent=(-?\d+)", line)
        if network:
            size, *stamps, written, sent = map(int, network.groups()[1:])
            key = (size, int(network[1], 16))
            sends = transmits.get(key)
            if not sends or sends[-1].network is not None or sent != size:
                raise ValueError("Missing matching TDT event or incomplete UDP write.")
            if pcap_enabled:
                if written != size + PCAP_RECORD_HEADER_BYTES:
                    raise ValueError("Incomplete PCAP write.")
                timed_stages = stamps
            else:
                if written or any(stamps[:4]):
                    raise ValueError("Unexpected PCAP activity in a model-only capture.")
                timed_stages = stamps[4:]
            last = sends[-1]
            points = [last.submit, *timed_stages, last.submitted]
            if points != sorted(points):
                raise ValueError("Invalid ordering of PCAP and UDP send timestamps.")
            sends[-1] = replace(last, network=ModelNetworkSend(*stamps))
            network_count += 1
            continue
        tx = re.fullmatch(
            r"e1000_openrt64_tx fingerprint=([0-9a-f]{16}) size=(\d+) count=(\d+) "
            r"entered=(\d+) submit=(\d+) submitted=(\d+) finished=(\d+)", line)
        if tx:
            size, count, entered, submit, submitted, finished = map(int, tx.groups()[1:])
            if not (14 <= size <= 128 and count == 1 and 0 < entered <= submit <= submitted <= finished):
                raise ValueError("Invalid or multi-frame e1000 TDT record.")
            transmits[size, int(tx[1], 16)].append(ModelTransmit(entered, submit, submitted, finished))
            continue
        rx = re.fullmatch(
            r"e1000_openrt64_rx id=(\d+) fingerprint=([0-9a-f]{16}) size=(\d+) "
            r"ingress=(\d+) dd_start=(\d+) writeback=(\d+) high=([01])", line)
        if rx:
            ident, fingerprint, size, ingress, dd_start, writeback, high = rx.groups()
            ident, size, ingress, dd_start, writeback = map(int, (ident, size, ingress, dd_start, writeback))
            if ident != len(frames) + 1 or not (14 <= size <= 128 and 0 < ingress <= dd_start <= writeback):
                raise ValueError("Invalid e1000 model receive record.")
            frames[ident] = ((size, int(fingerprint, 16)), ingress, dd_start, writeback, high == "1")
            continue
        edge = re.fullmatch(
            r"e1000_openrt64_irq first=(\d+) last=(\d+) cause=0x([0-9a-f]+) asserted=(\d+)", line)
        if not edge:
            raise ValueError("Unrecognized e1000 model trace record.")
        first, last, asserted = map(int, (edge[1], edge[2], edge[4]))
        if not (0 < first <= last <= len(frames) + 1 and asserted > 0 and int(edge[3], 16) & E1000_ICR_RXT0):
            raise ValueError("Invalid e1000 RX interrupt edge.")
        for ident in range(first, last + 1):
            if ident in edges:
                raise ValueError("A receive completion belongs to multiple interrupt edges.")
            edges[ident] = asserted
    if not frames or edges.keys() - frames.keys():
        raise ValueError("Missing e1000 receive completions.")
    if (require_network or network_count) and (
            not network_count or network_count != sum(map(len, transmits.values()))):
        raise ValueError("Incomplete e1000 network-stage trace.")
    captures = defaultdict(list)
    for ident, (key, ingress, dd_start, writeback, high) in frames.items():
        asserted = edges.get(ident)
        if asserted is not None and asserted < writeback:
            raise ValueError("e1000 RX pin asserted before its associated writeback.")
        captures[key].append(ModelReceive(ingress, dd_start, writeback, high, asserted))
    return captures, transmits


def describe_model_phase(phase, samples, tx_offset=None):
    # Bounds use the earliest possible guest send and latest descriptor
    # observation. The DD write can become visible before its host call returns.
    upper = min((sample.offset_upper for sample in samples), default=None)
    lower = max((sample.receive.dd_start - sample.observation[1] - QPC_ROUNDING_NS
                 for sample in samples if sample.observation is not None), default=None)
    prior_width = upper - lower if lower is not None and upper is not None and lower <= upper else None
    if tx_offset is not None:
        tx_lower, tx_upper = tx_offset
        lower = tx_lower if lower is None else max(lower, tx_lower)
        upper = tx_upper if upper is None else min(upper, tx_upper)
    aligned = lower is not None and upper is not None and lower <= upper
    report = Counter()
    stage_data = {}
    edges = []
    observed_delays = []
    edge_to_observation = []
    for index, sample in enumerate(samples):
        model = sample.receive
        stage_data[index] = [max(0, model.ingress - sample.fixture_send), model.writeback - model.ingress]
        if model.asserted is not None:
            edges.append(model.asserted - model.writeback)
        elif model.high:
            report["already_high"] += 1
        else:
            report["no_rx_edge"] += 1
        if aligned:
            for stage, first, last in (("ingress", model.ingress, model.ingress),
                                       ("dd", model.dd_start, model.writeback)):
                if first >= sample.cutoff + upper:
                    report[f"{stage}_after"] += 1
                elif last < sample.cutoff + lower:
                    report[f"{stage}_before"] += 1
                else:
                    report[f"{stage}_uncertain"] += 1
            if sample.observation is not None:
                observed = sample.observation
                observed_delays.append((max(0, observed[0] + lower - model.writeback),
                                        observed[1] + upper - model.dd_start))
                if model.asserted is not None:
                    edge_to_observation.append((observed[0] + lower - model.asserted,
                                                observed[1] + upper - model.asserted))
    width = str(upper - lower) if aligned else "unresolved"
    comparison = f" rx_only_offset_width_ns={prior_width}" if tx_offset is not None and prior_width is not None else ""
    fields = ("already_high", "no_rx_edge", "ingress_before", "ingress_after", "ingress_uncertain",
              "dd_before", "dd_after", "dd_uncertain")
    print(f"  model {phase} replies={len(samples)} with_rx_edge={len(edges)} offset_width_ns={width}{comparison} " +
          " ".join(f"{field}={report[field]}" for field in fields))
    print_stage_durations(("fixture_send_to_ingress", "ingress_to_dd_complete"), stage_data)
    if edges:
        print(f"    dd_complete_to_rx_edge_ns median={median(edges):g} range={min(edges)}..{max(edges)}")
    if observed_delays:
        print(f"    dd_to_guest_observation_ns={min(lo for lo, _ in observed_delays)}.."
              f"{max(hi for _, hi in observed_delays)}")
    if edge_to_observation:
        print(f"    rx_edge_to_guest_observation_ns={min(lo for lo, _ in edge_to_observation)}.."
              f"{max(hi for _, hi in edge_to_observation)}")


def phase_rows(lines, prefix, phase):
    lead = f"PDO {prefix} {phase} "
    return [dict(part.split("=", 1) for part in line.removeprefix(lead).split())
            for line in lines if line.startswith(lead)]


def slots_for(lines, phase):
    trace = phase_rows(lines, "TRACE", phase)
    stage_rows = phase_rows(lines, "STAGES", phase)
    if len(trace) < 64 or len(stage_rows) < 64:
        return {}
    stages = {row["slot"]: row for row in stage_rows}
    if len(stages) != len(stage_rows):
        raise ValueError("Duplicate slot in the guest stage trace.")
    summaries = phase_rows(lines, "TIMING", phase)
    # Older timing captures do not record the period and used a 1 ms grid.
    period_us = int(summaries[0].get("period_us", 1000)) if summaries else 1000
    if len(summaries) > 1 or period_us not in (100, 1000):
        raise ValueError("Unexpected timing phase summary or period.")
    receive_cutoff_ns = None
    if summaries and "receive_guard_us" in summaries[0]:
        guard_us = int(summaries[0]["receive_guard_us"])
        if not 0 < guard_us < period_us:
            raise ValueError("Receive guard is outside the slot.")
        receive_cutoff_ns = (period_us - guard_us) * 1000
    slots = {}
    for row in trace:
        slot = int(row["slot"])
        entry = {**row, **stages[row["slot"]]}
        if slot in slots or entry["slot"] != str(len(slots)):
            raise ValueError("Unexpected order or duplicate in the guest slot trace.")
        if receive_cutoff_ns is not None:
            start, prepare, send, receive = (int(entry[key]) for key in
                                             ("start_error_ns", "prepare_ns", "send_ns", "receive_ns"))
            if send >= 0 and (min(start, prepare) < 0 or start + prepare >= receive_cutoff_ns):
                raise ValueError(f"{phase} slot {slot} sent after the slot cutoff.")
            if receive >= 0 and (send < 0 or start + prepare + send + receive >= receive_cutoff_ns):
                raise ValueError(f"{phase} slot {slot} matched a reply after the slot cutoff.")
        slots[slot] = entry
    if (
        len(slots) != 64 or len(stages) != 64 or
        any((int(row["release_cycles"]) - int(slots[0]["release_cycles"])) * HPET_TICK_NS !=
            slot * period_us * 1000 for slot, row in slots.items())
    ):
        raise ValueError(f"Guest trace does not match the {period_us} us HPET grid.")
    return slots


def read_sidecar(log, extension, default):
    path = log.with_suffix(extension)
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


def read_fixture(log):
    capture = read_sidecar(log, ".fixture.json", None)
    if capture is None or isinstance(capture, list):
        return capture, True, False
    if (not isinstance(capture, dict) or type(capture.get("pcap")) is not bool or
            type(capture.get("receive_wait")) is not bool or not isinstance(capture.get("frames"), list)):
        raise ValueError("Invalid fixture capture metadata.")
    return capture["frames"], capture["pcap"], capture["receive_wait"]


def pcap_frames(path):
    # This loopback capture contains only Ethernet frames from a short SOEM boot.
    with path.open("rb") as fp:
        data = memoryview(fp.read(1024 * 1024 + 1))
    byte_order = {b"\xd4\xc3\xb2\xa1": "<", b"\xa1\xb2\xc3\xd4": ">"}.get(bytes(data[:4]))
    if byte_order is None or not 24 <= len(data) <= 1024 * 1024:
        raise ValueError("Expected a bounded QEMU Ethernet PCAP capture.")
    major, minor, _, _, snaplen, link_type = struct.unpack_from(byte_order + "HHIIII", data, 4)
    if (major, minor, link_type) != (2, 4, 1) or not 0 < snaplen <= 65535:
        raise ValueError("Unexpected PCAP version, link type or snapshot length.")
    frames = Counter()
    offset = 24
    while offset < len(data):
        if offset + PCAP_RECORD_HEADER_BYTES > len(data):
            raise ValueError("Truncated QEMU PCAP record header.")
        _, usec, captured, original = struct.unpack_from(byte_order + "IIII", data, offset)
        start = offset + PCAP_RECORD_HEADER_BYTES
        offset = start + captured
        if not 14 <= captured == original <= snaplen or offset > len(data) or usec >= 1_000_000:
            raise ValueError("Truncated or invalid QEMU PCAP Ethernet frame.")
        frames[bytes(data[start:offset])] += 1
    return frames


def tsc_frequency_bounds(rows, slots):
    if len(rows) != 3:
        raise ValueError("Expected three TSC-to-HPET anchors.")
    anchors = [tuple(int(row[key]) for key in ("before", "hpet", "after")) for row in rows]
    begin_hpet, end_hpet = anchors[1][1], anchors[2][1]
    first_release = int(slots[0]["release_cycles"])
    last_slot = slots[len(slots) - 1]
    last_observed = int(last_slot["release_cycles"]) + max(
        0, int(last_slot["start_error_ns"]), int(last_slot["response_ns"])) // HPET_TICK_NS
    if begin_hpet > first_release or end_hpet < last_observed:
        raise ValueError("TSC calibration does not cover the release grid.")
    if any(not 0 <= before <= after or hpet < 0 for before, hpet, after in anchors):
        raise ValueError("Invalid TSC-to-HPET anchor.")

    bounds = []
    for (first_before, first_hpet, first_after), (last_before, last_hpet, last_after) in pairwise(anchors):
        hpet_ns = (last_hpet - first_hpet) * HPET_TICK_NS
        if hpet_ns <= HPET_TICK_NS or last_before <= first_after:
            raise ValueError("TSC or HPET did not advance between anchors.")
        # Allow for HPET quantization and for the read to fall anywhere in each TSC bracket.
        lower_hz = (last_before - first_after) * NS_PER_SECOND // (hpet_ns + HPET_TICK_NS)
        upper_divisor = hpet_ns - HPET_TICK_NS
        upper_hz = ((last_after - first_before) * NS_PER_SECOND + upper_divisor - 1) // upper_divisor
        bounds.append((lower_hz, upper_hz))
    lower = max(lo for lo, _ in bounds)
    upper = min(hi for _, hi in bounds)
    if not 0 < lower <= upper or (upper - lower) * 100 > lower:
        raise ValueError("TSC frequency intervals disagree or exceed 1% uncertainty.")
    return lower, upper


def guest_hpet_bounds(tick, anchors, frequency):
    """Bound a guest TSC observation in guest HPET nanoseconds."""
    bounds = []
    for row in anchors[1:]:
        hpet_ns = int(row["hpet"]) * HPET_TICK_NS
        left = (tick - int(row["after"])) * NS_PER_SECOND
        right = (tick - int(row["before"])) * NS_PER_SECOND
        bounds.append((hpet_ns + min(left // hz for hz in frequency) - HPET_TICK_NS,
                       hpet_ns + max(-(-right // hz) for hz in frequency) + HPET_TICK_NS))
    lower, upper = max(lo for lo, _ in bounds), min(hi for _, hi in bounds)
    if lower > upper:
        raise ValueError("Guest TSC-to-HPET observation bounds disagree.")
    return lower, upper


def transmit_sample(row, marks, anchors, frequency, model, cutoff, *, trace_wait):
    enter, exit_tick = (int(marks[key]) for key in ("tdt_enter", "tdt_exit"))
    if not (int(anchors[1]["before"]) <= enter <= exit_tick <= int(anchors[2]["after"]) and
            exit_tick - enter == int(marks["tdt_return_ticks"]) - int(marks["tdt_ticks"])):
        raise ValueError("Missing or inconsistent absolute guest TDT bracket.")
    received = row["received_ns"]
    earliest_send = model.network.udp_enter if model.network is not None else model.submit
    if type(received) is not int or received < earliest_send - QPC_ROUNDING_NS:
        raise ValueError("Fixture observed a request before the e1000 model submitted it.")
    wait = None
    if trace_wait:
        entered, ready = row["wait_enter_ns"], row["ready_ns"]
        if (model.network is None or type(entered) is not int or type(ready) is not int or
                not 0 < entered <= ready <= received or ready < earliest_send - QPC_ROUNDING_NS):
            raise ValueError("Invalid fixture socket readiness timestamps.")
        wait = (entered, ready)
    elif "wait_enter_ns" in row or "ready_ns" in row:
        raise ValueError("Fixture socket readiness timestamps lack capture metadata.")
    return TransmitSample(model, exit_tick - enter, guest_hpet_bounds(enter, anchors, frequency),
                          guest_hpet_bounds(exit_tick, anchors, frequency), received, cutoff, wait)


def describe_model_transmits(phase, samples, frequency):
    if not samples:
        print(f"  model_tx {phase} requests=0 offset_width_ns=unresolved")
        return None
    lower = max(s.model.finished - s.after[1] - QPC_ROUNDING_NS for s in samples.values())
    upper = min(s.model.entered - s.before[0] + QPC_ROUNDING_NS for s in samples.values())
    stages = {}
    network_stages = {}
    capture_stages = {}
    fixture_stages = {}
    wait_order = Counter()
    cutoff_report = Counter()
    ns_per_tick = 2 * NS_PER_SECOND / sum(frequency)
    for slot, sample in samples.items():
        tx = sample.model
        stages[slot] = (sample.guest_ticks * ns_per_tick, tx.finished - tx.entered,
                        tx.submit - tx.entered, tx.submitted - tx.submit, tx.finished - tx.submitted,
                        sample.fixture_received - tx.submit, sample.fixture_received - tx.submitted)
        if tx.network is not None:
            net = tx.network
            network_stages[slot] = (net.udp_enter - tx.submit, net.udp_exit - net.udp_enter,
                                    sample.fixture_received - net.udp_enter,
                                    sample.fixture_received - net.udp_exit)
            if net.dump_enter:
                capture_stages[slot] = (net.dump_exit - net.dump_enter, net.write_exit - net.write_enter,
                                        net.udp_enter - net.dump_exit)
            if sample.fixture_wait is not None:
                entered, ready = sample.fixture_wait
                fixture_stages[slot] = (ready - entered, ready - net.udp_enter, ready - net.udp_exit,
                                        sample.fixture_received - ready)
                if entered < net.udp_enter - QPC_ROUNDING_NS:
                    wait_order["wait_first"] += 1
                elif entered > net.udp_enter + QPC_ROUNDING_NS:
                    wait_order["udp_first"] += 1
                else:
                    wait_order["uncertain"] += 1
        if lower <= upper:
            boundaries = [("submit", tx.submit), ("fixture", sample.fixture_received)]
            if tx.network is not None:
                boundaries.append(("udp", tx.network.udp_enter))
            if sample.fixture_wait is not None:
                boundaries.append(("ready", sample.fixture_wait[1]))
            for label, timestamp in boundaries:
                if timestamp < sample.cutoff + lower:
                    cutoff_report[f"{label}_before"] += 1
                elif timestamp >= sample.cutoff + upper:
                    cutoff_report[f"{label}_after"] += 1
                else:
                    cutoff_report[f"{label}_uncertain"] += 1
    width = str(upper - lower) if lower <= upper else "unresolved"
    fields = ("submit_before", "submit_after", "submit_uncertain", "fixture_before", "fixture_after",
              "fixture_uncertain")
    if network_stages:
        fields += ("udp_before", "udp_after", "udp_uncertain")
    if fixture_stages:
        fields += ("ready_before", "ready_after", "ready_uncertain")
    print(f"  model_tx {phase} requests={len(samples)} offset_width_ns={width} " +
          " ".join(f"{field}={cutoff_report[field]}" for field in fields))
    print_stage_durations(("guest_tdt", "model_tdt", "entry_to_submit", "network_call", "send_return_to_exit",
                           "submit_to_fixture", "send_return_to_fixture"), stages)
    print_stage_durations(("pcap_filter", "pcap_writev", "filter_exit_to_udp"), capture_stages)
    print_stage_durations(("submit_to_udp", "udp_send", "udp_enter_to_fixture", "udp_return_to_fixture"),
                          network_stages)
    if fixture_stages:
        print("    fixture_wait " + " ".join(f"{field}={wait_order[field]}" for field in
                                             ("wait_first", "udp_first", "uncertain")))
        print_stage_durations(("select_wait", "udp_enter_to_ready", "udp_return_to_ready", "ready_to_receive"),
                              fixture_stages)
    return lower, upper


RX_PATH_POINTS = ("handoff", "worker", "queue", "dequeue")
RX_PATH_OUTCOMES = {
    "pending": range(5), "driver_alloc": (0,), "driver_copy": (0,), "driver_handoff": (1,),
    "stack_drop": (1, 2), "clone_alloc": (2,), "clone_drop": (2,),
    "socket_copy": (4,), "expired": (4,), "mismatch": (4,), "matched": (4,),
}
RX_SOCKET_OUTCOMES = ("expired", "mismatch", "matched")
RX_POLL_OUTCOMES = ("no_wait", "deadline", "select_stop", "socket_error", "expired", "matched", "frame_budget")
RX_POLL_TERMINAL_CALL = ("socket_error", "expired", "matched")
RX_POLL_FRAME_BUDGET = 4


def read_rx_paths(lines, phase, descriptors, begin, end, cutoffs):
    counts, = phase_rows(lines, "RX_PATH_COUNT", phase)
    paths = phase_rows(lines, "RX_PATH", phase)
    ids = [int(row["descriptor"]) for row in paths]
    if (int(counts["count"]) != len(paths) or ids != [int(row["descriptor"]) for row in descriptors] or
            ids != sorted(set(ids))):
        raise ValueError(f"Incomplete or ambiguous {phase} guest RX path trace.")
    for ident, row in zip(ids, paths):
        points = [int(row[key]) for key in RX_PATH_POINTS]
        seen = [stamp for stamp in points if stamp]
        outcome = row["outcome"]
        finish, wait = int(row["finish"]), int(row["slot_cutoff_us"])
        if (outcome not in RX_PATH_OUTCOMES or len(seen) not in RX_PATH_OUTCOMES[outcome] or
                points != seen + [0] * (len(points) - len(seen)) or seen != sorted(seen) or
                not begin <= ident <= min(seen, default=end) or max(seen, default=ident) > end or
                (finish == 0) != (outcome == "pending") or
                (finish and not max(seen, default=ident) <= finish <= end) or
                (wait and (outcome not in RX_SOCKET_OUTCOMES or wait not in cutoffs))):
            raise ValueError(f"Invalid {phase} guest RX path for descriptor {ident}.")
    return dict(zip(ids, paths))


def describe_rx_path_miss(phase, slot, path, cutoff, anchors, frequency):
    updates = [(label, int(path[label])) for label in (*RX_PATH_POINTS, "finish") if int(path[label])]
    last_before = "descriptor"
    next_relation = "unobserved"
    for label, stamp in updates:
        lo, hi = guest_hpet_bounds(stamp, anchors, frequency)
        if hi < cutoff:
            last_before = label
        else:
            next_relation = f"{label}_{'after' if lo >= cutoff else 'uncertain'}"
            break
    wait = int(path["slot_cutoff_us"])
    if wait:
        consumer = "same_slot" if wait == cutoff // 1000 else "other_slot"
    else:
        consumer = "outside_slots" if path["outcome"] in RX_SOCKET_OUTCOMES else "none"
    print(f"    rx_path_miss {phase} slot={slot} last_before={last_before} next={next_relation} "
          f"outcome={path['outcome']} consumer={consumer}")


def read_rx_polls(lines, phase, slots, socket_reads, paths, cutoff_offset, anchors, frequency):
    rows = phase_rows(lines, "RX_POLL", phase)
    if [int(row["slot"]) for row in rows] != list(slots):
        raise ValueError(f"Incomplete or unordered {phase} guest RX poll trace.")
    begin, end = int(anchors[1]["before"]), int(anchors[2]["after"])
    consumed = defaultdict(list)
    for path in paths.values():
        if int(path["slot_cutoff_us"]):
            consumed[int(path["slot_cutoff_us"])].append(path)
    polls = {}
    for raw in rows:
        poll = {key: int(value) for key, value in raw.items() if key != "outcome"}
        outcome = poll["outcome"] = raw["outcome"]
        slot = poll["slot"]
        trace = slots[slot]
        release = int(trace["release_cycles"]) * HPET_TICK_NS
        cutoff = (release + cutoff_offset) // 1000
        deadline, initial, waits = (poll[key] for key in ("deadline_us", "initial_us", "waits"))
        tx, enter, first, last, returned, leave = (
            poll[key] for key in ("send_return", "enter", "first_call", "last_call", "last_return", "leave"))
        calls, empty, rejected = (poll[key] for key in ("calls", "empty", "rejected"))
        matched = int(trace["receive_ns"]) >= 0
        sent = int(trace["send_ns"]) >= 0
        if (outcome not in RX_POLL_OUTCOMES or waits not in (0, 1) or
                (outcome == "no_wait") != (waits == 0) or (outcome == "matched") != matched or
                (tx != 0) != sent or (tx and not begin <= tx <= end) or
                (waits and (not sent or not begin <= tx <= enter <= leave <= end or
                            not release // 1000 < deadline <= cutoff or initial > cutoff_offset // 1000)) or
                (not waits and any((deadline, initial, enter, leave, calls))) or
                min(calls, empty, rejected) < 0 or calls != empty + rejected + (outcome in RX_POLL_TERMINAL_CALL) or
                rejected > RX_POLL_FRAME_BUDGET or
                (rejected == RX_POLL_FRAME_BUDGET) != (outcome == "frame_budget") or
                (calls and (initial <= 0 or not enter <= first <= last <= returned <= leave or
                            (calls == 1 and first != last))) or
                (not calls and any((first, last, returned))) or
                (waits and initial <= 0 and outcome != "deadline")):
            raise ValueError(f"Invalid {phase} guest RX poll for slot {slot}.")
        if waits:
            # The initial HPET read is floored to microseconds and lies between these TSC marks.
            sampled = (deadline - initial) * 1000
            lower, _ = guest_hpet_bounds(enter, anchors, frequency)
            _, upper = guest_hpet_bounds(first or leave, anchors, frequency)
            if sampled > upper or sampled + 999 < lower:
                raise ValueError(f"Initial budget disagrees with the {phase} RX poll for slot {slot}.")
        if matched:
            received = release + sum(int(trace[key]) for key in ("start_error_ns", "prepare_ns", "send_ns",
                                                                  "receive_ns"))
            if (returned != int(socket_reads[slot]["read"]) or tx != int(socket_reads[slot]["send_return"]) or
                    received >= deadline * 1000):
                raise ValueError(f"Matched reply disagrees with the {phase} RX poll for slot {slot}.")
        reads = consumed[cutoff]
        if (sum(path["outcome"] == "mismatch" for path in reads) > rejected or
                any(not calls or not first <= int(path["finish"]) <= returned or
                    (path["outcome"] in ("matched", "expired") and
                     (path["outcome"] != outcome or int(path["finish"]) != returned)) for path in reads)):
            raise ValueError(f"Guest RX paths disagree with the {phase} RX poll for slot {slot}.")
        polls[slot] = poll
    return polls


def poll_cutoff_relation(stamp, cutoff, anchors, frequency):
    if not stamp:
        return "unobserved"
    lower, upper = guest_hpet_bounds(stamp, anchors, frequency)
    return "before" if upper < cutoff else "after" if lower >= cutoff else "uncertain"


def describe_rx_poll_miss(phase, slot, poll, path, cutoff, anchors, frequency):
    queue = int(path["queue"])
    if not queue or not poll["calls"]:
        queue_mark = "unobserved"
    elif queue < poll["first_call"]:
        queue_mark = "before_first_call"
    elif queue < poll["last_call"]:
        queue_mark = "before_last_call"
    elif queue <= poll["last_return"]:
        queue_mark = "during_last_call"
    else:
        queue_mark = "after_last_return"
    deadline = poll["deadline_us"] * 1000 if poll["waits"] else cutoff // 1000 * 1000
    brackets = " ".join(f"{key}={poll_cutoff_relation(poll[key], deadline, anchors, frequency)}"
                        for key in ("send_return", "enter", "first_call", "last_return", "leave"))
    print(f"    rx_poll_miss {phase} slot={slot} outcome={poll['outcome']} initial_us={poll['initial_us']} "
          f"calls={poll['calls']} empty={poll['empty']} rejected={poll['rejected']} "
          f"queue_mark={queue_mark} {brackets}")


def describe_rx_polls(phase, polls, anchors, frequency):
    outcomes = Counter(poll["outcome"] for poll in polls.values())
    exhausted = sum(poll["waits"] and poll["initial_us"] <= 0 for poll in polls.values())
    sent_no_wait = sum(poll["send_return"] != 0 and not poll["waits"] for poll in polls.values())
    tx_late = sum(poll_cutoff_relation(poll["send_return"], poll["deadline_us"] * 1000,
                                       anchors, frequency) == "after" for poll in polls.values() if poll["waits"])
    print(f"  rx_poll {phase} sent_no_wait={sent_no_wait} entry_exhausted={exhausted} "
          f"send_return_after_deadline={tx_late} " +
          " ".join(f"{name}={outcomes[name]}" for name in RX_POLL_OUTCOMES))


def describe_wire_phase(lines, phase, fixture, frames, model=None, transmits=None, *, trace_wait=False,
                        trace_rx_path=False, trace_rx_poll=False):
    counts, = phase_rows(lines, "WIRE_COUNT", phase)
    records = phase_rows(lines, "WIRE", phase)
    if counts["overflow"] != "0" or int(counts["count"]) != len(records):
        raise ValueError(f"Incomplete {phase} guest descriptor log.")
    slots = slots_for(lines, phase)
    summary, = phase_rows(lines, "TIMING", phase)
    cutoff_offset = (int(summary["period_us"]) - int(summary["receive_guard_us"])) * 1000
    anchors = phase_rows(lines, "TX_ANCHOR", phase)
    frequency = tsc_frequency_bounds(anchors, slots)
    begin, end = int(anchors[1]["before"]), int(anchors[2]["after"])
    paths = {}
    socket_reads = {}
    polls = {}
    if trace_rx_path:
        cutoffs = {(int(slot["release_cycles"]) * HPET_TICK_NS + cutoff_offset) // 1000 for slot in slots.values()}
        paths = read_rx_paths(lines, phase, records, begin, end, cutoffs)
        socket_reads = {int(row["slot"]): row for row in phase_rows(lines, "RX", phase)}
        if socket_reads.keys() != slots.keys():
            raise ValueError(f"Incomplete {phase} socket read trace for the guest RX paths.")
    if trace_rx_poll:
        polls = read_rx_polls(lines, phase, slots, socket_reads, paths, cutoff_offset, anchors, frequency)
    observed = defaultdict(list)
    for row in records:
        irq, descriptor = int(row["irq"]), int(row["descriptor"])
        if not begin <= irq <= descriptor <= end:
            raise ValueError(f"Invalid {phase} guest descriptor timestamp.")
        observed[tuple(int(row[key]) for key in ("output", "index", "session", "sequence"))].append(row)

    report = Counter()
    seen_slots = set()
    late_bounds = []
    model_samples = []
    tx_samples = {}
    prior_fixture_end = 0
    tx_rows = {int(row["slot"]): row for row in phase_rows(lines, "TX", phase)} if transmits is not None else {}
    if transmits is not None and tx_rows.keys() != slots.keys():
        raise ValueError(f"Incomplete {phase} guest TDT trace.")
    first_output = 0x80 if phase == "fault" else 0x20
    for row in fixture:
        slot = row["slot"]
        if slot in seen_slots or slot not in slots:
            raise ValueError(f"Unexpected {phase} fixture slot {slot}.")
        seen_slots.add(slot)
        try:
            request = Datagram.parse(bytes.fromhex(row["request_frame"]))
        except (RuntimeError, struct.error) as error:
            raise ValueError(f"Invalid {phase} fixture request for slot {slot}.") from error
        if (request.command != LRW or len(request.data) != PDO_BYTES or request.index != row["index"] or
                request.data[0] != first_output + slot or (frames is not None and not frames[request.frame]) or
                int(slots[slot]["send_ns"]) < 0):
            raise ValueError(f"Fixture request for {phase} slot {slot} disagrees with guest or QEMU capture.")
        key = (request.data[0], request.index, *PDO_CHANNEL.unpack_from(request.data)[1:])
        stamps = observed.pop(key, [])
        matched = int(slots[slot]["receive_ns"]) >= 0
        cutoff = int(slots[slot]["release_cycles"]) * HPET_TICK_NS + cutoff_offset
        if transmits is not None:
            sends = transmits.get((len(request.frame), frame_fingerprint(request.frame)), [])
            if len(sends) != 1 or (frames is not None and frames[request.frame] != 1):
                raise ValueError(f"Missing or ambiguous TDT transmission for {phase} slot {slot}.")
            tx_samples[slot] = transmit_sample(row, tx_rows[slot], anchors, frequency, sends[0], cutoff,
                                               trace_wait=trace_wait)
        if trace_wait and row["wait_enter_ns"] < prior_fixture_end:
            raise ValueError(f"Overlapping fixture receive intervals for {phase} slot {slot}.")
        if row["reply_frame"] is None:
            if row["action"] != "drop" or row["send_ns"] is not None or row["sent_ns"] is not None or stamps or matched:
                raise ValueError(f"Invalid withheld reply evidence for {phase} slot {slot}.")
            report["withheld"] += 1
            prior_fixture_end = row["received_ns"]
            continue
        if row["sent_ns"] is None or row["action"] != "reply":
            raise ValueError(f"Missing fixture send completion for {phase} slot {slot}.")
        report["fixture_sent"] += 1
        reply = bytes.fromhex(row["reply_frame"])
        if len(reply) != len(request.frame):
            raise ValueError(f"Invalid reply length for {phase} slot {slot}.")
        data_start = len(request.frame) - PDO_BYTES - 2
        reply_data = reply[data_start:-2]
        wkc = int.from_bytes(reply[-2:], "little")
        echo = reply_data[PDO_CHANNEL_BYTES + 1:] == request.data[1:PDO_CHANNEL_BYTES]
        if (reply != request.reply(reply_data, wkc) or reply_data[:PDO_CHANNEL_BYTES] != request.data[:PDO_CHANNEL_BYTES] or
                (frames is not None and len(stamps) > frames[reply]) or
                any(int(s["wkc"]) != wkc or int(s["echo"]) != echo for s in stamps) or
                (matched and not stamps)):
            raise ValueError(f"Invalid receive evidence for {phase} slot {slot}.")
        if frames is not None and frames[reply]:
            report["qemu_rx"] += 1
        received, send_start, sent = (row[key] for key in ("received_ns", "send_ns", "sent_ns"))
        if any(type(stamp) is not int for stamp in (received, send_start, sent)) or not 0 < received <= send_start <= sent:
            raise ValueError(f"Invalid fixture send ordering for {phase} slot {slot}.")
        prior_fixture_end = sent
        descriptor = (guest_hpet_bounds(min(int(s["descriptor"]) for s in stamps), anchors, frequency)
                      if stamps else None)
        if model is not None:
            completions = model.get((len(reply), frame_fingerprint(reply)), [])
            if not len(stamps) <= len(completions) <= (frames[reply] if frames is not None else 1):
                raise ValueError(f"Inconsistent e1000 writeback count for {phase} slot {slot}.")
            if completions:
                report["model_dd"] += 1
                first = completions[0]
                if first.ingress < send_start - QPC_ROUNDING_NS:
                    raise ValueError(f"Invalid host QPC ordering for {phase} slot {slot}.")
                guest = slots[slot]
                guest_send = (int(guest["release_cycles"]) * HPET_TICK_NS +
                              int(guest["start_error_ns"]) + int(guest["prepare_ns"]))
                model_samples.append(ModelSample(received - guest_send + QPC_ROUNDING_NS, send_start, cutoff,
                                                 first, descriptor))
        if not stamps:
            continue
        if trace_rx_path:
            linked = [paths[int(stamp["descriptor"])] for stamp in stamps]
            accepted = [path for path in linked if path["outcome"] == "matched"]
            if (len(accepted) != int(matched) or
                    (matched and (int(accepted[0]["slot_cutoff_us"]) != cutoff // 1000 or
                                  any(accepted[0][key] != socket_reads[slot][key] for key in
                                      ("descriptor", "handoff", "worker", "queue")) or
                                  accepted[0]["finish"] != socket_reads[slot]["read"]))):
                raise ValueError(f"Guest RX path disagrees with socket match for {phase} slot {slot}.")
            if not matched and descriptor[1] < cutoff:
                first_path = min(linked, key=lambda path: int(path["descriptor"]))
                describe_rx_path_miss(phase, slot, first_path, cutoff, anchors, frequency)
                if trace_rx_poll:
                    describe_rx_poll_miss(phase, slot, polls[slot], first_path, cutoff, anchors, frequency)
                report["before_unmatched"] += 1
        report["guest_descriptor"] += 1
        report["extra_descriptors"] += len(stamps) - 1
        report["matched"] += matched
        lower, upper = descriptor
        if lower >= cutoff:
            if matched:
                raise ValueError(f"Accepted {phase} slot {slot} before its first descriptor was observed.")
            report["after_cutoff"] += 1
            late_bounds.append((lower - cutoff, upper - cutoff))
        elif upper < cutoff:
            report["before_cutoff"] += 1
        else:
            report["cutoff_uncertain"] += 1
    if observed or any(int(slot["receive_ns"]) >= 0 for i, slot in slots.items() if i not in seen_slots):
        raise ValueError(f"Unpaired {phase} guest receive evidence.")
    if transmits is not None and tx_samples.keys() != {slot for slot, row in tx_rows.items() if int(row["tdt_enter"])}:
        raise ValueError(f"Guest TDT write for {phase} lacks a matching fixture record.")

    receive_evidence = "qemu_rx" if frames is not None else "model_dd"
    fields = ("fixture_sent", receive_evidence, "guest_descriptor", "matched", "withheld", "before_cutoff", "after_cutoff",
              "cutoff_uncertain", "extra_descriptors")
    print(f"  wire {phase} " + " ".join(f"{field}={report[field]}" for field in fields))
    if trace_rx_path:
        outcomes = Counter(row["outcome"] for row in paths.values())
        print(f"  rx_path {phase} descriptors={len(paths)} before_unmatched={report['before_unmatched']} " +
              " ".join(f"{name}={outcomes[name]}" for name in RX_PATH_OUTCOMES))
    if trace_rx_poll:
        describe_rx_polls(phase, polls, anchors, frequency)
    if late_bounds:
        print(f"    descriptor_late_ns={min(lo for lo, _ in late_bounds)}..{max(hi for _, hi in late_bounds)}")
    offset = describe_model_transmits(phase, tx_samples, frequency) if transmits is not None else None
    if model is not None:
        describe_model_phase(phase, model_samples, offset)
    return model_samples


def audit_wire(log, lines, *, required=False, require_model=False, require_transmit=False, require_network=False,
               expect_pcap=None, expect_wait=None, require_rx_path=False, require_rx_poll=False):
    capture = log.with_suffix(".pcap")
    model_path = log.with_suffix(".e1000.log")
    fixture, pcap_enabled, trace_wait = read_fixture(log)
    require_network = require_network or not pcap_enabled or trace_wait
    use_model = require_model or require_transmit or require_network or model_path.exists()
    trace_rx_poll = require_rx_poll or any(line.startswith("PDO RX_POLL ") for line in lines)
    trace_rx_path = trace_rx_poll or require_rx_path or any(
        line.startswith(("PDO RX_PATH_COUNT ", "PDO RX_PATH ")) for line in lines)
    if not (required or use_model or trace_rx_path or capture.exists() or
            any(line.startswith("PDO WIRE_COUNT ") for line in lines)):
        return
    if fixture is None:
        raise ValueError("Missing fixture sidecar for the QEMU trace.")
    if ((expect_pcap is not None and expect_pcap != pcap_enabled) or
            (expect_wait is not None and expect_wait != trace_wait) or (not pcap_enabled and capture.exists())):
        raise ValueError("Fixture capture metadata disagrees with the capture mode.")
    frames = pcap_frames(capture) if pcap_enabled else None
    model, tx = (read_model_trace(model_path, require_network=require_network, pcap_enabled=pcap_enabled)
                 if use_model else (None, None))
    if require_transmit and not tx:
        raise ValueError("Missing e1000 model TDT events.")
    return {phase: describe_wire_phase(lines, phase,
                                       [row for row in fixture if row["phase"] == phase and row["slot"] is not None],
                                       frames, model, tx or None, trace_wait=trace_wait, trace_rx_path=trace_rx_path,
                                       trace_rx_poll=trace_rx_poll)
            for phase in ("nominal", "fault")}


def checked_tx_marks(marks, boundary, label):
    seen = [mark for mark in marks if mark >= 0]
    if (marks != seen + [-1] * (len(marks) - len(seen)) or
            seen != sorted(seen) or any(mark > boundary for mark in seen)):
        raise ValueError(f"{label} has invalid transmit timestamps.")
    return seen


def print_stage_durations(names, completed):
    if completed:
        medians = [median(stage) for stage in zip(*completed.values())]
        print("    medians_ns " + " ".join(f"{name}={value:g}" for name, value in zip(names, medians)))
    if 0 in completed:
        print("    first_slot_ns " + " ".join(f"{name}={value:g}" for name, value in zip(names, completed[0])))


def describe_rx_stages(rows, phase, slots, anchors, ns_per_tick):
    if [int(row["slot"]) for row in rows] != list(slots):
        raise ValueError(f"Incomplete or unordered {phase} e1000 receive trace.")
    begin, end = int(anchors[1]["before"]), int(anchors[2]["after"])
    fresh = {}
    matched = 0
    irq_before_send_return = 0
    points = ("irq", "descriptor", "handoff", "worker", "queue", "read")
    for slot, row in zip(slots, rows):
        stamps = tuple(int(row[point]) for point in points)
        send_return = int(row["send_return"])
        if int(slots[slot]["receive_ns"]) < 0:
            if any(stamps) or send_return:
                raise ValueError(f"Unexpected {phase} receive trace for unmatched slot {slot}.")
            continue
        if not (begin <= stamps[0] and stamps[-1] <= end and
                begin <= send_return <= stamps[-1] and list(stamps) == sorted(stamps)):
            raise ValueError(f"Missing or unordered {phase} receive timestamps for slot {slot}.")
        matched += 1
        if slots[slot]["fresh"] == "1":
            irq_before_send_return += stamps[0] < send_return
            fresh[slot] = [(right - left) * ns_per_tick for left, right in pairwise((send_return, *stamps))]
    print(f"  e1000 receive matched={matched} fresh={len(fresh)} irq_before_send_return={irq_before_send_return}")
    print_stage_durations(("send_return_to_irq", "irq_to_descriptor", "descriptor_to_handoff",
                           "handoff_to_worker", "worker_to_queue", "queue_to_read"), fresh)


def describe_tx_stages(lines, phase, slots, *, require_tsc=False, require_socket=False, require_rx=False):
    rows = phase_rows(lines, "TX", phase)
    clock = phase_rows(lines, "TX_CLOCK", phase)
    anchors = phase_rows(lines, "TX_ANCHOR", phase)
    socket_rows = phase_rows(lines, "TX_SOCKET", phase)
    rx_rows = phase_rows(lines, "RX", phase)
    if not (rows or clock or anchors or socket_rows or rx_rows or require_tsc or require_socket or require_rx):
        return
    if (len(clock) != 1 or len(slots) != 64 or
            [int(row["slot"]) for row in rows] != list(slots)):
        raise ValueError(f"Incomplete or unordered {phase} e1000 transmit trace.")

    tsc = "read_pair_min_ticks" in clock[0]
    if not tsc and (anchors or require_tsc):
        raise ValueError(f"Missing {phase} TSC trace.")
    if tsc:
        lower, upper = tsc_frequency_bounds(anchors, slots)
        ns_per_unit = 2 * NS_PER_SECOND / (lower + upper)
        read_pair = int(clock[0]["read_pair_min_ticks"])
        suffix = "ticks"
        calibration = f" tsc_hz={lower}..{upper}"
    else:
        ns_per_unit = 1
        read_pair = int(clock[0]["read_pair_min_ns"])
        suffix = "ns"
        calibration = ""
    if read_pair <= 0:
        raise ValueError(f"Invalid {phase} transmit clock read interval.")

    socket_trace = clock[0].get("socket_trace", "0")
    if socket_trace == "1":
        if not tsc or [int(row["slot"]) for row in socket_rows] != list(slots):
            raise ValueError(f"Incomplete or unordered {phase} packet-socket trace.")
    elif socket_trace != "0" or require_socket or socket_rows:
        raise ValueError(f"Missing or invalid {phase} packet-socket trace.")

    names = ("pre_driver", "driver_prepare", "tdt_write", "status_wait", "send_return")
    socket_names = ("before_alloc", "packet_alloc", "before_copy", "packet_copy", "to_driver")
    completed = {}
    socket_completed = {}
    sends = 0
    for slot, row in zip(slots, rows):
        send_ns = int(slots[slot]["send_ns"])
        sends += send_ns >= 0
        call = int(row["call_ticks"]) if tsc else send_ns
        if tsc and ((send_ns < 0 and call != -1) or
                    (send_ns >= 0 and (call <= 0 or call * NS_PER_SECOND > (send_ns + HPET_TICK_NS) * upper))):
            raise ValueError(f"{phase} slot {slot} TSC call interval falls outside the HPET send interval.")
        marks = [int(row[f"{key}_{suffix}"]) for key in ("driver", "tdt", "tdt_return", "desc_status")]
        seen = checked_tx_marks(marks, call, f"{phase} e1000 slot {slot}")
        if len(seen) == len(marks):
            completed[slot] = [(end - start) * ns_per_unit for start, end in pairwise([0, *seen, call])]
        if socket_trace == "1":
            driver = marks[0]
            socket_marks = [int(socket_rows[slot][f"{key}_ticks"])
                            for key in ("alloc_start", "alloc_end", "copy_start", "copy_end")]
            socket_seen = checked_tx_marks(socket_marks, driver if driver >= 0 else call,
                                           f"{phase} packet-socket slot {slot}")
            if driver >= 0:
                if len(socket_seen) != len(socket_marks):
                    raise ValueError(f"{phase} slot {slot} reached e1000 without all packet-socket checkpoints.")
                socket_completed[slot] = [(end - start) * ns_per_unit
                                          for start, end in pairwise([0, *socket_seen, driver])]

    print(f"  e1000 complete={len(completed)}/{sends} {('tsc' if tsc else 'hpet')}_read_pair_min_ns="
          f"{read_pair * ns_per_unit:g}{calibration}")
    print_stage_durations(names, completed)
    if socket_trace == "1":
        print(f"  packet_socket complete={len(socket_completed)}/{sends}")
        print_stage_durations(socket_names, socket_completed)
    rx_trace = clock[0].get("rx_trace", "0")
    if rx_trace == "1" and tsc:
        describe_rx_stages(rx_rows, phase, slots, anchors, ns_per_unit)
    elif rx_trace != "0" or rx_rows or require_rx:
        raise ValueError(f"Missing or invalid {phase} e1000 receive trace.")


def clock_bounds(slots, fixture):
    """Bound host QPC minus guest HPET using each completed request and reply."""
    limits = []
    for slot, wire in fixture.items():
        guest = slots[slot]
        receive_ns = int(guest["receive_ns"])
        if receive_ns < 0 or wire["send_ns"] is None or guest["bad_payload"] != "0":
            continue
        release = int(guest["release_cycles"]) * HPET_TICK_NS
        send = release + int(guest["start_error_ns"]) + int(guest["prepare_ns"])
        receive = send + int(guest["send_ns"]) + receive_ns
        # Guest send begins before host receive. Host send begins before guest receive.
        limits.append((wire["send_ns"] - receive, wire["received_ns"] - send))
    if not limits:
        return None, 0
    lower = max(lo for lo, _ in limits)
    upper = min(hi for _, hi in limits)
    return (lower, upper) if lower <= upper else None, len(limits)


def flat_intervals(samples, counter):
    previous = None
    for _, group in groupby(samples, key=lambda row: row[counter]):
        first, *rest = group
        last = rest[-1] if rest else first
        if previous is not None and (first[0] < previous[1] or first[counter] < previous[counter]):
            raise ValueError("Host samples are out of order or the thread counter went backwards.")
        if first[1] < last[0]:
            yield first[1], last[0]
        previous = last


def flat_overlap(counter, begin, end, bounds):
    coverage, intervals = counter
    if bounds is None or not coverage:
        return "unresolved"
    # Use the interval common to every allowed conversion to host time.
    window_begin, window_end = begin + bounds[1], end + bounds[0]
    if window_end <= window_begin:
        return "below alignment resolution"
    if window_end <= coverage[0] or window_begin >= coverage[1]:
        return "outside sampler coverage"
    overlap = max((min(end_ns, window_end) - max(begin_ns, window_begin)
                   for begin_ns, end_ns in intervals), default=0)
    return f"{max(overlap, 0) / 1e6:.3f}ms"


def describe_slot(slots, fixture, bounds, counters):
    # Slot 6 deliberately withholds its reply in the fault phase.
    unfinished = [(int(row["response_ns"]), slot, row) for slot, row in slots.items()
                  if row["action"] == "exchange" and row["receive_ns"] == "-1" and
                  fixture.get(slot, {}).get("action") != "drop"]
    if unfinished:
        duration, slot, row = max(unfinished)
        release = int(row["release_cycles"]) * HPET_TICK_NS
        finish = release + duration
        send_end = release + sum(int(row[key]) for key in ("start_error_ns", "prepare_ns", "send_ns"))
        wire = fixture.get(slot, {})
        sent = wire.get("sent_ns")
        if sent is None:
            reply = "no completed fixture reply"
        elif bounds is None:
            reply = "fixture replied; host/guest alignment unavailable"
        else:
            slack = finish + bounds[0] - sent
            reply = f"fixture send finished at least {slack / 1e6:.3f}ms before guest return" if slack >= 0 else (
                "fixture send completion overlaps or follows the guest return bounds")
        vcpu, peer = (flat_overlap(counter, send_end, finish, bounds) for counter in counters)
        print(f"    no matched reply slot={slot} response={duration / 1e6:.3f}ms; {reply}; "
              f"flat vCPU={vcpu} fixture={peer}")

    polled = [(int(row["poll_gap_ns"]), slot, row) for slot, row in slots.items()
              if int(row["poll_gap_ns"]) > 0]
    if polled:
        gap, slot, row = max(polled)
        start = int(row["release_cycles"]) * HPET_TICK_NS + int(row["start_error_ns"])
        vcpu, peer = (flat_overlap(counter, start - gap, start, bounds) for counter in counters)
        print(f"    largest release poll gap slot={slot} duration={gap / 1e6:.3f}ms; "
              f"flat vCPU={vcpu} fixture={peer}")


def describe_replies(slots, fixture):
    if not slots:
        return
    fresh = [int(row["receive_ns"]) for row in slots.values() if row["fresh"] == "1"]
    detail = ""
    if fresh:
        if min(fresh) < 0:
            raise ValueError("Fresh sample is missing its receive timestamp.")
        detail += f" post_send_median_ns={median(fresh):g} post_send_max_ns={max(fresh)}"
    turnaround = [row["sent_ns"] - row["received_ns"] for row in fixture.values() if row.get("sent_ns") is not None]
    if turnaround:
        if min(turnaround) < 0:
            raise ValueError("Fixture returned a reply before receiving the request.")
        detail += f" fixture_replies={len(turnaround)} fixture_turnaround_median_ns={median(turnaround):g}"
    print(f"  replies fresh={len(fresh)}/{len(slots)}{detail}")


def describe_recovery(lines, phase, wire, bounds, counters):
    for entry in phase_rows(lines, "RECOVERY", phase):
        index = int(entry["index"])
        requests = [row for row in wire if row["slot"] is None and (row["command"], row["register"], row["index"]) ==
                    (FPRD, ALSTAT, index)]
        replies = [row["sent_ns"] for row in requests if row["sent_ns"] is not None]
        ignored = sum(row["action"] == "duplicate" for row in requests)
        print(f"    initial AL-status index={index} guest_attempts={entry['attempts']} "
              f"host_requests={len(requests)} replies={len(replies)} ignored_duplicates={ignored} wkc={entry['wkc']}")
        if int(entry["wkc"]) < 0 and int(entry["attempts"]) > 0:
            start = int(entry["first_send_cycles"]) * HPET_TICK_NS
            finish = int(entry["finish_cycles"]) * HPET_TICK_NS
            vcpu, peer = (flat_overlap(counter, start, finish, bounds) for counter in counters)
            detail = f"flat vCPU={vcpu} fixture={peer}"
            if bounds and replies:
                slack = finish + bounds[0] - replies[0]
                detail += f"; earliest guest return minus first send completion={slack / 1e6:.3f}ms"
            print(f"    AL-status window={((finish-start) / 1e6):.3f}ms; {detail}")


def analyze(log):
    lines = log.read_text(encoding="utf-8").splitlines()
    host = read_sidecar(log, ".threads.json", {})
    samples = host.get("samples", [])
    wire, _, _ = read_fixture(log)
    wire = wire or []
    coverage = (samples[0][1], samples[-1][0]) if len(samples) >= 2 else None
    counters = [(coverage, list(flat_intervals(samples, index))) for index in (2, 3)]
    capture = "valid" if "OPENRT64 SOEM TIMING CAPTURED" in lines else "incomplete"
    sampler_gap = max((b[0] - a[0] for a, b in pairwise(samples)), default=0)
    print(f"{log.name} guest_capture={capture} thread_samples={len(samples)} fixture_frames={len(wire)} "
          f"max_sample_gap={sampler_gap / 1e6:.3f}ms")
    phases = {}
    for phase in ("nominal", "fault"):
        slots = slots_for(lines, phase)
        if not slots and not phase_rows(lines, "RECOVERY", phase):
            continue
        phase_wire = [row for row in wire if row["phase"] == phase]
        fixture = {row["slot"]: row for row in phase_wire if row["slot"] in slots}
        phases[phase] = (slots, phase_wire, fixture)
    phase_bounds = {phase: clock_bounds(slots, fixture) for phase, (slots, _, fixture) in phases.items()}
    for phase, (slots, phase_wire, fixture) in phases.items():
        bounds, anchors = phase_bounds[phase]
        source = phase
        if not anchors:
            other = "fault" if phase == "nominal" else "nominal"
            bounds, _ = phase_bounds.get(other, (None, 0))
            source = other
        width = f"{(bounds[1]-bounds[0]) / 1e6:.3f}ms" if bounds else "unresolved"
        print(f"  {phase} anchors={anchors} offset_width={width} alignment={source if bounds else 'unresolved'}")
        describe_tx_stages(lines, phase, slots)
        describe_replies(slots, fixture)
        describe_slot(slots, fixture, bounds, counters)
        describe_recovery(lines, phase, phase_wire, bounds, counters)
    audit_wire(log, lines)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("logs", type=Path, nargs="+", help="guest serial logs with optional host sidecars")
    for logfile in parser.parse_args().logs:
        try:
            analyze(logfile)
        except (OSError, ValueError, KeyError) as error:
            parser.exit(1, f"{logfile}: {error}\n")
