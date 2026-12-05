/* SPDX-License-Identifier: MIT */
#include <openrt64/wire.h>
#include <zephyr/drivers/uart.h>
#include <zephyr/kernel.h>
#include <zephyr/sys/atomic.h>

#ifdef CONFIG_IVSHMEM
#include <openrt64/channel.h>
#include <zephyr/drivers/virtualization/ivshmem.h>
#else
static const struct device *const control_uart = DEVICE_DT_GET(DT_NODELABEL(uart1));
#endif
static atomic_t releases;
static atomic_t telemetry_samples;
static uint32_t telemetry_period_ms = OPENRT64_TELEMETRY_DEFAULT_MS;

static void count_release(struct k_timer *timer)
{
	ARG_UNUSED(timer);
	atomic_inc(&releases);
}

K_TIMER_DEFINE(release_timer, count_release, NULL);

static void count_telemetry(struct k_timer *timer)
{
	ARG_UNUSED(timer);
	atomic_inc(&telemetry_samples);
}

K_TIMER_DEFINE(telemetry_timer, count_telemetry, NULL);

static void start_timers(void)
{
	k_timer_start(&release_timer, K_MSEC(1), K_MSEC(1));
	k_timer_start(&telemetry_timer, K_MSEC(telemetry_period_ms), K_MSEC(telemetry_period_ms));
}

static bool handle_command(struct openrt64_message *message)
{
	if (message->opcode == OPENRT64_SET_TELEMETRY_PERIOD) {
		const uint32_t period = message->value;
		if (period < OPENRT64_TELEMETRY_MIN_MS || period > OPENRT64_TELEMETRY_MAX_MS) {
			return false;
		}
		if (period != telemetry_period_ms) {
			k_timer_start(&telemetry_timer, K_MSEC(period), K_MSEC(period));
			telemetry_period_ms = period;
		}
		return true;
	}
	if (message->value != 0U) {
		return false;
	}

	switch (message->opcode) {
	case OPENRT64_CLOCK_RATE:
		message->value = CONFIG_SYS_CLOCK_TICKS_PER_SEC;
		return true;
	case OPENRT64_RELEASE_COUNT:
		message->value = (uint32_t)atomic_get(&releases);
		return true;
	case OPENRT64_TELEMETRY_PERIOD:
		message->value = telemetry_period_ms;
		return true;
	case OPENRT64_TELEMETRY_COUNT:
		message->value = (uint32_t)atomic_get(&telemetry_samples);
		return true;
	default:
		return false;
	}
}

static bool prepare_reply(uint8_t frame[OPENRT64_FRAME_SIZE])
{
	struct openrt64_message message;
	if (openrt64_decode(&message, frame) != 0) {
		return false;
	}

	if (!handle_command(&message)) {
		message.opcode = OPENRT64_SEMANTIC_ERROR;
		message.value = 1U;
	}
	message.opcode |= OPENRT64_RESPONSE;
	openrt64_encode(frame, &message);
	return true;
}

#ifdef CONFIG_IVSHMEM
int main(void)
{
	const struct device *const device = DEVICE_DT_GET_ONE(qemu_ivshmem);
	if (!device_is_ready(device)) {
		printk("OPENRT64 IVSHMEM UNAVAILABLE\n");
		return 1;
	}

	uintptr_t base = 0;
	const size_t size = ivshmem_get_mem(device, &base);
	if (size < OPENRT64_CHANNEL_BYTES || base == 0U || base % OPENRT64_CHANNEL_ALIGNMENT != 0U) {
		printk("OPENRT64 IVSHMEM INVALID MAPPING bytes=%zu\n", size);
		return 1;
	}

	struct openrt64_channel *const channel = (struct openrt64_channel *)base;
	openrt64_channel_start_server(channel);
	start_timers();
	printk("OPENRT64 IVSHMEM READY bytes=%zu\n", size);

	uint8_t frame[OPENRT64_FRAME_SIZE];
	uint32_t epoch;
	bool pending = false;
	for (;;) {
		if (!pending) {
			pending = openrt64_channel_poll(channel, frame, &epoch) == OPENRT64_CHANNEL_OK;
		}
		if (pending) {
			/* Hold the request until a reply can fit. Reconnect drops held work. */
			const enum openrt64_channel_result result = openrt64_channel_check_reply_space(channel, epoch);
			if (result == OPENRT64_CHANNEL_OK && prepare_reply(frame)) {
				/* A concurrent epoch change can still invalidate the acknowledgment. */
				openrt64_channel_reply(channel, epoch, frame);
			}
			pending = result == OPENRT64_CHANNEL_FULL;
		}
		k_sleep(K_TICKS(1));
	}
}
#else
int main(void)
{
	if (!device_is_ready(control_uart)) {
		return 1;
	}
	start_timers();
	printk("OPENRT64 CONTROL READY\n");

	uint8_t frame[OPENRT64_FRAME_SIZE];
	size_t offset = 0;
	for (;;) {
		/* One frame of work per batch. A silent peer cannot block the release timer. */
		while (offset < sizeof(frame) && uart_poll_in(control_uart, &frame[offset]) == 0) {
			++offset;
		}
		if (offset == sizeof(frame)) {
			if (prepare_reply(frame)) {
				for (size_t index = 0; index < sizeof(frame); ++index) {
					uart_poll_out(control_uart, frame[index]);
				}
			}
			offset = 0;
		}
		k_sleep(K_TICKS(1));
	}
}
#endif
