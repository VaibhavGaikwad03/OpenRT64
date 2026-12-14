"""Recompute the Zephyr periodic lab results from an existing serial log."""
# SPDX-License-Identifier: MIT

import argparse
from dataclasses import dataclass
from pathlib import Path
import re
import sys


PROFILE = re.compile(r"OPENRT64 period_us=(\d+) ticks_per_second=(\d+) slots_per_test=(\d+)")
TRACE = re.compile(
    r"TRACE (nominal|overrun) slot=(\d+) release=(\d+) "
    r"(?:start=(\d+) finish=(\d+) (complete|late)|observed=(\d+) skipped)"
)
COUNTS = re.compile(r"COUNTS (nominal|overrun) completed=(\d+) late=(\d+) skipped=(\d+) early=(\d+)")
OVERRUN_SLOT = 4


@dataclass(frozen=True)
class Phase:
    name: str
    completed: int
    late: tuple[int, ...]
    skipped: tuple[int, ...]
    early: tuple[int, ...]
    max_abs_start_error_ticks: int | None
    max_response_ticks: int | None

    @property
    def passed(self):
        if self.name == "nominal":
            return not (self.late or self.skipped or self.early)
        return (not self.early and self.late == (OVERRUN_SLOT,) and
                self.skipped == (OVERRUN_SLOT + 1, OVERRUN_SLOT + 2))


@dataclass(frozen=True)
class PeriodicAudit:
    period_us: int
    ticks_per_second: int
    slots: int
    phases: tuple[Phase, Phase]

    @property
    def passed(self):
        return all(phase.passed for phase in self.phases)


def read_record(records, pattern, expected):
    record = next(records, None)
    if record is None:
        raise ValueError(f"Missing {expected} at end of capture.")
    line_no, line = record
    match = pattern.fullmatch(line)
    if match is None:
        raise ValueError(f"Line {line_no} does not contain the expected {expected}.")
    return line_no, match.groups()


def read_phase(records, name, slots, period_ticks, previous):
    late, skipped, early = [], [], []
    start_errors, responses = [], []
    completed = 0
    for index in range(slots):
        line_no, fields = read_record(records, TRACE, f"{name} slot {index}")
        phase, slot, release, start, finish, declared, observed = fields
        release = int(release)
        if index == 0:
            epoch = release
        if phase != name or int(slot) != index or release != epoch + index * period_ticks:
            raise ValueError(f"Line {line_no} has an unexpected phase, slot or release tick.")

        deadline = release + period_ticks
        if observed is not None:
            observation = int(observed)
            if observation < max(previous, deadline):
                raise ValueError(f"Line {line_no} reports a skip before its deadline or previous observation.")
            skipped.append(index)
            previous = observation
            continue

        start, finish = int(start), int(finish)
        if start < previous or start >= deadline or finish < start:
            raise ValueError(f"Line {line_no} has an inconsistent start, finish or deadline.")
        missed = finish > deadline
        if declared != ("late" if missed else "complete"):
            raise ValueError(f"Line {line_no} reports the wrong deadline result.")
        if missed:
            late.append(index)
        else:
            completed += 1
        if start < release:
            early.append(index)
        start_errors.append(abs(start - release))
        responses.append(finish - release)
        previous = finish

    line_no, fields = read_record(records, COUNTS, f"{name} counts")
    if fields[0] != name or tuple(map(int, fields[1:])) != (completed, len(late), len(skipped), len(early)):
        raise ValueError(f"Line {line_no} disagrees with the computed {name} counts.")
    return Phase(name, completed, tuple(late), tuple(skipped), tuple(early),
                 max(start_errors, default=None), max(responses, default=None)), previous


def audit_periodic(lines, expected_period_us=None):
    records = ((line_no, line) for line_no, raw in enumerate(lines, 1)
               if (line := raw.strip()).startswith(("OPENRT64 period_us", "TRACE ", "COUNTS ")))
    _, profile = read_record(records, PROFILE, "periodic profile")
    period_us, ticks_per_second, slots = map(int, profile)
    period_ticks, remainder = divmod(period_us * ticks_per_second, 1_000_000)
    if remainder or period_ticks == 0 or slots <= OVERRUN_SLOT + 2:
        raise ValueError("The periodic profile has an invalid tick grid or slot count.")
    if expected_period_us is not None and period_us != expected_period_us:
        raise ValueError(f"Expected a {expected_period_us} us profile, captured {period_us} us.")

    nominal, previous = read_phase(records, "nominal", slots, period_ticks, 0)
    overrun, _ = read_phase(records, "overrun", slots, period_ticks, previous)
    extra = next(records, None)
    if extra is not None:
        raise ValueError(f"Line {extra[0]} contains an extra periodic record.")
    return PeriodicAudit(period_us, ticks_per_second, slots, (nominal, overrun))


def describe_periodic(audit):
    yield (f"Periodic audit period_us={audit.period_us} tick_us={1_000_000 / audit.ticks_per_second:.6g} "
           f"slots_per_phase={audit.slots}")
    for phase in audit.phases:
        status = "PASS" if phase.passed else "FAIL"
        yield (f"  {phase.name} {status} completed={phase.completed} late_slots={list(phase.late)} "
               f"skipped_slots={list(phase.skipped)} early_slots={list(phase.early)} "
               f"max_abs_start_error_ticks={phase.max_abs_start_error_ticks} "
               f"max_response_ticks={phase.max_response_ticks}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("logs", type=Path, nargs="+", help="serial log files containing one periodic boot each")
    args = parser.parse_args()
    exit_code = 0
    for log in args.logs:
        try:
            with log.open(encoding="utf-8", errors="replace") as lines:
                audit = audit_periodic(lines)
        except (OSError, ValueError) as error:
            print(f"{log} invalid periodic capture. {error}", file=sys.stderr, flush=True)
            exit_code = 2
            continue
        print(log, *describe_periodic(audit), sep="\n", flush=True)
        if not audit.passed:
            exit_code = max(exit_code, 1)
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
