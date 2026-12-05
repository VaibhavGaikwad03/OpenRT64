/* SPDX-License-Identifier: MIT */
#ifndef OPENRT64_IVSHMEM_PEER_H
#define OPENRT64_IVSHMEM_PEER_H

#include <openrt64/channel.h>

enum ivshmem_peer_mode {
	IVSHMEM_PEER_INVALID,
	IVSHMEM_PEER_INIT,
	IVSHMEM_PEER_PROBE,
	IVSHMEM_PEER_ORIGINAL,
	IVSHMEM_PEER_REPLACEMENT,
	IVSHMEM_PEER_SERVER_RESTART,
	IVSHMEM_PEER_TELEMETRY,
	IVSHMEM_PEER_GET_PERIOD,
	IVSHMEM_PEER_GET_COUNT,
	IVSHMEM_PEER_SET_PERIOD,
};

void exercise_ivshmem_peer(struct openrt64_channel *channel, enum ivshmem_peer_mode mode);
/* A write whose acknowledgment is lost returns 2. Read back the period before retrying. */
int run_ivshmem_telemetry_command(struct openrt64_channel *channel, uint8_t opcode, uint32_t value);

#endif
