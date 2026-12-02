/* SPDX-License-Identifier: MIT */
#include <openrt64/wire.h>
#include <string.h>

static const uint8_t magic[4] = { 'O', 'R', '6', '4' };

static void store_u32(uint8_t *destination, uint32_t value)
{
	for (unsigned int index = 0; index < 4; ++index) {
		destination[index] = (uint8_t)(value >> (index * 8U));
	}
}

static uint32_t load_u32(const uint8_t *source)
{
	uint32_t value = 0;
	for (unsigned int index = 0; index < 4; ++index) {
		value |= (uint32_t)source[index] << (index * 8U);
	}
	return value;
}

void openrt64_encode(uint8_t frame[OPENRT64_FRAME_SIZE], const struct openrt64_message *message)
{
	memcpy(frame, magic, sizeof(magic));
	frame[4] = 1;
	frame[5] = message->opcode;
	frame[6] = 0;
	frame[7] = 0;
	store_u32(frame + 8, message->sequence);
	store_u32(frame + 12, message->value);
}

int openrt64_decode(struct openrt64_message *message, const uint8_t frame[OPENRT64_FRAME_SIZE])
{
	if (memcmp(frame, magic, sizeof(magic)) != 0 || frame[4] != 1 ||
	    frame[6] != 0 || frame[7] != 0) {
		return -1;
	}

	message->opcode = frame[5];
	message->sequence = load_u32(frame + 8);
	message->value = load_u32(frame + 12);
	return 0;
}
