/* SPDX-License-Identifier: MIT */
#ifndef OPENRT64_CHANNEL_H
#define OPENRT64_CHANNEL_H

#include <openrt64/ring.h>
#include <stdbool.h>

#ifdef __cplusplus
extern "C" {
#endif

enum {
	OPENRT64_CHANNEL_BYTES = 640,
	OPENRT64_CHANNEL_ALIGNMENT = OPENRT64_RING_ALIGNMENT,
};

enum openrt64_channel_result {
	OPENRT64_CHANNEL_OK = OPENRT64_RING_OK,
	OPENRT64_CHANNEL_FULL = OPENRT64_RING_FULL,
	OPENRT64_CHANNEL_EMPTY = OPENRT64_RING_EMPTY,
	OPENRT64_CHANNEL_INVALID = OPENRT64_RING_INVALID,
	OPENRT64_CHANNEL_RESETTING,
	OPENRT64_CHANNEL_RECONNECT,
};

/* Coherent little-endian x86-64 mapping for one trusted client and one server.
 * The client owns requested_epoch. The server owns ready_epoch and invalidated_epoch.
 * The caller maps OPENRT64_CHANNEL_BYTES at OPENRT64_CHANNEL_ALIGNMENT.
 */
struct openrt64_channel {
	uint32_t requested_epoch;
	uint8_t padding_client[60];
	uint32_t ready_epoch;
	uint32_t invalidated_epoch;
	uint8_t padding_server[56];
	struct openrt64_ring requests;
	struct openrt64_ring replies;
};

struct openrt64_channel_client {
	uint32_t epoch;
	bool ready;
};

/* Initialize before exposing the mapping to either peer. */
void openrt64_channel_init(struct openrt64_channel *channel);

/* Call once on server startup, with the previous server stopped and its local
 * work dropped. This invalidates the last acknowledged epoch without clearing
 * the mapping. A client already waiting for a newer epoch can still connect.
 */
void openrt64_channel_start_server(struct openrt64_channel *channel);

/* Start a session after the previous client has stopped accessing the mapping.
 * Exhausting the epoch counter requires a fresh mapping with both peers stopped.
 */
enum openrt64_channel_result openrt64_channel_connect(struct openrt64_channel *channel,
						    struct openrt64_channel_client *client);

/* The first call after the server acknowledges reset discards queued old replies.
 * Until then both operations return RESETTING. RECONNECT means server startup
 * invalidated this session. Drop outstanding work and call connect again in the
 * same client context. A request without a reply may already have executed.
 * Each operation is nonblocking.
 */
enum openrt64_channel_result openrt64_channel_send(struct openrt64_channel *channel,
						 struct openrt64_channel_client *client,
						 const uint8_t frame[OPENRT64_FRAME_SIZE]);
enum openrt64_channel_result openrt64_channel_receive(struct openrt64_channel *channel,
						    struct openrt64_channel_client *client,
						    uint8_t frame[OPENRT64_FRAME_SIZE]);

/* Poll in the server's single dispatch context. After server startup, wait for
 * a new client epoch before draining. A reset discards at most one old request
 * per poll and is acknowledged once the request ring is empty.
 * An in-flight request may complete before acknowledgment. Pass its returned
 * epoch to reply so work from an old session cannot publish into a new one.
 */
enum openrt64_channel_result openrt64_channel_poll(struct openrt64_channel *channel,
						 uint8_t frame[OPENRT64_FRAME_SIZE], uint32_t *epoch);

/* In the same server context, check whether an in-flight request can publish
 * a reply. The client can only free reply slots, but it may still change the
 * epoch before publication. This check leaves both rings untouched.
 */
enum openrt64_channel_result openrt64_channel_check_reply_space(const struct openrt64_channel *channel,
							       uint32_t epoch);
enum openrt64_channel_result openrt64_channel_reply(struct openrt64_channel *channel,
						  uint32_t epoch,
						  const uint8_t frame[OPENRT64_FRAME_SIZE]);

#ifdef __cplusplus
}
#endif

#endif
