/* SPDX-License-Identifier: MIT */
#define _POSIX_C_SOURCE 200809L
#include <openrt64/channel.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

enum { EXCHANGES = 256, TICK_RATE = 10000, IO_TIMEOUT_SECONDS = 15 };

static void require(bool passed, const char *message)
{
	if (!passed) {
		fprintf(stderr, "IVSHMEM FAIL: %s\n", message);
		exit(EXIT_FAILURE);
	}
}

static uint64_t now_ns(void)
{
	struct timespec stamp;
	require(clock_gettime(CLOCK_MONOTONIC, &stamp) == 0, "clock_gettime");
	return (uint64_t)stamp.tv_sec * 1000000000U + (uint64_t)stamp.tv_nsec;
}

static enum openrt64_channel_result send(struct openrt64_channel *channel,
					 struct openrt64_channel_client *client,
					 uint8_t opcode, uint32_t sequence)
{
	const struct openrt64_message message = { .opcode = opcode, .sequence = sequence };
	uint8_t frame[OPENRT64_FRAME_SIZE];
	openrt64_encode(frame, &message);
	return openrt64_channel_send(channel, client, frame);
}

static void send_when_ready(struct openrt64_channel *channel,
			    struct openrt64_channel_client *client, uint8_t opcode, uint32_t sequence)
{
	const uint64_t deadline = now_ns() + IO_TIMEOUT_SECONDS * UINT64_C(1000000000);
	const struct timespec pause = { .tv_nsec = 1000000 };
	enum openrt64_channel_result result;
	while ((result = send(channel, client, opcode, sequence)) != OPENRT64_CHANNEL_OK) {
		require(result == OPENRT64_CHANNEL_FULL || result == OPENRT64_CHANNEL_RESETTING,
			"invalid request queue");
		require(now_ns() < deadline, "request submission timed out");
		nanosleep(&pause, NULL);
	}
}

static uint32_t query(struct openrt64_channel *channel, struct openrt64_channel_client *client,
		      uint8_t opcode, uint32_t sequence)
{
	send_when_ready(channel, client, opcode, sequence);
	const uint64_t deadline = now_ns() + IO_TIMEOUT_SECONDS * UINT64_C(1000000000);
	const struct timespec pause = { .tv_nsec = 1000000 };
	uint8_t frame[OPENRT64_FRAME_SIZE];
	enum openrt64_channel_result result;
	while ((result = openrt64_channel_receive(channel, client, frame)) != OPENRT64_CHANNEL_OK) {
		require(result == OPENRT64_CHANNEL_EMPTY, "invalid reply queue");
		require(now_ns() < deadline, "response timed out");
		nanosleep(&pause, NULL);
	}
	struct openrt64_message reply;
	require(openrt64_decode(&reply, frame) == 0 && reply.opcode == (opcode | OPENRT64_RESPONSE) &&
		reply.sequence == sequence, "stale, malformed or out-of-order reply");
	return reply.value;
}

int main(int argc, char **argv)
{
	require(argc == 3, "expected backing file and init, original or replacement mode");
	const bool init = strcmp(argv[2], "init") == 0;
	const bool original = strcmp(argv[2], "original") == 0;
	require(init || original || strcmp(argv[2], "replacement") == 0, "unknown peer mode");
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
		return EXIT_SUCCESS;
	}

	struct openrt64_channel_client client;
	require(openrt64_channel_connect(channel, &client) == OPENRT64_CHANNEL_OK &&
		client.epoch == (original ? 1U : 2U), "could not start the expected session");
	if (original) {
		/* Eight queued replies, one pending reply and eight queued requests. */
		for (uint32_t sequence = 0; sequence < 2U * OPENRT64_RING_CAPACITY + 1U; ++sequence) {
			send_when_ready(channel, &client, OPENRT64_CLOCK_RATE, sequence);
		}
		require(send(channel, &client, OPENRT64_CLOCK_RATE, 100U) == OPENRT64_CHANNEL_FULL,
			"the request ring accepted a frame under backpressure");
		const uint32_t produced = __atomic_load_n(&channel->replies.produced, __ATOMIC_ACQUIRE);
		const uint32_t consumed = __atomic_load_n(&channel->replies.consumed, __ATOMIC_RELAXED);
		require(produced - consumed == OPENRT64_RING_CAPACITY, "reply ring was not full");
		printf("OPENRT64 IVSHMEM BACKPRESSURE PASS requests=%u replies=%u pending=1\n",
		       OPENRT64_RING_CAPACITY, produced - consumed);
	} else {
		for (uint32_t sequence = 1000U; sequence < 1000U + EXCHANGES; ++sequence) {
			require(query(channel, &client, OPENRT64_CLOCK_RATE, sequence) == TICK_RATE,
				"unexpected Zephyr tick rate");
		}
		const uint32_t before = query(channel, &client, OPENRT64_RELEASE_COUNT, 2000U);
		const struct timespec silence = { .tv_nsec = 150000000 };
		nanosleep(&silence, NULL);
		const uint32_t after = query(channel, &client, OPENRT64_RELEASE_COUNT, 2001U);
		require(after > before, "Zephyr release counter stalled during peer silence");
		printf("OPENRT64 IVSHMEM RESTART PASS epoch=%u ordered=%d releases_before=%u releases_after=%u\n",
		       client.epoch, EXCHANGES, before, after);
	}
	return EXIT_SUCCESS;
}
