/* SPDX-License-Identifier: MIT */
#include <stdbool.h>
#include <stdint.h>
#include <string.h>
#include <zephyr/kernel.h>
#include <zephyr/sys/atomic.h>
#include <zephyr/sys/printk.h>
#include <zephyr/sys/sys_io.h>

enum {
	SLOT_COUNT = 24,
	PERIOD_US = OPENRT64_PERIOD_US,
	PERIOD_TICKS = CONFIG_SYS_CLOCK_TICKS_PER_SEC * PERIOD_US / USEC_PER_SEC,
	NOMINAL_WORK_US = 20,
	OVERRUN_SLOT = 4,
	OVERRUN_US = 7 * PERIOD_US / 2,
	HIGH_PRIORITY = 1,
	MEDIUM_PRIORITY = 3,
	LOW_PRIORITY = 5,
	WORKER_COUNT = 3,
};

BUILD_ASSERT((CONFIG_SYS_CLOCK_TICKS_PER_SEC * PERIOD_US) % USEC_PER_SEC == 0,
	     "The release period must be an integer number of ticks");
BUILD_ASSERT(PERIOD_US > NOMINAL_WORK_US && PERIOD_TICKS > 0);
BUILD_ASSERT(!IS_ENABLED(CONFIG_SMP) && CONFIG_MP_MAX_NUM_CPUS == 1);
BUILD_ASSERT(HIGH_PRIORITY < CONFIG_MAIN_THREAD_PRIORITY &&
	     CONFIG_MAIN_THREAD_PRIORITY < MEDIUM_PRIORITY && MEDIUM_PRIORITY < LOW_PRIORITY);

enum slot_status { SLOT_COMPLETE, SLOT_LATE, SLOT_SKIPPED };

struct slot_trace {
	int64_t release;
	int64_t observed;
	int64_t finish;
	enum slot_status status;
};

static struct slot_trace trace[SLOT_COUNT];

bool interrupt_event_test(void);
bool fixed_memory_test(void);
bool queue_test(void);
bool shared_ring_test(void);
bool channel_restart_test(void);
bool watchdog_test(void);

static bool periodic_test(bool inject_overrun)
{
	const char *name = inject_overrun ? "overrun" : "nominal";
	const int64_t epoch = k_uptime_ticks() + 2 * PERIOD_TICKS;
	unsigned int late = 0;
	unsigned int skipped = 0;
	unsigned int early = 0;

	for (unsigned int slot = 0; slot < SLOT_COUNT; ++slot) {
		const int64_t release = epoch + slot * PERIOD_TICKS;
		const int64_t deadline = release + PERIOD_TICKS;

		if (k_uptime_ticks() < release) {
			k_sleep(K_TIMEOUT_ABS_TICKS(release));
		}
		const int64_t start = k_uptime_ticks();

		if (start >= deadline) {
			trace[slot] = (struct slot_trace){ release, start, 0, SLOT_SKIPPED };
			++skipped;
			continue;
		}
		if (start < release) {
			++early;
		}

		k_busy_wait(inject_overrun && slot == OVERRUN_SLOT ? OVERRUN_US : NOMINAL_WORK_US);
		const int64_t finish = k_uptime_ticks();
		const bool missed = finish > deadline;

		trace[slot] = (struct slot_trace){ release, start, finish, missed ? SLOT_LATE : SLOT_COMPLETE };
		late += missed;
	}

	/* Keep UART I/O outside the periodic workload. A skipped slot has no start or finish. */
	for (unsigned int slot = 0; slot < SLOT_COUNT; ++slot) {
		const struct slot_trace *entry = &trace[slot];

		if (entry->status == SLOT_SKIPPED) {
			printk("TRACE %s slot=%u release=%lld observed=%lld skipped\n", name, slot,
			       (long long)entry->release, (long long)entry->observed);
		} else {
			printk("TRACE %s slot=%u release=%lld start=%lld finish=%lld %s\n", name, slot,
			       (long long)entry->release, (long long)entry->observed,
			       (long long)entry->finish, entry->status == SLOT_LATE ? "late" : "complete");
		}
	}
	printk("COUNTS %s completed=%u late=%u skipped=%u early=%u\n", name,
	       SLOT_COUNT - late - skipped, late, skipped, early);

	if (!inject_overrun) {
		return late == 0 && skipped == 0 && early == 0;
	}
	return early == 0 && late == 1 && skipped == 2 &&
	       trace[OVERRUN_SLOT].status == SLOT_LATE &&
	       trace[OVERRUN_SLOT + 1].status == SLOT_SKIPPED &&
	       trace[OVERRUN_SLOT + 2].status == SLOT_SKIPPED;
}

