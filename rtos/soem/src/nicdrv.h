/* SPDX-License-Identifier: MIT */
#ifndef OPENRT64_SOEM_NICDRV_H
#define OPENRT64_SOEM_NICDRV_H

#include <stdbool.h>
#include <stdint.h>
#include <soem/ec_type.h>
#if OPENRT64_SOEM_TX_TRACE
#include "e1000_tx_trace.h"
#endif
#if OPENRT64_SOEM_RX_TRACE
#include "e1000_rx_trace.h"
#endif

enum {
	PDO_RX_FRAME_BUDGET = 4,
	PDO_WIRE_INDEX_COUNT = UINT8_MAX + 1 - EC_MAXBUF,
	SOEM_REOPEN_DRAIN_BUDGET = 4,
	SOEM_REOPEN_QUIET_MS = 250,
};

#if OPENRT64_SOEM_RX_POLL_TRACE
enum pdo_poll_exit {
	PDO_POLL_NO_WAIT,
	PDO_POLL_DEADLINE,
	PDO_POLL_SELECT_STOP,
	PDO_POLL_SOCKET_ERROR,
	PDO_POLL_EXPIRED,
	PDO_POLL_MATCHED,
	PDO_POLL_FRAME_BUDGET,
};

struct pdo_rx_poll {
	uint64_t enter;
	uint64_t leave;
	uint64_t first_call;
	uint64_t last_call;
	uint64_t last_return;
	int64_t deadline_us;
	int64_t initial_us;
	unsigned int waits;
	unsigned int calls;
	unsigned int empty;
	unsigned int rejected;
	enum pdo_poll_exit outcome;
};
#endif

struct pdo_nic_timing {
	int64_t slot_cutoff_us;
	int64_t first_send_cycles;
	int64_t send_start_cycles;
	int64_t send_end_cycles;
	int64_t receive_cycles;
	unsigned int send_attempts;
	bool send_cutoff;
#if OPENRT64_SOEM_TX_POOL_TEST
	int send_errno;
#endif
#if OPENRT64_SOEM_TX_TRACE
	int64_t tx_cycles[OPENRT64_SOEM_TX_SOCKET ? OPENRT64_TX_POINT_COUNT : OPENRT64_TX_ALLOC_START];
#endif
#if OPENRT64_SOEM_TX_TSC
	int64_t tsc_send_start;
	int64_t tsc_send_end;
#endif
#if OPENRT64_SOEM_RX_TRACE
	struct openrt64_rx_stamps rx_stamps;
	uint64_t rx_read;
#endif
#if OPENRT64_SOEM_RX_POLL_TRACE
	struct pdo_rx_poll poll;
#endif
};

typedef struct {
	int socket;
	int ifindex;
	unsigned int rejected_frames;
	unsigned int wrong_register_frames;
	unsigned int pdo_rx_budget_exhaustions;
	unsigned int pdo_reuse_deferrals;
	struct pdo_nic_timing *pdo_timing;
	uint64_t pdo_reuse_holdoff_cycles;
	uint64_t pdo_last_tx_cycles[PDO_WIRE_INDEX_COUNT];
	uint64_t reopen_activity_cycles;
	unsigned int reopen_discarded;
	bool reopening;
	uint8 lastidx;
	uint8_t next_pdo_wire_index;
	int txbuflength[EC_MAXBUF];
	int rxbufstat[EC_MAXBUF];
	ec_bufT txbuf[EC_MAXBUF];
	ec_bufT rxbuf[EC_MAXBUF];
	ec_bufT incoming;
	struct ecx_redport *redport;
	ec_bufT txbuf2;
	int txbuflength2;
} ecx_portt;

/* SOEM's core declares a redundant mode. This lab opens only a primary NIC. */
typedef struct ecx_redport ecx_redportt;
extern const uint16 secMAC[3];

int ecx_setupnic(ecx_portt *port, const char *ifname, int secondary);
int ecx_closenic(ecx_portt *port);
/* Call between transactions after the slave has reached safe output state. */
bool openrt64_soem_reopen(ecx_portt *port);
/* Drain up to SOEM_REOPEN_DRAIN_BUDGET packets. Returns -EAGAIN while gated. */
int openrt64_soem_rearm(ecx_portt *port);
void ecx_setbufstat(ecx_portt *port, uint8 idx, int state);
uint8 ecx_getindex(ecx_portt *port);
int ecx_outframe_red(ecx_portt *port, uint8 idx);
int ecx_waitinframe(ecx_portt *port, uint8 idx, int timeout);
int ecx_srconfirm(ecx_portt *port, uint8 idx, int timeout);

#endif
