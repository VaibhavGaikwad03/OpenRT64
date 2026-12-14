/* SPDX-License-Identifier: MIT */
#include <openrt64/command.h>
#include <cassert>
#include <type_traits>

static_assert(std::is_standard_layout_v<openrt64_ring>);
static_assert(std::is_standard_layout_v<openrt64_channel>);
static_assert(sizeof(openrt64_channel) == OPENRT64_CHANNEL_BYTES);

static void verify_commands()
{
	alignas(OPENRT64_CHANNEL_ALIGNMENT) openrt64_channel channel;
	openrt64_channel_client client{};
	openrt64_command command{};
	uint8_t frame[OPENRT64_FRAME_SIZE];
	uint32_t epoch = 0;
	openrt64_channel_init(&channel);
	assert(openrt64_channel_connect(&channel, &client) == OPENRT64_CHANNEL_OK);

	const openrt64_message invalid{OPENRT64_SET_TELEMETRY_PERIOD, 1U, 9U};
	assert(openrt64_command_init(&command, &invalid) == OPENRT64_COMMAND_INVALID);
	assert(openrt64_command_poll(&command, &channel, &client) == OPENRT64_COMMAND_INVALID);

	const openrt64_message write{OPENRT64_SET_TELEMETRY_PERIOD, 2U, 250U};
	assert(openrt64_command_init(&command, &write) == OPENRT64_COMMAND_WAITING_TO_SEND);
	assert(openrt64_command_poll(&command, &channel, &client) == OPENRT64_COMMAND_WAITING_TO_SEND);
	assert(openrt64_channel_poll(&channel, frame, &epoch) == OPENRT64_CHANNEL_RESETTING);

	const openrt64_message read{OPENRT64_TELEMETRY_PERIOD, 3U, 0U};
	openrt64_encode(frame, &read);
	for (unsigned slot = 0; slot < OPENRT64_RING_CAPACITY; ++slot) {
		assert(openrt64_channel_send(&channel, &client, frame) == OPENRT64_CHANNEL_OK);
	}
	assert(openrt64_command_poll(&command, &channel, &client) == OPENRT64_COMMAND_WAITING_TO_SEND);
	for (unsigned slot = 0; slot < OPENRT64_RING_CAPACITY; ++slot) {
		assert(openrt64_channel_poll(&channel, frame, &epoch) == OPENRT64_CHANNEL_OK);
	}
	assert(openrt64_command_poll(&command, &channel, &client) == OPENRT64_COMMAND_WAITING_FOR_REPLY);
	assert(openrt64_channel_poll(&channel, frame, &epoch) == OPENRT64_CHANNEL_OK);
	openrt64_message request{};
	assert(openrt64_decode(&request, frame) == 0 && request.sequence == write.sequence &&
	       request.opcode == write.opcode && request.value == write.value && epoch == client.epoch);
	assert(openrt64_command_poll(&command, &channel, &client) == OPENRT64_COMMAND_WAITING_FOR_REPLY);
	assert(openrt64_channel_poll(&channel, frame, &epoch) == OPENRT64_CHANNEL_EMPTY);

	const openrt64_message ack{OPENRT64_SET_TELEMETRY_PERIOD | OPENRT64_RESPONSE, write.sequence, write.value};
	openrt64_encode(frame, &ack);
	assert(openrt64_channel_reply(&channel, epoch, frame) == OPENRT64_CHANNEL_OK);
	assert(openrt64_command_poll(&command, &channel, &client) == OPENRT64_COMMAND_CONFIRMED);
	assert(openrt64_command_stop(&command) == OPENRT64_COMMAND_CONFIRMED && command.reply_value == write.value);

	assert(openrt64_command_init(&command, &read) == OPENRT64_COMMAND_WAITING_TO_SEND);
	assert(openrt64_command_stop(&command) == OPENRT64_COMMAND_NOT_SENT);
	assert(openrt64_command_poll(&command, &channel, &client) == OPENRT64_COMMAND_NOT_SENT);
	assert(openrt64_channel_poll(&channel, frame, &epoch) == OPENRT64_CHANNEL_EMPTY);

	const openrt64_message count{OPENRT64_TELEMETRY_COUNT, 4U, 0U};
	assert(openrt64_command_init(&command, &count) == OPENRT64_COMMAND_WAITING_TO_SEND);
	assert(openrt64_command_poll(&command, &channel, &client) == OPENRT64_COMMAND_WAITING_FOR_REPLY);
	assert(openrt64_channel_poll(&channel, frame, &epoch) == OPENRT64_CHANNEL_OK);
	assert(openrt64_channel_connect(&channel, &client) == OPENRT64_CHANNEL_OK);
	assert(openrt64_command_poll(&command, &channel, &client) == OPENRT64_COMMAND_UNCONFIRMED);
	assert(openrt64_channel_poll(&channel, frame, &epoch) == OPENRT64_CHANNEL_RESETTING);
	assert(openrt64_channel_poll(&channel, frame, &epoch) == OPENRT64_CHANNEL_EMPTY);
}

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
	if (openrt64_decode(&observed, frame) != 0 || observed.opcode != original.opcode ||
	    observed.sequence != original.sequence || observed.value != original.value) {
		return 1;
	}

	verify_commands();
	return 0;
}
