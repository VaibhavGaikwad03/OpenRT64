"""Verify C SDK frame ordering between two Windows processes with a named mapping."""
# SPDX-License-Identifier: MIT

import argparse
import ctypes
import mmap
from pathlib import Path
import struct
import subprocess
import sys
import time
import uuid


ROOT = Path(__file__).resolve().parents[2]
BUILD = ROOT / "build" / "sdk"
DLL = BUILD / "openrt64-sdk.dll"
CAPACITY = 8
COUNT = 10000
FRAME = struct.Struct("<4sBBHII")


def load_sdk():
    library = ctypes.CDLL(str(DLL))
    library.openrt64_ring_init.argtypes = [ctypes.c_void_p]
    library.openrt64_ring_init.restype = None
    for function in (library.openrt64_ring_push, library.openrt64_ring_pop):
        function.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        function.restype = ctypes.c_int
    return library


def payload(index):
    return FRAME.pack(b"OR64", 1, 2, 0, index, index ^ 0x88776655)


def retry(function, ring, frame, busy_code, deadline):
    while True:
        result = function(ring, frame)
        if result == 0:
            return
        if result != busy_code or time.monotonic() > deadline:
            raise RuntimeError(f"Shared ring operation failed with result {result}.")
        time.sleep(0.0001)


def consume(tag):
    library = load_sdk()
    with mmap.mmap(-1, 256, tagname=tag) as view:
        ring = ctypes.addressof(ctypes.c_char.from_buffer(view))
        out = ctypes.create_string_buffer(FRAME.size)
        deadline = time.monotonic() + 15
        for index in range(COUNT):
            retry(library.openrt64_ring_pop, ring, out, 2, deadline)
            if out.raw != payload(index):
                raise RuntimeError(f"Value out of order or corrupted at message {index}.")


def verify():
    BUILD.mkdir(exist_ok=True, parents=True)
    sdk = ROOT / "sdk"
    import_lib = BUILD / "libopenrt64-sdk.dll.a"
    subprocess.run(["gcc.exe", "-std=c17", "-O2", "-Wall", "-Wextra", "-Werror", "-shared",
                    "-I", sdk / "include", sdk / "src" / "wire.c", sdk / "src" / "ring.c",
                    f"-Wl,--out-implib,{import_lib}", "-o", DLL], check=True)
    cpp_test = BUILD / "cpp-smoke.exe"
    subprocess.run(["g++.exe", "-std=c++17", "-Wall", "-Wextra", "-Werror", "-I", sdk / "include",
                    Path(__file__).with_name("smoke.cpp"), import_lib, "-o", cpp_test], check=True)
    subprocess.run([cpp_test], check=True)
    print("Windows C++17 SDK compile, link and round trip PASS.", flush=True)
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
                    retry(library.openrt64_ring_push, ring, payload(index), 1, deadline)
                if process.wait(timeout=15) != 0:
                    raise RuntimeError("The Windows consumer failed.")
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()
        out = ctypes.create_string_buffer(FRAME.size)
        if library.openrt64_ring_pop(ring, out) != 2:
            raise RuntimeError("The Windows consumer left frames unread.")

    print(f"Windows shared ring PASS, {COUNT} ordered frames and full/empty handling.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--child", help=argparse.SUPPRESS)
    args = parser.parse_args()
    try:
        consume(args.child) if args.child else verify()
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        sys.exit(str(error))
