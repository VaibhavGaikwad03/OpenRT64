/* SPDX-License-Identifier: MIT */
#ifndef _WIN32
#define _POSIX_C_SOURCE 200809L
#endif
#include "ivshmem_peer.h"
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#ifdef _WIN32
#include <windows.h>
#else
#include <fcntl.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>
#endif

enum { EXCHANGES = 256, TICK_RATE = 10000, IO_TIMEOUT_MS = 15000 };

static void require(bool passed, const char *message)
{
	if (!passed) {
		fprintf(stderr, "IVSHMEM FAIL: %s\n", message);
		exit(EXIT_FAILURE);
	}
}

static uint64_t now_ms(void)
{
#ifdef _WIN32
	return GetTickCount64();
#else
	struct timespec stamp;
	require(clock_gettime(CLOCK_MONOTONIC, &stamp) == 0, "clock_gettime");
	return (uint64_t)stamp.tv_sec * 1000U + (uint64_t)stamp.tv_nsec / 1000000U;
#endif
}

static void pause_ms(unsigned int duration)
{
#ifdef _WIN32
	Sleep(duration);
#else
	const struct timespec pause = { .tv_nsec = duration * 1000000L };
	nanosleep(&pause, NULL);
#endif
}

static enum openrt64_channel_result send_request(struct openrt64_channel *channel,
						 struct openrt64_channel_client *client,
						 const struct openrt64_message *message)
{
	uint8_t frame[OPENRT64_FRAME_SIZE];
	openrt64_encode(frame, message);
	return openrt64_channel_send(channel, client, frame);
}

static void send_when_ready(struct openrt64_channel *channel,
			    struct openrt64_channel_client *client, const struct openrt64_message *message)
{
	const uint64_t deadline = now_ms() + IO_TIMEOUT_MS;
	enum openrt64_channel_result result;
	while ((result = send_request(channel, client, message)) != OPENRT64_CHANNEL_OK) {
		require(result == OPENRT64_CHANNEL_FULL || result == OPENRT64_CHANNEL_RESETTING,
			"invalid request queue");
		require(now_ms() < deadline, "request submission timed out");
		pause_ms(1);
	}
}

static uint32_t exchange_request(struct openrt64_channel *channel, struct openrt64_channel_client *client,
				 struct openrt64_message message, uint8_t reply_opcode)
{
	send_when_ready(channel, client, &message);
	const uint64_t deadline = now_ms() + IO_TIMEOUT_MS;
	uint8_t frame[OPENRT64_FRAME_SIZE];
	enum openrt64_channel_result result;
	while ((result = openrt64_channel_receive(channel, client, frame)) != OPENRT64_CHANNEL_OK) {
		require(result == OPENRT64_CHANNEL_EMPTY, "invalid reply queue");
		require(now_ms() < deadline, "response timed out");
		pause_ms(1);
	}
	struct openrt64_message reply;
	require(openrt64_decode(&reply, frame) == 0 && reply.opcode == (reply_opcode | OPENRT64_RESPONSE) &&
		reply.sequence == message.sequence, "stale, malformed or out-of-order reply");
	return reply.value;
}

static uint32_t query(struct openrt64_channel *channel, struct openrt64_channel_client *client,
		      uint8_t opcode, uint32_t sequence)
{
	const struct openrt64_message message = { .opcode = opcode, .sequence = sequence };
	return exchange_request(channel, client, message, opcode);
}

