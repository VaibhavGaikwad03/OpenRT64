/* SPDX-License-Identifier: MIT */
#include <openrt64/wire.h>
#include <zephyr/drivers/uart.h>
#include <zephyr/kernel.h>
#include <zephyr/sys/atomic.h>

static const struct device *const control_uart = DEVICE_DT_GET(DT_NODELABEL(uart1));
static atomic_t releases;

static void count_release(struct k_timer *timer)
{
	ARG_UNUSED(timer);
	atomic_inc(&releases);
}

K_TIMER_DEFINE(release_timer, count_release, NULL);

static void respond(uint8_t frame[OPENRT64_FRAME_SIZE])
{
	struct openrt64_message message;
	if (openrt64_decode(&message, frame) != 0) {
		return;
	}

	if (message.value == 0U && message.opcode == OPENRT64_CLOCK_RATE) {
		message.value = CONFIG_SYS_CLOCK_TICKS_PER_SEC;
	} else if (message.value == 0U && message.opcode == OPENRT64_RELEASE_COUNT) {
		message.value = (uint32_t)atomic_get(&releases);
	} else {
		message.opcode = OPENRT64_SEMANTIC_ERROR;
		message.value = 1U;
	}
	message.opcode |= OPENRT64_RESPONSE;
	openrt64_encode(frame, &message);
	for (size_t offset = 0; offset < OPENRT64_FRAME_SIZE; ++offset) {
		uart_poll_out(control_uart, frame[offset]);
	}
}

int main(void)
{
	if (!device_is_ready(control_uart)) {
		return 1;
	}
	k_timer_start(&release_timer, K_MSEC(1), K_MSEC(1));
	printk("OPENRT64 CONTROL READY\n");

	uint8_t frame[OPENRT64_FRAME_SIZE];
	size_t offset = 0;
	for (;;) {
		/* One frame of work per batch. A silent peer cannot block the release timer. */
		while (offset < sizeof(frame) && uart_poll_in(control_uart, &frame[offset]) == 0) {
			++offset;
		}
		if (offset == sizeof(frame)) {
			respond(frame);
			offset = 0;
		}
		k_sleep(K_TICKS(1));
	}
}
