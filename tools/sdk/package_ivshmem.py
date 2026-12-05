"""Build and verify a read-only transfer ISO for the Windows IVSHMEM guest test."""
# SPDX-License-Identifier: MIT

import argparse
import hashlib
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile

import pycdlib


TOOLS = Path(__file__).resolve().parent
DRIVER_FILES = ("ivshmem.cat", "ivshmem.inf", "ivshmem.sys")


def make_iso(files):
    image = io.BytesIO()
    iso = pycdlib.PyCdlib()
    iso.new(vol_ident="OPENRT64_IVSHMEM", joliet=3)
    try:
        for name, short_name, contents in files:
            iso.add_fp(io.BytesIO(contents), len(contents), f"/{short_name};1", joliet_path=f"/{name}")
        iso.write_fp(image)
    finally:
        iso.close()

    image.seek(0)
    iso.open_fp(image)
    try:
        for name, short_name, contents in files:
            for path in ({"joliet_path": f"/{name}"}, {"iso_path": f"/{short_name};1"}):
                extracted = io.BytesIO()
                iso.get_file_from_iso_fp(extracted, **path)
                if extracted.getvalue() != contents:
                    raise RuntimeError(f"ISO content verification failed for {name} ({path}).")
    finally:
        iso.close()
    return image.getvalue()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("driver_directory", type=Path)
    parser.add_argument("output", type=Path, help="path to a new transfer ISO")
    parser.add_argument("--peer", type=Path, default=TOOLS.parents[1] / "build/sdk/ivshmem-peer.exe")
    parser.add_argument("--signtool", default="signtool.exe", help="SignTool executable or SDK path")
    args = parser.parse_args()
    if args.output.exists():
        parser.error(f"The output already exists: {args.output}")

    driver = [(name, name.upper(), (args.driver_directory / name).read_bytes()) for name in DRIVER_FILES]
    files = [*driver, ("ivshmem-peer.exe", "PEER.EXE", args.peer.read_bytes()),
             ("qualify_ivshmem.ps1", "QUALIFY.PS1", (TOOLS / "qualify_ivshmem.ps1").read_bytes())]
    # SignTool checks the same bytes that will be written to the image.
    with tempfile.TemporaryDirectory() as scratch:
        for name, _, contents in driver:
            (Path(scratch) / name).write_bytes(contents)
        # Windows PowerShell must use its own modules when called from PowerShell 7.
        env = os.environ.copy()
        env.pop("PSMODULEPATH", None)
        subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-File",
                        TOOLS / "verify_ivshmem.ps1", "-DriverDirectory", scratch,
                        "-SignTool", args.signtool], check=True, env=env)

    image = make_iso(files)
    with args.output.open("xb") as output:
        output.write(image)
    for name, _, contents in files:
        print(f"{name} SHA256={hashlib.sha256(contents).hexdigest()}")
    print(f"Transfer ISO PASS {args.output.resolve()} SHA256={hashlib.sha256(image).hexdigest()}")


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, subprocess.CalledProcessError, pycdlib.pycdlibexception.PyCdlibException) as error:
        sys.exit(str(error))
