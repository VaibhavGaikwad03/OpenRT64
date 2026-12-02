/* SPDX-License-Identifier: MIT */
#include <errno.h>
#include <openrt64/watchdog.h>

BUILD_ASSERT(!IS_ENABLED(CONFIG_SMP) && CONFIG_TIMEOUT_64BIT,
	     "The watchdog uses single-CPU IRQ serialization and absolute ticks");

static void watchdog_expire(struct k_timer *timer)
{
	struct openrt64_watchdog *watchdog = CONTAINER_OF(timer, struct openrt64_watchdog, timer);

	/* No logging, allocation, or application callbacks in the timer interrupt. */
	k_sem_give(&watchdog->fault);
}

static void set_deadline(struct openrt64_watchdog *watchdog, int64_t now)
{
	watchdog->deadline = now + watchdog->window_ticks;
	k_timer_start(&watchdog->timer, K_TIMEOUT_ABS_TICKS(watchdog->deadline), K_NO_WAIT);
}

int openrt64_watchdog_arm(struct openrt64_watchdog *watchdog, uint32_t window_ticks)
{
	if (window_ticks == 0U) {
		return -EINVAL;
	}

	k_sem_init(&watchdog->fault, 0, 1);
	k_timer_init(&watchdog->timer, watchdog_expire, NULL);
	watchdog->window_ticks = window_ticks;
	const unsigned int key = irq_lock();
	set_deadline(watchdog, k_uptime_ticks());
	irq_unlock(key);
	return 0;
}

int openrt64_watchdog_feed(struct openrt64_watchdog *watchdog)
{
	const unsigned int key = irq_lock();
	const int64_t now = k_uptime_ticks();
	const bool missed = now >= watchdog->deadline;

	if (!missed) {
		set_deadline(watchdog, now);
	}
	irq_unlock(key);
	return missed ? -ETIMEDOUT : 0;
}

int openrt64_watchdog_wait(struct openrt64_watchdog *watchdog, k_timeout_t timeout)
{
	return k_sem_take(&watchdog->fault, timeout);
}
