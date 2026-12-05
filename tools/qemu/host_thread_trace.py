"""Sample CPU progress of the Windows QEMU vCPU and EtherCAT fixture threads."""
# SPDX-License-Identifier: MIT

import ctypes
from ctypes import wintypes
import json
from pathlib import Path
import sys
import time


class ThreadEntry(ctypes.Structure):
    _fields_ = [
        ("size", wintypes.DWORD),
        ("usage", wintypes.DWORD),
        ("tid", wintypes.DWORD),
        ("pid", wintypes.DWORD),
        ("base_priority", wintypes.LONG),
        ("delta_priority", wintypes.LONG),
        ("flags", wintypes.DWORD),
    ]


def api(name, result, *args):
    function = getattr(kernel32, name)
    function.restype = result
    function.argtypes = args
    return function


kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
snapshot_threads = api("CreateToolhelp32Snapshot", wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD)
thread_first = api("Thread32First", wintypes.BOOL, wintypes.HANDLE, ctypes.POINTER(ThreadEntry))
thread_next = api("Thread32Next", wintypes.BOOL, wintypes.HANDLE, ctypes.POINTER(ThreadEntry))
open_thread = api("OpenThread", wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
describe_thread = api("GetThreadDescription", ctypes.c_long, wintypes.HANDLE,
                      ctypes.POINTER(wintypes.LPWSTR))
local_free = api("LocalFree", wintypes.HANDLE, wintypes.HANDLE)
close_handle = api("CloseHandle", wintypes.BOOL, wintypes.HANDLE)
open_process = api("OpenProcess", wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
wait_object = api("WaitForSingleObject", wintypes.DWORD, wintypes.HANDLE, wintypes.DWORD)
read_cycles = api("QueryThreadCycleTime", wintypes.BOOL, wintypes.HANDLE,
                  ctypes.POINTER(ctypes.c_uint64))
current_thread = api("GetCurrentThread", wintypes.HANDLE)
set_priority = api("SetThreadPriority", wintypes.BOOL, wintypes.HANDLE, ctypes.c_int)

THREAD_QUERY_LIMITED_INFORMATION = 0x0800
TH32CS_SNAPTHREAD = 0x0004
SYNCHRONIZE = 0x00100000
WAIT_TIMEOUT = 258
THREAD_PRIORITY_ABOVE_NORMAL = 1
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value


def find_vcpu(pid, expected_name):
    snapshot = snapshot_threads(TH32CS_SNAPTHREAD, 0)
    if snapshot == INVALID_HANDLE_VALUE:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        entry = ThreadEntry(size=ctypes.sizeof(ThreadEntry))
        present = thread_first(snapshot, ctypes.byref(entry))
        while present:
            if entry.pid == pid:
                handle = open_thread(THREAD_QUERY_LIMITED_INFORMATION, False, entry.tid)
                if handle:
                    description = wintypes.LPWSTR()
                    try:
                        if (describe_thread(handle, ctypes.byref(description)) >= 0 and
                                description.value == expected_name):
                            return entry.tid
                    finally:
                        if description:
                            local_free(ctypes.cast(description, wintypes.HANDLE))
                        close_handle(handle)
            entry.size = ctypes.sizeof(ThreadEntry)
            present = thread_next(snapshot, ctypes.byref(entry))
    finally:
        close_handle(snapshot)
    return None


def capture(pid, fixture_tid, path, accelerator="tcg"):
    vcpu_name = {"tcg": "ALL CPUs/TCG", "whpx": "CPU 0/WHPX"}[accelerator]
    # Keep the short periodic sample runnable under the lab workload.
    if not set_priority(current_thread(), THREAD_PRIORITY_ABOVE_NORMAL):
        raise ctypes.WinError(ctypes.get_last_error())
    process = open_process(SYNCHRONIZE, False, pid)
    if not process:
        raise ctypes.WinError(ctypes.get_last_error())
    handles = []
    rows = []
    try:
        deadline = time.monotonic() + 1
        vcpu_tid = find_vcpu(pid, vcpu_name)
        while vcpu_tid is None and time.monotonic() < deadline:
            time.sleep(0.02)
            vcpu_tid = find_vcpu(pid, vcpu_name)
        if vcpu_tid is None:
            raise RuntimeError(f"Could not find the QEMU vCPU thread '{vcpu_name}' in PID {pid}.")
        for tid in (vcpu_tid, fixture_tid):
            handle = open_thread(THREAD_QUERY_LIMITED_INFORMATION, False, tid)
            if not handle:
                raise ctypes.WinError(ctypes.get_last_error())
            handles.append(handle)
        vcpu_value, fixture_value = ctypes.c_uint64(), ctypes.c_uint64()
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and wait_object(process, 0) == WAIT_TIMEOUT:
            before = time.perf_counter_ns()
            if not (read_cycles(handles[0], ctypes.byref(vcpu_value)) and
                    read_cycles(handles[1], ctypes.byref(fixture_value))):
                raise ctypes.WinError(ctypes.get_last_error())
            rows.append((before, time.perf_counter_ns(), vcpu_value.value, fixture_value.value))
            time.sleep(0.001)
        if len(rows) < 2:
            raise RuntimeError("CPU sampler did not collect two valid samples.")
    finally:
        for handle in handles:
            close_handle(handle)
        close_handle(process)
    path.write_text(json.dumps({
        "qemu_pid": pid, "vcpu_tid": vcpu_tid, "fixture_tid": fixture_tid,
        "accelerator": accelerator, "vcpu_name": vcpu_name,
        "sampler_priority": "above_normal", "samples": rows,
    }), encoding="utf-8")


if __name__ == "__main__":
    try:
        capture(int(sys.argv[1]), int(sys.argv[2]), Path(sys.argv[3]), *sys.argv[4:])
    except (OSError, RuntimeError) as error:
        sys.exit(str(error))
