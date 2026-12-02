/* SPDX-License-Identifier: MIT */
#include <zephyr/kernel.h>
#include <soem/soem.h>

/* One pool mutex and one queue mutex per group in the lab's single context. */
K_MEM_SLAB_DEFINE_STATIC(mailbox_mutexes, sizeof(struct k_mutex), 1 + EC_MAXGROUP,
			  __alignof__(struct k_mutex));

void osal_get_monotonic_time(ec_timet *time)
{
	const uint64_t now_us = k_ticks_to_us_floor64(k_uptime_ticks());
	osal_timespec_from_usec(now_us, time);
}

ec_timet osal_current_time(void)
{
	/* The lab has no wall clock. Timestamp SOEM diagnostics with guest uptime. */
	ec_timet time;
	osal_get_monotonic_time(&time);
	return time;
}

void osal_timer_start(osal_timert *timer, uint32 timeout_us)
{
	ec_timet now, duration;
	osal_get_monotonic_time(&now);
	osal_timespec_from_usec(timeout_us, &duration);
	osal_timespecadd(&now, &duration, &timer->stop_time);
}

boolean osal_timer_is_expired(osal_timert *timer)
{
	ec_timet now;
	osal_get_monotonic_time(&now);
	return osal_timespeccmp(&now, &timer->stop_time, >=);
}

int osal_usleep(uint32 usec)
{
	return k_sleep(K_USEC(usec)) == 0 ? 0 : -1;
}

void *osal_mutex_create(void)
{
	void *storage;
	if (k_mem_slab_alloc(&mailbox_mutexes, &storage, K_NO_WAIT) != 0) {
		return NULL;
	}
	k_mutex_init(storage);
	return storage;
}

void osal_mutex_destroy(void *mutex)
{
	if (mutex != NULL) {
		k_mem_slab_free(&mailbox_mutexes, mutex);
	}
}

void osal_mutex_lock(void *mutex)
{
	k_mutex_lock(mutex, K_FOREVER);
}

void osal_mutex_unlock(void *mutex)
{
	k_mutex_unlock(mutex);
}
