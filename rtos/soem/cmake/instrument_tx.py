"""Generate lab variants of the pinned Zephyr transmit sources."""
# SPDX-License-Identifier: MIT

import argparse
from pathlib import Path
import sys


ALLOCATE = '\tpkt = context_alloc_pkt(context, family, len, PKT_WAIT_TIME);\n'
PACKET_BRANCH = '\t} else if (IS_ENABLED(CONFIG_NET_SOCKETS_PACKET) && family == NET_AF_PACKET) {\n'
COPY = '\t\tret = context_write_data(pkt, buf, len, msghdr);\n'

INSERT_AFTER = {
    "eth_e1000.c": (
        ('#include "eth_e1000_priv.h"\n', '#include "e1000_tx_trace.h"\n'),
        ('static int e1000_send(const struct device *ddev, struct net_pkt *pkt)\n{\n',
         '\topenrt64_tx_mark(OPENRT64_TX_DRIVER_ENTRY);\n'),
        ('\tdev->next_tx_desc = (dev->next_tx_desc + 1) % CONFIG_ETH_E1000_TX_QUEUE_SIZE;\n',
         '\topenrt64_tx_mark(OPENRT64_TX_TDT_WRITE);\n'),
        ('\tiow32(dev, TDT, dev->next_tx_desc);\n',
         '\topenrt64_tx_mark(OPENRT64_TX_TDT_RETURN);\n'),
        ('\twhile (!(dev->tx[old_tx_desc].sta)) {\n\t\tk_yield();\n\t}\n',
         '\topenrt64_tx_mark(OPENRT64_TX_DESC_STATUS);\n'),
    ),
    "net_context.c": (
        ('#include "net_private.h"\n', '#include "e1000_tx_trace.h"\n'),
        (ALLOCATE, '\topenrt64_tx_mark(OPENRT64_TX_ALLOC_END);\n'),
        (PACKET_BRANCH + COPY, '\t\topenrt64_tx_mark(OPENRT64_TX_COPY_END);\n'),
    ),
}

WITH_ENTRY_MARK = {
    ALLOCATE: '\topenrt64_tx_mark(OPENRT64_TX_ALLOC_START);\n' + ALLOCATE,
    PACKET_BRANCH + COPY: PACKET_BRANCH + '\t\topenrt64_tx_mark(OPENRT64_TX_COPY_START);\n' + COPY,
}


def replace_once(source, anchor, replacement, filename):
    if source.count(anchor) != 1:
        raise ValueError(f"Expected one {filename} transmit anchor: {anchor.strip()!r}")
    return source.replace(anchor, replacement, 1)


def instrument(filename, source, *, socket_trace=False, no_wait=False):
    if filename == "eth_e1000.c" or socket_trace:
        for anchor, addition in INSERT_AFTER[filename]:
            source = replace_once(source, anchor, WITH_ENTRY_MARK.get(anchor, anchor) + addition, filename)
    if no_wait:
        source = replace_once(
            source, ALLOCATE,
            '\tconst bool raw_packet_no_wait = IS_ENABLED(CONFIG_NET_SOCKETS_PACKET) &&\n'
            '\t\tfamily == NET_AF_PACKET && net_context_get_type(context) == NET_SOCK_RAW &&\n'
            '\t\tK_TIMEOUT_EQ(timeout, K_NO_WAIT);\n'
            '\tpkt = context_alloc_pkt(context, family, len, raw_packet_no_wait ? K_NO_WAIT : PKT_WAIT_TIME);\n',
            filename,
        )
    return source


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("original", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--socket-trace", action="store_true")
    parser.add_argument("--no-wait", action="store_true")
    args = parser.parse_args()
    original, output = args.original, args.output
    try:
        source = instrument(original.name, original.read_text(encoding="utf-8"),
                            socket_trace=args.socket_trace, no_wait=args.no_wait)
    except ValueError as error:
        sys.exit(str(error))
    if not output.exists() or output.read_text(encoding="utf-8") != source:
        output.write_text(source, encoding="utf-8")
