/* SPDX-License-Identifier: MIT */
#include <openrt64/ring.h>
#include <stddef.h>
#include <string.h>

_Static_assert(__atomic_always_lock_free(sizeof(uint32_t), 0),
	       "Shared-memory indices require lock-free 32-bit atomics");
_Static_assert(offsetof(struct openrt64_ring, consumed) == OPENRT64_RING_ALIGNMENT &&
	       offsetof(struct openrt64_ring, slots) == 2 * OPENRT64_RING_ALIGNMENT &&
	       sizeof(struct openrt64_ring) == OPENRT64_RING_BYTES, "Shared-memory layout mismatch");
_Static_assert((OPENRT64_RING_CAPACITY & (OPENRT64_RING_CAPACITY - 1)) == 0,
	       "Capacity must be a power of two for index wrap");

void openrt64_ring_init(struct openrt64_ring *ring)
{
	memset(ring, 0, sizeof(*ring));
}

enum openrt64_ring_result openrt64_ring_push(struct openrt64_ring *ring,
					    const uint8_t frame[OPENRT64_FRAME_SIZE])
{
	const uint32_t head = __atomic_load_n(&ring->produced, __ATOMIC_RELAXED);
	const uint32_t tail = __atomic_load_n(&ring->consumed, __ATOMIC_ACQUIRE);
	const uint32_t used = head - tail;
	if (used > OPENRT64_RING_CAPACITY) {
		return OPENRT64_RING_INVALID;
	}
	if (used == OPENRT64_RING_CAPACITY) {
		return OPENRT64_RING_FULL;
	}

	memcpy(ring->slots[head & (OPENRT64_RING_CAPACITY - 1)], frame, OPENRT64_FRAME_SIZE);
	__atomic_store_n(&ring->produced, head + 1U, __ATOMIC_RELEASE);
	return OPENRT64_RING_OK;
}

enum openrt64_ring_result openrt64_ring_pop(struct openrt64_ring *ring,
					   uint8_t frame[OPENRT64_FRAME_SIZE])
{
	const uint32_t tail = __atomic_load_n(&ring->consumed, __ATOMIC_RELAXED);
	const uint32_t head = __atomic_load_n(&ring->produced, __ATOMIC_ACQUIRE);
	if (head - tail > OPENRT64_RING_CAPACITY) {
		return OPENRT64_RING_INVALID;
	}
	if (head == tail) {
		return OPENRT64_RING_EMPTY;
	}

	memcpy(frame, ring->slots[tail & (OPENRT64_RING_CAPACITY - 1)], OPENRT64_FRAME_SIZE);
	__atomic_store_n(&ring->consumed, tail + 1U, __ATOMIC_RELEASE);
	return OPENRT64_RING_OK;
}
