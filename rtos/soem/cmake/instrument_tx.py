"""Generate lab variants of the pinned Zephyr Ethernet sources."""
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

RX_REPLACEMENTS = {
    "eth_e1000.c": (
        ('#include "eth_e1000_priv.h"\n', '#include "eth_e1000_priv.h"\n#include "e1000_rx_trace.h"\n'),
        ('static struct net_pkt *e1000_rx(struct e1000_dev *dev)\n',
         'static struct net_pkt *e1000_rx(struct e1000_dev *dev, uint64_t irq_stamp)\n'),
        ('\tbuf = INT_TO_POINTER((uint32_t)dev->rx[dev->next_rx_desc].addr);\n',
         '\tconst uint64_t descriptor_stamp = irq_stamp ? openrt64_tx_tsc() : 0;\n'
         '\tbuf = INT_TO_POINTER((uint32_t)dev->rx[dev->next_rx_desc].addr);\n'),
        ('\t} else {\n\t\tgoto out;\n\t}\n\nerr:\n',
         '\t} else {\n\t\topenrt64_rx_record_descriptor(pkt, irq_stamp, descriptor_stamp);\n'
         '\t\tgoto out;\n\t}\n\nerr:\n'),
        ('static void e1000_isr(const struct device *ddev)\n{\n',
         'static void e1000_isr(const struct device *ddev)\n{\n'
         '\tconst uint64_t irq_stamp = openrt64_rx_irq_stamp();\n'),
        ('\t\twhile ((pkt = e1000_rx(dev))) {\n',
         '\t\twhile ((pkt = e1000_rx(dev, irq_stamp))) {\n'
         '\t\t\topenrt64_rx_mark(pkt, OPENRT64_RX_HANDOFF);\n'),
    ),
    "net_core.c": (
        ('#include "net_private.h"\n', '#include "net_private.h"\n#include "e1000_rx_trace.h"\n'),
        ('\tnet_rx(net_pkt_iface(pkt), pkt);\n',
         '\topenrt64_rx_mark(pkt, OPENRT64_RX_WORKER);\n\tnet_rx(net_pkt_iface(pkt), pkt);\n'),
    ),
    "sockets_packet.c": (
        ('#include "sockets_internal.h"\n', '#include "sockets_internal.h"\n#include "e1000_rx_trace.h"\n'),
        ('\tk_fifo_put(&ctx->recv_q, pkt);\n',
         '\topenrt64_rx_mark(pkt, OPENRT64_RX_SOCKET_QUEUE);\n\tk_fifo_put(&ctx->recv_q, pkt);\n'),
        ('\tif (!(flags & ZSOCK_MSG_PEEK)) {\n\t\tnet_pkt_unref(pkt);\n',
         '\tif (!(flags & ZSOCK_MSG_PEEK)) {\n\t\topenrt64_rx_copy_stamps(pkt, buf);\n'
         '\t\tnet_pkt_unref(pkt);\n'),
    ),
}

WIRE_DESCRIPTOR = (
    '\tif (descriptor_stamp) {\n'
    '\t\topenrt64_wire_descriptor(buf, len, irq_stamp, descriptor_stamp);\n'
    '\t}\n'
)

