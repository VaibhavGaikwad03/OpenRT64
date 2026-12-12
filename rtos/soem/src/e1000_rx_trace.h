/* SPDX-License-Identifier: MIT */
#ifndef OPENRT64_E1000_RX_TRACE_H
#define OPENRT64_E1000_RX_TRACE_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

struct net_pkt;

enum openrt64_rx_point {
	OPENRT64_RX_IRQ,
	OPENRT64_RX_DESCRIPTOR,
	OPENRT64_RX_HANDOFF,
	OPENRT64_RX_WORKER,
	OPENRT64_RX_SOCKET_QUEUE,
	OPENRT64_RX_POINT_COUNT,
};

struct openrt64_rx_stamps {
	uint64_t ticks[OPENRT64_RX_POINT_COUNT];
};

void openrt64_rx_trace_enable(bool enabled);
uint64_t openrt64_rx_irq_stamp(void);
void openrt64_rx_record_descriptor(struct net_pkt *pkt, uint64_t irq, uint64_t descriptor);
void openrt64_rx_mark(struct net_pkt *pkt, enum openrt64_rx_point point);
void openrt64_rx_copy_stamps(struct net_pkt *pkt, const void *buffer);
void openrt64_wire_start(uint8_t first_output, unsigned int slots);
void openrt64_wire_descriptor(const uint8_t *frame, size_t length, uint64_t irq, uint64_t descriptor);
void openrt64_wire_print(const char *phase);

#endif
