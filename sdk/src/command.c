/* SPDX-License-Identifier: MIT */
#include <openrt64/command.h>

static bool valid_period(uint32_t value)
{
	return value >= OPENRT64_TELEMETRY_MIN_MS && value <= OPENRT64_TELEMETRY_MAX_MS;
}

static bool valid_request(const struct openrt64_message *request)
{
	switch (request->opcode) {
	case OPENRT64_SET_TELEMETRY_PERIOD:
		return valid_period(request->value);
	case OPENRT64_CLOCK_RATE:
	case OPENRT64_RELEASE_COUNT:
	case OPENRT64_TELEMETRY_PERIOD:
	case OPENRT64_TELEMETRY_COUNT:
		return request->value == 0U;
	default:
		return false;
	}
}

enum openrt64_command_result openrt64_command_init(struct openrt64_command *command,
						  const struct openrt64_message *request)
{
	*command = (struct openrt64_command) {
		.request = *request,
		.result = valid_request(request) ? OPENRT64_COMMAND_WAITING_TO_SEND : OPENRT64_COMMAND_INVALID,
	};
	return command->result;
}

enum openrt64_command_result openrt64_command_stop(struct openrt64_command *command)
{
	if (command->result == OPENRT64_COMMAND_WAITING_TO_SEND) {
		command->result = OPENRT64_COMMAND_NOT_SENT;
	} else if (command->result == OPENRT64_COMMAND_WAITING_FOR_REPLY) {
		command->result = OPENRT64_COMMAND_UNCONFIRMED;
	}
	return command->result;
}

static enum openrt64_command_result receive_result(struct openrt64_command *command,
						   struct openrt64_channel *channel,
						   struct openrt64_channel_client *client)
{
	uint8_t frame[OPENRT64_FRAME_SIZE];
	const enum openrt64_channel_result status = openrt64_channel_receive(channel, client, frame);
	if (status == OPENRT64_CHANNEL_EMPTY) {
		return OPENRT64_COMMAND_WAITING_FOR_REPLY;
	}

	struct openrt64_message reply;
	if (status != OPENRT64_CHANNEL_OK || openrt64_decode(&reply, frame) != 0 ||
	    reply.sequence != command->request.sequence) {
		return OPENRT64_COMMAND_UNCONFIRMED;
	}
	if (reply.opcode == (OPENRT64_SEMANTIC_ERROR | OPENRT64_RESPONSE) && reply.value == 1U) {
		return OPENRT64_COMMAND_REJECTED;
	}
	const uint8_t opcode = command->request.opcode;
	if (reply.opcode != (opcode | OPENRT64_RESPONSE) ||
	    (opcode == OPENRT64_SET_TELEMETRY_PERIOD && reply.value != command->request.value) ||
	    (opcode == OPENRT64_TELEMETRY_PERIOD && !valid_period(reply.value))) {
		return OPENRT64_COMMAND_UNCONFIRMED;
	}

	command->reply_value = reply.value;
	return OPENRT64_COMMAND_CONFIRMED;
}

enum openrt64_command_result openrt64_command_poll(struct openrt64_command *command,
						  struct openrt64_channel *channel,
						  struct openrt64_channel_client *client)
{
	if (command->result != OPENRT64_COMMAND_WAITING_TO_SEND &&
	    command->result != OPENRT64_COMMAND_WAITING_FOR_REPLY) {
		return command->result;
	}
	if (command->epoch == 0U) {
		command->epoch = client->epoch;
	}
	if (command->epoch == 0U || command->epoch != client->epoch) {
		return openrt64_command_stop(command);
	}
	if (command->result == OPENRT64_COMMAND_WAITING_FOR_REPLY) {
		command->result = receive_result(command, channel, client);
		return command->result;
	}

	uint8_t frame[OPENRT64_FRAME_SIZE];
	openrt64_encode(frame, &command->request);
	const enum openrt64_channel_result status = openrt64_channel_send(channel, client, frame);
	if (status == OPENRT64_CHANNEL_OK) {
		command->result = OPENRT64_COMMAND_WAITING_FOR_REPLY;
	} else if (status != OPENRT64_CHANNEL_FULL && status != OPENRT64_CHANNEL_RESETTING) {
		command->result = OPENRT64_COMMAND_NOT_SENT;
	}
	return command->result;
}