static struct k_thread workers[WORKER_COUNT];
K_THREAD_STACK_ARRAY_DEFINE(worker_stacks, WORKER_COUNT, 2048);
K_SEM_DEFINE(preempt_gate, 0, 1);
K_SEM_DEFINE(mutex_ready, 0, 1);
K_SEM_DEFINE(release_owner, 0, 1);
K_MUTEX_DEFINE(shared_mutex);

enum worker_event {
	LOW_BEFORE_WAKE = 1,
	HIGH_PREEMPTED,
	LOW_RESUMED,
	BOOSTED_OWNER,
	HIGH_LOCKED,
	MEDIUM_RAN,
	OWNER_RESTORED,
};

static enum worker_event events[4];
static atomic_t event_count;
static atomic_t worker_failed;

static void record_event(enum worker_event event)
{
	const atomic_val_t index = atomic_inc(&event_count);

	if (index < (atomic_val_t)ARRAY_SIZE(events)) {
		events[index] = event;
	}
}

static void start_worker(unsigned int slot, k_thread_entry_t entry, int priority)
{
	k_thread_create(&workers[slot], worker_stacks[slot], K_THREAD_STACK_SIZEOF(worker_stacks[slot]),
			entry, NULL, NULL, NULL, K_PRIO_PREEMPT(priority), 0, K_NO_WAIT);
}

static bool check_workers(unsigned int count, const enum worker_event *expected, size_t expected_count)
{
	bool joined = true;

	for (unsigned int slot = 0; slot < count; ++slot) {
		if (k_thread_join(&workers[slot], K_MSEC(100)) != 0) {
			k_thread_abort(&workers[slot]);
			joined = false;
		}
	}
	printk("WORKERS events=%ld order=%d,%d,%d,%d error=%ld\n", (long)atomic_get(&event_count),
	       events[0], events[1], events[2], events[3], (long)atomic_get(&worker_failed));
	return joined && atomic_get(&worker_failed) == 0 &&
	       atomic_get(&event_count) == (atomic_val_t)expected_count &&
	       memcmp(events, expected, expected_count * sizeof(*events)) == 0;
}

static void preempt_high(void *a, void *b, void *c)
{
	ARG_UNUSED(a);
	ARG_UNUSED(b);
	ARG_UNUSED(c);
	if (k_sem_take(&preempt_gate, K_MSEC(100)) == 0) {
		record_event(HIGH_PREEMPTED);
	} else {
		atomic_set(&worker_failed, 1);
	}
}

static void preempt_low(void *a, void *b, void *c)
{
	ARG_UNUSED(a);
	ARG_UNUSED(b);
	ARG_UNUSED(c);
	record_event(LOW_BEFORE_WAKE);
	k_sem_give(&preempt_gate);
	record_event(LOW_RESUMED);
}

static bool preemption_test(void)
{
	const enum worker_event expected[] = { LOW_BEFORE_WAKE, HIGH_PREEMPTED, LOW_RESUMED };

	start_worker(0, preempt_high, HIGH_PRIORITY);
	start_worker(1, preempt_low, LOW_PRIORITY);
	return check_workers(2, expected, ARRAY_SIZE(expected));
}

