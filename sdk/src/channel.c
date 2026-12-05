/* SPDX-License-Identifier: MIT */
#include <openrt64/channel.h>
#include <stddef.h>
#include <string.h>

_Static_assert(__atomic_always_lock_free(sizeof(uint32_t), 0),
	       "Channel epochs require lock-free 32-bit atomics");
_Static_assert(offsetof(struct openrt64_channel, ready_epoch) == OPENRT64_CHANNEL_ALIGNMENT &&
	       offsetof(struct openrt64_channel, invalidated_epoch) ==
	       OPENRT64_CHANNEL_ALIGNMENT + sizeof(uint32_t) &&
	       offsetof(struct openrt64_channel, requests) == 2 * OPENRT64_CHANNEL_ALIGNMENT &&
	       offsetof(struct openrt64_channel, replies) ==
		       2 * OPENRT64_CHANNEL_ALIGNMENT + OPENRT64_RING_BYTES &&
	       sizeof(struct openrt64_channel) == OPENRT64_CHANNEL_BYTES, "Channel layout mismatch");

void openrt64_channel_init(struct openrt64_channel *channel)
{
	memset(channel, 0, sizeof(*channel));
}

void openrt64_channel_start_server(struct openrt64_channel *channel)
{
	const uint32_t ready = __atomic_load_n(&channel->ready_epoch, __ATOMIC_RELAXED);
	if (ready != 0U) {
		/* Save the fence first so a further restart cannot forget it. */
		__atomic_store_n(&channel->invalidated_epoch, ready, __ATOMIC_RELEASE);
		__atomic_store_n(&channel->ready_epoch, 0U, __ATOMIC_RELEASE);
	}
}

enum openrt64_channel_result openrt64_channel_connect(struct openrt64_channel *channel,
						    struct openrt64_channel_client *client)
{
	const uint32_t previous = __atomic_load_n(&channel->requested_epoch, __ATOMIC_RELAXED);
	if (previous == UINT32_MAX) {
		return OPENRT64_CHANNEL_INVALID;
	}

	client->epoch = previous + 1U;
	client->ready = false;
	__atomic_store_n(&channel->requested_epoch, client->epoch, __ATOMIC_RELEASE);
	return OPENRT64_CHANNEL_OK;
}

static enum openrt64_channel_result sync_client(struct openrt64_channel *channel,
					      struct openrt64_channel_client *client)
{
	if (client->epoch == 0U ||
	    __atomic_load_n(&channel->requested_epoch, __ATOMIC_RELAXED) != client->epoch) {
		return OPENRT64_CHANNEL_RESETTING;
	}
	if (client->epoch <= __atomic_load_n(&channel->invalidated_epoch, __ATOMIC_ACQUIRE)) {
		return OPENRT64_CHANNEL_RECONNECT;
	}
	if (__atomic_load_n(&channel->ready_epoch, __ATOMIC_ACQUIRE) != client->epoch) {
		return OPENRT64_CHANNEL_RESETTING;
	}
	if (client->ready) {
		return OPENRT64_CHANNEL_OK;
	}

	/* The server has stopped publishing old replies and has no new requests yet. */
	uint8_t discarded[OPENRT64_FRAME_SIZE];
	for (size_t slot = 0; slot <= OPENRT64_RING_CAPACITY; ++slot) {
		const enum openrt64_ring_result result = openrt64_ring_pop(&channel->replies, discarded);
		if (result == OPENRT64_RING_EMPTY) {
			client->ready = true;
			return OPENRT64_CHANNEL_OK;
		}
		if (result != OPENRT64_RING_OK) {
			break;
		}
	}
	return OPENRT64_CHANNEL_INVALID;
}

enum openrt64_channel_result openrt64_channel_send(struct openrt64_channel *channel,
						 struct openrt64_channel_client *client,
						 const uint8_t frame[OPENRT64_FRAME_SIZE])
{
	const enum openrt64_channel_result result = sync_client(channel, client);
	if (result != OPENRT64_CHANNEL_OK) {
		return result;
	}
	return (enum openrt64_channel_result)openrt64_ring_push(&channel->requests, frame);
}

enum openrt64_channel_result openrt64_channel_receive(struct openrt64_channel *channel,
						    struct openrt64_channel_client *client,
						    uint8_t frame[OPENRT64_FRAME_SIZE])
{
	const enum openrt64_channel_result result = sync_client(channel, client);
	if (result != OPENRT64_CHANNEL_OK) {
		return result;
	}
	return (enum openrt64_channel_result)openrt64_ring_pop(&channel->replies, frame);
}

enum openrt64_channel_result openrt64_channel_poll(struct openrt64_channel *channel,
						 uint8_t frame[OPENRT64_FRAME_SIZE], uint32_t *epoch)
{
	const uint32_t requested = __atomic_load_n(&channel->requested_epoch, __ATOMIC_ACQUIRE);
	const uint32_t ready = __atomic_load_n(&channel->ready_epoch, __ATOMIC_RELAXED);
	if (requested <= __atomic_load_n(&channel->invalidated_epoch, __ATOMIC_RELAXED)) {
		return OPENRT64_CHANNEL_RESETTING;
	}
	if (requested != ready) {
		uint8_t discarded[OPENRT64_FRAME_SIZE];
		const enum openrt64_ring_result result = openrt64_ring_pop(&channel->requests, discarded);
		if (result == OPENRT64_RING_INVALID) {
			return OPENRT64_CHANNEL_INVALID;
		}
		if (result == OPENRT64_RING_EMPTY) {
			__atomic_store_n(&channel->ready_epoch, requested, __ATOMIC_RELEASE);
		}
		return OPENRT64_CHANNEL_RESETTING;
	}

	const enum openrt64_ring_result result = openrt64_ring_pop(&channel->requests, frame);
	if (result == OPENRT64_RING_OK) {
		*epoch = ready;
	}
	return (enum openrt64_channel_result)result;
}

static bool can_reply(const struct openrt64_channel *channel, uint32_t epoch)
{
	return epoch != 0U && __atomic_load_n(&channel->ready_epoch, __ATOMIC_RELAXED) == epoch &&
	       __atomic_load_n(&channel->requested_epoch, __ATOMIC_ACQUIRE) == epoch;
}

enum openrt64_channel_result openrt64_channel_check_reply_space(const struct openrt64_channel *channel,
							       uint32_t epoch)
{
	const uint32_t produced = __atomic_load_n(&channel->replies.produced, __ATOMIC_RELAXED);
	const uint32_t consumed = __atomic_load_n(&channel->replies.consumed, __ATOMIC_ACQUIRE);
	const uint32_t used = produced - consumed;
	if (!can_reply(channel, epoch)) {
		return OPENRT64_CHANNEL_RESETTING;
	}
	if (used > OPENRT64_RING_CAPACITY) {
		return OPENRT64_CHANNEL_INVALID;
	}
	return used == OPENRT64_RING_CAPACITY ? OPENRT64_CHANNEL_FULL : OPENRT64_CHANNEL_OK;
}

enum openrt64_channel_result openrt64_channel_reply(struct openrt64_channel *channel,
						  uint32_t epoch,
						  const uint8_t frame[OPENRT64_FRAME_SIZE])
{
	if (!can_reply(channel, epoch)) {
		return OPENRT64_CHANNEL_RESETTING;
	}
	return (enum openrt64_channel_result)openrt64_ring_push(&channel->replies, frame);
}
