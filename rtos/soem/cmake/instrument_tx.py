"""Generate copies of the pinned Zephyr transmit sources with timing probes."""
# SPDX-License-Identifier: MIT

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


def instrument(filename, source):
    for anchor, addition in INSERT_AFTER[filename]:
        if source.count(anchor) != 1:
            raise ValueError(f"Expected one {filename} trace anchor: {anchor.strip()!r}")
        source = source.replace(anchor, WITH_ENTRY_MARK.get(anchor, anchor) + addition, 1)
    return source


if __name__ == "__main__":
    original, output = map(Path, sys.argv[1:])
    try:
        source = instrument(original.name, original.read_text(encoding="utf-8"))
    except ValueError as error:
        sys.exit(str(error))
    if not output.exists() or output.read_text(encoding="utf-8") != source:
        output.write_text(source, encoding="utf-8")