static void fill_queues(struct openrt64_channel *channel, struct openrt64_channel_client *client)
{
	/* Eight queued replies, one pending reply and eight queued requests. */
	for (uint32_t sequence = 0; sequence < 2U * OPENRT64_RING_CAPACITY + 1U; ++sequence) {
		const struct openrt64_message message = { .opcode = OPENRT64_CLOCK_RATE, .sequence = sequence };
		send_when_ready(channel, client, &message);
	}
	const struct openrt64_message extra = { .opcode = OPENRT64_CLOCK_RATE, .sequence = 100U };
	require(send_request(channel, client, &extra) == OPENRT64_CHANNEL_FULL,
		"the request ring accepted a frame under backpressure");
	const uint32_t produced = __atomic_load_n(&channel->replies.produced, __ATOMIC_ACQUIRE);
	const uint32_t consumed = __atomic_load_n(&channel->replies.consumed, __ATOMIC_RELAXED);
	require(produced - consumed == OPENRT64_RING_CAPACITY, "reply ring was not full");
	printf("OPENRT64 IVSHMEM BACKPRESSURE PASS requests=%u replies=%u pending=1\n",
	       OPENRT64_RING_CAPACITY, produced - consumed);
	fflush(stdout);
}

static void verify_exchanges(struct openrt64_channel *channel, struct openrt64_channel_client *client,
			     const char *milestone)
{
	for (uint32_t sequence = 1000U; sequence < 1000U + EXCHANGES; ++sequence) {
		require(query(channel, client, OPENRT64_CLOCK_RATE, sequence) == TICK_RATE,
			"unexpected Zephyr tick rate");
	}
	const uint32_t before = query(channel, client, OPENRT64_RELEASE_COUNT, 2000U);
	pause_ms(150);
	const uint32_t after = query(channel, client, OPENRT64_RELEASE_COUNT, 2001U);
	require(after > before, "Zephyr release counter stalled during peer silence");
	printf("OPENRT64 IVSHMEM %s PASS epoch=%u ordered=%d releases_before=%u releases_after=%u\n",
	       milestone, client->epoch, EXCHANGES, before, after);
}

static void exercise_server_restart(struct openrt64_channel *channel)
{
	struct openrt64_channel_client client;
	require(openrt64_channel_connect(channel, &client) == OPENRT64_CHANNEL_OK &&
		client.epoch == 3U, "could not start pre-reboot session");
	fill_queues(channel, &client);

	const uint64_t deadline = now_ms() + 60000U;
	enum openrt64_channel_result result;
	const struct openrt64_message extra = { .opcode = OPENRT64_CLOCK_RATE, .sequence = 100U };
	while ((result = send_request(channel, &client, &extra)) !=
	       OPENRT64_CHANNEL_RECONNECT) {
		require(result == OPENRT64_CHANNEL_FULL || result == OPENRT64_CHANNEL_RESETTING,
			"stale session accepted a request or returned an invalid result");
		require(now_ms() < deadline, "server reboot did not invalidate the session");
		pause_ms(1);
	}
	uint8_t frame[OPENRT64_FRAME_SIZE];
	require(openrt64_channel_receive(channel, &client, frame) == OPENRT64_CHANNEL_RECONNECT,
		"old session could access queued replies after reboot");
	require(openrt64_channel_connect(channel, &client) == OPENRT64_CHANNEL_OK &&
		client.epoch == 4U, "could not reconnect after server reboot");
	verify_exchanges(channel, &client, "SERVER RESTART");
}