static void mutex_owner(void *a, void *b, void *c)
{
	ARG_UNUSED(a);
	ARG_UNUSED(b);
	ARG_UNUSED(c);
	if (k_mutex_lock(&shared_mutex, K_NO_WAIT) != 0) {
		atomic_set(&worker_failed, 1);
		return;
	}
	k_sem_give(&mutex_ready);
	if (k_sem_take(&release_owner, K_MSEC(100)) != 0 ||
	    k_thread_priority_get(k_current_get()) != K_PRIO_PREEMPT(HIGH_PRIORITY)) {
		atomic_set(&worker_failed, 1);
	}
	record_event(BOOSTED_OWNER);
	k_mutex_unlock(&shared_mutex);
	if (k_thread_priority_get(k_current_get()) != K_PRIO_PREEMPT(LOW_PRIORITY)) {
		atomic_set(&worker_failed, 1);
	}
	record_event(OWNER_RESTORED);
}

static void mutex_waiter(void *a, void *b, void *c)
{
	ARG_UNUSED(a);
	ARG_UNUSED(b);
	ARG_UNUSED(c);
	if (k_mutex_lock(&shared_mutex, K_MSEC(100)) != 0) {
		atomic_set(&worker_failed, 1);
		return;
	}
	record_event(HIGH_LOCKED);
	k_mutex_unlock(&shared_mutex);
}

static void medium_worker(void *a, void *b, void *c)
{
	ARG_UNUSED(a);
	ARG_UNUSED(b);
	ARG_UNUSED(c);
	record_event(MEDIUM_RAN);
}

static bool priority_inheritance_test(void)
{
	const enum worker_event expected[] = { BOOSTED_OWNER, HIGH_LOCKED, MEDIUM_RAN, OWNER_RESTORED };

	memset(events, 0, sizeof(events));
	atomic_set(&event_count, 0);
	atomic_set(&worker_failed, 0);
	start_worker(0, mutex_owner, LOW_PRIORITY);
	if (k_sem_take(&mutex_ready, K_MSEC(100)) != 0) {
		k_thread_abort(&workers[0]);
		return false;
	}
	/* The high-priority thread blocks on the mutex before the coordinator runs again. */
	start_worker(1, mutex_waiter, HIGH_PRIORITY);
	const int inherited = k_thread_priority_get(&workers[0]);

	start_worker(2, medium_worker, MEDIUM_PRIORITY);
	k_sem_give(&release_owner);
	const bool order_ok = check_workers(3, expected, ARRAY_SIZE(expected));

	printk("MUTEX owner_priority_while_waiter_blocked=%d\n", inherited);
	return order_ok && inherited == K_PRIO_PREEMPT(HIGH_PRIORITY);
}

static bool report(const char *test, bool passed)
{
	printk("OPENRT64 %s %s\n", passed ? "PASS" : "FAIL", test);
	return passed;
}

int main(void)
{
	printk("OPENRT64 period_us=%d ticks_per_second=%d slots_per_test=%d\n",
	       PERIOD_US, CONFIG_SYS_CLOCK_TICKS_PER_SEC, SLOT_COUNT);
	bool passed = report("periodic_nominal", periodic_test(false));

	passed = report("periodic_overrun", periodic_test(true)) && passed;
	passed = report("preemption", preemption_test()) && passed;
	passed = report("priority_inheritance", priority_inheritance_test()) && passed;
	passed = report("interrupt_event", interrupt_event_test()) && passed;
	passed = report("fixed_memory", fixed_memory_test()) && passed;
	passed = report("bounded_queue", queue_test()) && passed;
	passed = report("shared_ring", shared_ring_test()) && passed;
	passed = report("channel_restart", channel_restart_test()) && passed;
	passed = report("watchdog", watchdog_test()) && passed;
	printk("OPENRT64 RESULT %s\n", passed ? "PASS" : "FAIL");

	/* Hand the result to the QEMU isa-debug-exit device. */
	sys_out32(passed ? 0x20 : 0x21, 0xf4);
	return 0;
}
