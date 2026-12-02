/* SPDX-License-Identifier: MIT */
#ifndef OPENRT64_WATCHDOG_H
#define OPENRT64_WATCHDOG_H

#include <stdint.h>
#include <zephyr/kernel.h>

#ifdef __cplusplus
extern "C" {
#endif

/* Caller-provided storage remains valid for the lifetime of the watchdog. */
struct openrt64_watchdog {
	struct k_timer timer;
	struct k_sem fault;
	int64_t deadline;
	uint32_t window_ticks;
};

/* Arm once on a single-vCPU RTOS. Returns -EINVAL for a zero window. */
int openrt64_watchdog_arm(struct openrt64_watchdog *watchdog, uint32_t window_ticks);

/* Call from the monitored thread after completing healthy work.
 * A heartbeat at or after the deadline returns -ETIMEDOUT.
 */
int openrt64_watchdog_feed(struct openrt64_watchdog *watchdog);

/* One supervisor may consume the expiry notification. Expiry stays latched. */
int openrt64_watchdog_wait(struct openrt64_watchdog *watchdog, k_timeout_t timeout);

#ifdef __cplusplus
}
#endif

#endif
