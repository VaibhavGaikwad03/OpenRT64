/* SPDX-License-Identifier: MIT */
#ifndef OPENRT64_E1000_TX_TRACE_H
#define OPENRT64_E1000_TX_TRACE_H

enum openrt64_tx_point {
	OPENRT64_TX_DRIVER_ENTRY,
	OPENRT64_TX_TDT_WRITE,
	OPENRT64_TX_TDT_RETURN,
	OPENRT64_TX_DESC_STATUS,
	OPENRT64_TX_ALLOC_START,
	OPENRT64_TX_ALLOC_END,
	OPENRT64_TX_COPY_START,
	OPENRT64_TX_COPY_END,
	OPENRT64_TX_POINT_COUNT,
};

void openrt64_tx_mark(enum openrt64_tx_point point);

#if OPENRT64_SOEM_TX_TSC
#include <stdint.h>

static inline uint64_t openrt64_tx_tsc(void)
{
	uint32_t low, high;

	/* Keep the timestamp between the surrounding program operations. */
	__asm__ volatile("lfence\n\trdtsc\n\tlfence" : "=a"(low), "=d"(high) : : "memory");
	return (uint64_t)high << 32 | low;
}
#endif

#endif
