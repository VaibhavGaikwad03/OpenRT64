/* SPDX-License-Identifier: MIT */
#ifndef OPENRT64_COMMAND_H
#define OPENRT64_COMMAND_H

#include <openrt64/channel.h>

#ifdef __cplusplus
extern "C" {
#endif

enum openrt64_command_result {
	OPENRT64_COMMAND_INVALID,
	OPENRT64_COMMAND_WAITING_TO_SEND,
	OPENRT64_COMMAND_WAITING_FOR_REPLY,
	OPENRT64_COMMAND_CONFIRMED,
	OPENRT64_COMMAND_REJECTED,
	OPENRT64_COMMAND_NOT_SENT,
	OPENRT64_COMMAND_UNCONFIRMED,
};

/* Client-local storage. Inspect result and, when confirmed, reply_value. */
struct openrt64_command {
	struct openrt64_message request;
	uint32_t epoch;
	uint32_t reply_value;
	enum openrt64_command_result result;
};

/* Initialize one of the version 1 diagnostic commands. Use a distinct sequence
 * for each command within a session. Invalid requests never enter the queue.
 */
enum openrt64_command_result openrt64_command_init(struct openrt64_command *command,
						  const struct openrt64_message *request);

/* Connect the client before polling. Keep one command in flight per session,
 * and use the same client and channel throughout. Each poll attempts at most
 * one nonblocking channel operation and publishes the request at most once.
 * Terminal results are stable. The caller owns the polling interval and deadline.
 */
enum openrt64_command_result openrt64_command_poll(struct openrt64_command *command,
						  struct openrt64_channel *channel,
						  struct openrt64_channel_client *client);

/* End polling at a caller-imposed deadline or on cancellation. UNCONFIRMED
 * means a submitted request may have executed. Connect a new epoch before
 * issuing another command and read back a setting before retrying a write.
 */
enum openrt64_command_result openrt64_command_stop(struct openrt64_command *command);

#ifdef __cplusplus
}
#endif

#endif
