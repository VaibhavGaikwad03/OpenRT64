"""Generate the lab's instrumented copy of the pinned Zephyr e1000 driver."""
# SPDX-License-Identifier: MIT

from pathlib import Path
import sys


def instrument(source):
    markers = (
        ('#include "eth_e1000_priv.h"\n', '#include "e1000_tx_trace.h"\n'),
        ('static int e1000_send(const struct device *ddev, struct net_pkt *pkt)\n{\n',
         '\topenrt64_e1000_tx_mark(OPENRT64_TX_DRIVER_ENTRY);\n'),
        ('\tdev->next_tx_desc = (dev->next_tx_desc + 1) % CONFIG_ETH_E1000_TX_QUEUE_SIZE;\n',
         '\topenrt64_e1000_tx_mark(OPENRT64_TX_TDT_WRITE);\n'),
        ('\tiow32(dev, TDT, dev->next_tx_desc);\n',
         '\topenrt64_e1000_tx_mark(OPENRT64_TX_TDT_RETURN);\n'),
        ('\twhile (!(dev->tx[old_tx_desc].sta)) {\n\t\tk_yield();\n\t}\n',
         '\topenrt64_e1000_tx_mark(OPENRT64_TX_DESC_STATUS);\n'),
    )
    for anchor, addition in markers:
        if source.count(anchor) != 1:
            raise ValueError(f"Expected one Zephyr e1000 trace anchor: {anchor.strip()!r}")
        source = source.replace(anchor, anchor + addition, 1)
    return source


if __name__ == "__main__":
    original, output = map(Path, sys.argv[1:])
    try:
        source = instrument(original.read_text(encoding="utf-8"))
    except ValueError as error:
        sys.exit(str(error))
    if not output.exists() or output.read_text(encoding="utf-8") != source:
        output.write_text(source, encoding="utf-8")
