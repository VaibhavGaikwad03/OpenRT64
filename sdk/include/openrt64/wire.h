/* SPDX-License-Identifier: MIT */
#ifndef OPENRT64_WIRE_H
#define OPENRT64_WIRE_H

#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

enum {
	OPENRT64_FRAME_SIZE = 16,
	OPENRT64_CLOCK_RATE = 0x01,
	OPENRT64_RELEASE_COUNT = 0x02,
	OPENRT64_TELEMETRY_PERIOD = 0x03,
	OPENRT64_SET_TELEMETRY_PERIOD = 0x04,
	OPENRT64_TELEMETRY_COUNT = 0x05,
	OPENRT64_SEMANTIC_ERROR = 0x7f,
	OPENRT64_RESPONSE = 0x80,
};

enum {
	OPENRT64_TELEMETRY_MIN_MS = 10,
	OPENRT64_TELEMETRY_MAX_MS = 1000,
	OPENRT64_TELEMETRY_DEFAULT_MS = 100,
};

struct openrt64_message {
	uint8_t opcode;
	uint32_t sequence;
	uint32_t value;
};

/* The wire format is fixed-size and little-endian. Do not transmit the C struct. */
void openrt64_encode(uint8_t frame[OPENRT64_FRAME_SIZE], const struct openrt64_message *message);
/* Returns 0 for a well-formed frame or -1 for invalid magic, version or reserved bytes. */
int openrt64_decode(struct openrt64_message *message, const uint8_t frame[OPENRT64_FRAME_SIZE]);

#ifdef __cplusplus
}
#endif

#endif
