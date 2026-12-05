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
};

void exercise_ivshmem_peer(struct openrt64_channel *channel, enum ivshmem_peer_mode mode);

#endif
