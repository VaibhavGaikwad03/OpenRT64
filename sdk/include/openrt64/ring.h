/* SPDX-License-Identifier: MIT */
#ifndef OPENRT64_RING_H
#define OPENRT64_RING_H

#include <openrt64/wire.h>

#ifdef __cplusplus
extern "C" {
#endif

enum {
	OPENRT64_RING_CAPACITY = 8,
	OPENRT64_RING_ALIGNMENT = 64,
	OPENRT64_RING_BYTES = 256,
};

enum openrt64_ring_result {
	OPENRT64_RING_OK,
	OPENRT64_RING_FULL,
	OPENRT64_RING_EMPTY,
	OPENRT64_RING_INVALID,
};

/* Layout for coherent little-endian x86-64 memory shared by two trusted peers.
 * Each counter belongs to only one endpoint. Both endpoints must quiesce before reset.
 * The caller owns a region of OPENRT64_RING_BYTES aligned to OPENRT64_RING_ALIGNMENT.
 */
struct openrt64_ring {
	uint32_t produced;
	uint8_t padding_producer[60];
	uint32_t consumed;
	uint8_t padding_consumer[60];
	uint8_t slots[OPENRT64_RING_CAPACITY][OPENRT64_FRAME_SIZE];
};

void openrt64_ring_init(struct openrt64_ring *ring);
enum openrt64_ring_result openrt64_ring_push(struct openrt64_ring *ring,
					    const uint8_t frame[OPENRT64_FRAME_SIZE]);
enum openrt64_ring_result openrt64_ring_pop(struct openrt64_ring *ring,
					   uint8_t frame[OPENRT64_FRAME_SIZE]);

#ifdef __cplusplus
}
#endif

#endif