static void exercise_telemetry(struct openrt64_channel *channel)
{
	struct openrt64_channel_client client;
	require(openrt64_channel_connect(channel, &client) == OPENRT64_CHANNEL_OK,
		"could not connect for the telemetry check");
	require(query(channel, &client, OPENRT64_TELEMETRY_PERIOD, 3000U) == OPENRT64_TELEMETRY_DEFAULT_MS,
		"unexpected telemetry default");

	struct openrt64_message change = {
		.opcode = OPENRT64_SET_TELEMETRY_PERIOD,
		.sequence = 3001U,
		.value = OPENRT64_TELEMETRY_MAX_MS + 1U,
	};
	require(exchange_request(channel, &client, change, OPENRT64_SEMANTIC_ERROR) == 1U &&
		query(channel, &client, OPENRT64_TELEMETRY_PERIOD, 3002U) == OPENRT64_TELEMETRY_DEFAULT_MS,
		"invalid telemetry period changed the configuration");

	change.sequence = 3003U;
	change.value = OPENRT64_TELEMETRY_MIN_MS;
	require(exchange_request(channel, &client, change, change.opcode) == change.value,
		"valid telemetry period was rejected");
	/* Replace the client epoch while the same guest and timer stay active. */
	require(openrt64_channel_connect(channel, &client) == OPENRT64_CHANNEL_OK &&
		query(channel, &client, OPENRT64_TELEMETRY_PERIOD, 3004U) == change.value,
		"client reconnect lost the telemetry period");

	const uint32_t before = query(channel, &client, OPENRT64_TELEMETRY_COUNT, 3005U);
	pause_ms(150);
	const uint32_t after = query(channel, &client, OPENRT64_TELEMETRY_COUNT, 3006U);
	require(after != before, "telemetry count stalled during peer silence");
	change.sequence = 3007U;
	change.value = OPENRT64_TELEMETRY_DEFAULT_MS;
	require(exchange_request(channel, &client, change, change.opcode) == change.value &&
		query(channel, &client, OPENRT64_TELEMETRY_PERIOD, 3008U) == change.value,
		"could not restore the telemetry default");
	printf("OPENRT64 IVSHMEM TELEMETRY PASS epoch=%u samples=%u\n", client.epoch, after - before);
}

void exercise_ivshmem_peer(struct openrt64_channel *channel, enum ivshmem_peer_mode mode)
{
	if (mode == IVSHMEM_PEER_SERVER_RESTART) {
		exercise_server_restart(channel);
		return;
	}
	if (mode == IVSHMEM_PEER_TELEMETRY) {
		exercise_telemetry(channel);
		return;
	}

	require(mode == IVSHMEM_PEER_ORIGINAL || mode == IVSHMEM_PEER_REPLACEMENT, "unknown peer mode");
	const bool original = mode == IVSHMEM_PEER_ORIGINAL;
	struct openrt64_channel_client client;
	require(openrt64_channel_connect(channel, &client) == OPENRT64_CHANNEL_OK &&
		client.epoch == (original ? 1U : 2U), "could not start the expected session");
	if (original) {
		fill_queues(channel, &client);
	} else {
		verify_exchanges(channel, &client, "RESTART");
	}
}

#ifndef _WIN32
int main(int argc, char **argv)
{
	require(argc == 3, "expected backing file and init, original, replacement, server-restart or telemetry mode");
	const bool init = strcmp(argv[2], "init") == 0;
	const bool original = strcmp(argv[2], "original") == 0;
	const bool restart = strcmp(argv[2], "server-restart") == 0;
	const bool telemetry = strcmp(argv[2], "telemetry") == 0;
	require(init || original || restart || telemetry || strcmp(argv[2], "replacement") == 0, "unknown peer mode");
	const int fd = open(argv[1], O_RDWR);
	require(fd >= 0, "could not open backing file");
	struct stat info;
	require(fstat(fd, &info) == 0 && info.st_size >= OPENRT64_CHANNEL_BYTES, "backing file too small");
	struct openrt64_channel *channel =
		mmap(NULL, OPENRT64_CHANNEL_BYTES, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
	require(channel != MAP_FAILED, "could not map backing file");
	close(fd);
	if (init) {
		openrt64_channel_init(channel);
	} else {
		enum ivshmem_peer_mode mode = IVSHMEM_PEER_REPLACEMENT;
		if (original) {
			mode = IVSHMEM_PEER_ORIGINAL;
		} else if (restart) {
			mode = IVSHMEM_PEER_SERVER_RESTART;
		} else if (telemetry) {
			mode = IVSHMEM_PEER_TELEMETRY;
		}
		exercise_ivshmem_peer(channel, mode);
	}
	return EXIT_SUCCESS;
}
#endif
