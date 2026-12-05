/* SPDX-License-Identifier: MIT */
#ifndef OPENRT64_E1000_TX_TRACE_H
#define OPENRT64_E1000_TX_TRACE_H

enum openrt64_tx_point {
	OPENRT64_TX_DRIVER_ENTRY,
	OPENRT64_TX_TDT_WRITE,
	OPENRT64_TX_TDT_RETURN,
	OPENRT64_TX_DESC_STATUS,
	OPENRT64_TX_POINT_COUNT,
};

void openrt64_e1000_tx_mark(enum openrt64_tx_point point);

#endif
