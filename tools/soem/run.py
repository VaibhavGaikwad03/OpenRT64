"""Test the upstream SOEM Linux port on an isolated virtual Ethernet pair."""
# SPDX-License-Identifier: MIT

import argparse
from pathlib import Path
import socket
import subprocess
import sys


def ip(*args):
    subprocess.run(["ip", *args], check=True)


def find_request(peer):
    while True:
        frame = peer.recv(1518)
        if (len(frame) >= 30 and frame[:6] == b"\xff" * 6 and
                frame[12:17] == bytes.fromhex("88a40e1007") and
                frame[20:26] == bytes.fromhex("300102000000") and
                frame[28:30] == b"\x00\x00"):
            return frame


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("probe", type=Path, help="path to the compiled soem-probe")
    args = parser.parse_args()
    if {name for _, name in socket.if_nameindex()} != {"lo"}:
        parser.error("Use a fresh network namespace (unshare -n) for this fixture.")
    ip("link", "add", "or64master", "type", "veth", "peer", "name", "or64fixture")
    try:
        ip("link", "set", "or64master", "up")
        ip("link", "set", "or64fixture", "up")
        with socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(0x88A4)) as peer:
            peer.bind(("or64fixture", 0x88A4))
            peer.settimeout(2)
            with subprocess.Popen([args.probe.resolve(), "or64master"]) as process:
                try:
                    first = find_request(peer)
                    reply = first[:26] + b"\x02\x00\x01\x00" + first[30:]
                    peer.sendall(reply.ljust(60, b"\0"))
                    second = find_request(peer)
                    if first[17] == second[17]:
                        raise RuntimeError("SOEM did not start a separate read for the timeout case.")
                    # Withhold the reply to this read and any of its retries.
                    return process.wait(timeout=3)
                finally:
                    if process.poll() is None:
                        process.kill()
                        process.wait()
    finally:
        ip("link", "delete", "or64master")


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        sys.exit(str(error))
