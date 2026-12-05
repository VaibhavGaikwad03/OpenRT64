"""Audit SOEM guest timing and align Windows host traces within packet timing bounds."""
# SPDX-License-Identifier: MIT

import argparse
from itertools import groupby, pairwise
import json
from pathlib import Path
from statistics import median

from ethercat_slave import ALSTAT, FPRD


# The pinned QEMU HPET ticks every 10 ns.
HPET_TICK_NS = 10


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


def describe_tx_stages(lines, phase, slots):
    rows = phase_rows(lines, "TX", phase)
    clock = phase_rows(lines, "TX_CLOCK", phase)
    if not rows and not clock:
        return
    if (len(clock) != 1 or int(clock[0]["read_pair_min_ns"]) <= 0 or len(slots) != 64 or
            [int(row["slot"]) for row in rows] != list(slots)):
        raise ValueError(f"Incomplete or unordered {phase} e1000 transmit trace.")

    names = ("pre_driver", "driver_prepare", "tdt_write", "status_wait", "send_return")
    completed = {}
    sends = 0
    for slot, row in zip(slots, rows):
        send_ns = int(slots[slot]["send_ns"])
        sends += send_ns >= 0
        marks = [int(row[key]) for key in ("driver_ns", "tdt_ns", "tdt_return_ns", "desc_status_ns")]
        seen = [mark for mark in marks if mark >= 0]
        if (marks != seen + [-1] * (len(marks) - len(seen)) or
                seen != sorted(seen) or any(mark > send_ns for mark in seen)):
            raise ValueError(f"{phase} slot {slot} has invalid e1000 transmit timestamps.")
        if len(seen) == len(marks):
            completed[slot] = [end - start for start, end in pairwise([0, *seen, send_ns])]

    print(f"  e1000 complete={len(completed)}/{sends} hpet_read_pair_min_ns={clock[0]['read_pair_min_ns']}")
    if completed:
        medians = [median(stage) for stage in zip(*completed.values())]
        print("    medians_ns " + " ".join(f"{name}={value:g}" for name, value in zip(names, medians)))
    if 0 in completed:
        print("    first_slot_ns " + " ".join(f"{name}={value}" for name, value in zip(names, completed[0])))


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
    wire = read_sidecar(log, ".fixture.json", [])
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
        describe_slot(slots, fixture, bounds, counters)
        describe_recovery(lines, phase, phase_wire, bounds, counters)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("logs", type=Path, nargs="+", help="guest serial logs with optional host sidecars")
    for logfile in parser.parse_args().logs:
        try:
            analyze(logfile)
        except (OSError, ValueError, KeyError) as error:
            parser.exit(1, f"{logfile}: {error}\n")