RX_PATH_REPLACEMENTS = {
    "eth_e1000.c": (
        (WIRE_DESCRIPTOR, '\tconst unsigned int wire_token = descriptor_stamp ?\n'
         '\t\topenrt64_wire_descriptor(buf, len, irq_stamp, descriptor_stamp) : 0;\n'),
        ('\tif (!pkt) {\n\t\tLOG_ERR("Out of buffers");',
         '\tif (!pkt) {\n'
         '\t\topenrt64_rx_driver_drop(wire_token, descriptor_stamp, OPENRT64_RX_DRIVER_ALLOC);\n'
         '\t\tLOG_ERR("Out of buffers");'),
        ('\tif (net_pkt_write(pkt, buf, len)) {\n', '\tif (net_pkt_write(pkt, buf, len)) {\n'
         '\t\topenrt64_rx_driver_drop(wire_token, descriptor_stamp, OPENRT64_RX_DRIVER_COPY);\n'),
        ('\t\topenrt64_rx_record_descriptor(pkt, irq_stamp, descriptor_stamp);\n',
         '\t\topenrt64_rx_record_descriptor(pkt, irq_stamp, descriptor_stamp);\n'
         '\t\topenrt64_rx_link(pkt, wire_token);\n'),
        ('\t\t\tnet_recv_data(get_iface(dev), pkt);\n',
         '\t\t\tif (net_recv_data(get_iface(dev), pkt) < 0) {\n'
         '\t\t\t\topenrt64_rx_packet_drop(pkt, OPENRT64_RX_DRIVER_HANDOFF);\n\t\t\t}\n'),
    ),
    "net_core.c": (
        ('\t\tNET_DBG("Dropping pkt %p", pkt);\n\t\tnet_pkt_unref(pkt);\n',
         '\t\tNET_DBG("Dropping pkt %p", pkt);\n'
         '\t\topenrt64_rx_packet_drop(pkt, OPENRT64_RX_STACK_DROP);\n\t\tnet_pkt_unref(pkt);\n'),
        ('drop:\n\tnet_pkt_unref(pkt);\n\tnet_stats_update_tc_recv_dropped',
         'drop:\n\topenrt64_rx_packet_drop(pkt, OPENRT64_RX_STACK_DROP);\n'
         '\tnet_pkt_unref(pkt);\n\tnet_stats_update_tc_recv_dropped'),
        ('\t\tnet_stats_update_filter_rx_drop(net_pkt_iface(pkt));\n\t\tnet_pkt_unref(pkt);\n',
         '\t\tnet_stats_update_filter_rx_drop(net_pkt_iface(pkt));\n'
         '\t\topenrt64_rx_packet_drop(pkt, OPENRT64_RX_STACK_DROP);\n\t\tnet_pkt_unref(pkt);\n'),
    ),
    "connection.c": (
        ('#include "net_private.h"\n', '#include "net_private.h"\n#include "e1000_rx_trace.h"\n'),
        ('\tif (raw_pkt == NULL) {\n', '\tif (raw_pkt == NULL) {\n'
         '\t\tif (!is_ip && conn->type == NET_SOCK_RAW) {\n'
         '\t\t\topenrt64_rx_packet_drop(pkt, OPENRT64_RX_CLONE_ALLOC);\n\t\t}\n'),
        ('\tif (conn->cb(conn, raw_pkt, NULL, NULL, conn->user_data) == NET_DROP) {\n',
         '\tif (conn->cb(conn, raw_pkt, NULL, NULL, conn->user_data) == NET_DROP) {\n'
         '\t\tif (!is_ip && conn->type == NET_SOCK_RAW) {\n'
         '\t\t\topenrt64_rx_packet_drop(pkt, OPENRT64_RX_CLONE_DROP);\n\t\t}\n'),
    ),
    "sockets_packet.c": (
        ('\t/* We do not handle any headers here,\n',
         '\tif (!(flags & ZSOCK_MSG_PEEK)) {\n\t\topenrt64_rx_dequeue(pkt);\n\t}\n\n'
         '\t/* We do not handle any headers here,\n'),
        ('\tif (net_pkt_read(pkt, buf, recv_len)) {\n', '\tif (net_pkt_read(pkt, buf, recv_len)) {\n'
         '\t\tif (!(flags & ZSOCK_MSG_PEEK)) {\n'
         '\t\t\topenrt64_rx_packet_drop(pkt, OPENRT64_RX_SOCKET_COPY);\n\t\t}\n'),
    ),
}


def replace_once(source, anchor, replacement, filename):
    if source.count(anchor) != 1:
        raise ValueError(f"Expected one {filename} instrumentation anchor: {anchor.strip()!r}")
    return source.replace(anchor, replacement, 1)


def instrument(filename, source, *, socket_trace=False, no_wait=False, rx_trace=False, wire_trace=False,
               rx_path_trace=False):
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
    if rx_trace:
        for anchor, replacement in RX_REPLACEMENTS[filename]:
            source = replace_once(source, anchor, replacement, filename)
    if wire_trace:
        anchor = '\thexdump(buf, len, "%zd byte(s)", len);\n'
        source = replace_once(source, anchor, WIRE_DESCRIPTOR + anchor, filename)
    if rx_path_trace:
        for anchor, replacement in RX_PATH_REPLACEMENTS[filename]:
            source = replace_once(source, anchor, replacement, filename)
    return source


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("original", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--socket-trace", action="store_true")
    parser.add_argument("--no-wait", action="store_true")
    parser.add_argument("--rx-trace", action="store_true")
    parser.add_argument("--wire-trace", action="store_true")
    parser.add_argument("--rx-path-trace", action="store_true")
    args = parser.parse_args()
    original, output = args.original, args.output
    try:
        source = instrument(original.name, original.read_text(encoding="utf-8"),
                            socket_trace=args.socket_trace, no_wait=args.no_wait, rx_trace=args.rx_trace,
                            wire_trace=args.wire_trace, rx_path_trace=args.rx_path_trace)
    except ValueError as error:
        sys.exit(str(error))
    if not output.exists() or output.read_text(encoding="utf-8") != source:
        output.write_text(source, encoding="utf-8")
