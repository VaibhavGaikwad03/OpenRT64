/* SPDX-License-Identifier: MIT */
#include <openrt64/ring.h>
#include <type_traits>

static_assert(std::is_standard_layout_v<openrt64_ring>);

int main()
{
	alignas(OPENRT64_RING_ALIGNMENT) openrt64_ring ring;
	openrt64_ring_init(&ring);
	uint8_t frame[OPENRT64_FRAME_SIZE];
	const openrt64_message original{OPENRT64_CLOCK_RATE, 0x12345678U, 10000U};
	openrt64_encode(frame, &original);
	if (openrt64_ring_push(&ring, frame) != OPENRT64_RING_OK ||
	    openrt64_ring_pop(&ring, frame) != OPENRT64_RING_OK) {
		return 1;
	}

	openrt64_message observed{};
	return openrt64_decode(&observed, frame) != 0 || observed.opcode != original.opcode ||
	       observed.sequence != original.sequence || observed.value != original.value;
}
