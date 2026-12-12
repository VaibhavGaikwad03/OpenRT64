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
#if OPENRT64_SOEM_RX_PATH_TRACE
	unsigned int wire_token;
#endif
};

enum openrt64_rx_outcome {
	OPENRT64_RX_PENDING,
	OPENRT64_RX_DRIVER_ALLOC,
	OPENRT64_RX_DRIVER_COPY,
	OPENRT64_RX_DRIVER_HANDOFF,
	OPENRT64_RX_STACK_DROP,
	OPENRT64_RX_CLONE_ALLOC,
	OPENRT64_RX_CLONE_DROP,
	OPENRT64_RX_SOCKET_COPY,
	OPENRT64_RX_EXPIRED,
	OPENRT64_RX_MISMATCH,
	OPENRT64_RX_MATCHED,
};

void openrt64_rx_trace_enable(bool enabled);
uint64_t openrt64_rx_irq_stamp(void);
void openrt64_rx_record_descriptor(struct net_pkt *pkt, uint64_t irq, uint64_t descriptor);
void openrt64_rx_mark(struct net_pkt *pkt, enum openrt64_rx_point point);
void openrt64_rx_copy_stamps(struct net_pkt *pkt, const void *buffer);
void openrt64_wire_start(uint8_t first_output, unsigned int slots);
unsigned int openrt64_wire_descriptor(const uint8_t *frame, size_t length, uint64_t irq, uint64_t descriptor);
void openrt64_wire_print(const char *phase);
void openrt64_rx_link(struct net_pkt *pkt, unsigned int token);
void openrt64_rx_driver_drop(unsigned int token, uint64_t descriptor, enum openrt64_rx_outcome reason);
void openrt64_rx_packet_drop(struct net_pkt *pkt, enum openrt64_rx_outcome reason);
void openrt64_rx_dequeue(struct net_pkt *pkt);

#endif
