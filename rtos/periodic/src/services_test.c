/* SPDX-License-Identifier: MIT */
#include <errno.h>
#include <openrt64/channel.h>
#include <openrt64/watchdog.h>
#include <string.h>
#include <zephyr/sys/atomic.h>
#include <zephyr/sys/printk.h>

enum {
	BLOCK_COUNT = 4,
	BLOCK_SIZE = 64,
	MESSAGE_CAPACITY = 4,
	IRQ_EVENT = BIT(0),
	THREAD_EVENT = BIT(1),
	WATCHDOG_WINDOW = 60,
};

K_MEM_SLAB_DEFINE_STATIC(pool, BLOCK_SIZE, BLOCK_COUNT, BLOCK_SIZE);
K_MSGQ_DEFINE(bounded_queue, sizeof(uint32_t), MESSAGE_CAPACITY, __alignof__(uint32_t));
K_EVENT_DEFINE(io_events);
static atomic_t event_from_isr;

static void post_timer_event(struct k_timer *timer)
{
	ARG_UNUSED(timer);
	atomic_set(&event_from_isr, k_is_in_isr());
	k_event_post(&io_events, IRQ_EVENT);
}

K_TIMER_DEFINE(io_timer, post_timer_event, NULL);

bool interrupt_event_test(void)
{
	const uint32_t mask = IRQ_EVENT | THREAD_EVENT;
	k_event_post(&io_events, THREAD_EVENT);
	const uint32_t premature = k_event_wait_all(&io_events, mask, false, K_NO_WAIT);
	k_timer_start(&io_timer, K_TICKS(4), K_NO_WAIT);
	const uint32_t received = k_event_wait_all_safe(&io_events, mask, false, K_MSEC(50));
	const uint32_t remaining = k_event_wait(&io_events, mask, false, K_NO_WAIT);
	const bool in_isr = atomic_get(&event_from_isr) != 0;
	printk("EVENT early=%u received=%u remaining=%u isr=%d\n",
	       premature, received, remaining, in_isr);
	return premature == 0U && received == mask && remaining == 0U && in_isr;
}

bool fixed_memory_test(void)
{
	void *blocks[BLOCK_COUNT];
	unsigned int count = 0;
	bool valid = true;

	for (; count < ARRAY_SIZE(blocks); ++count) {
		if (k_mem_slab_alloc(&pool, &blocks[count], K_NO_WAIT) != 0) {
			break;
		}
		valid = valid && ((uintptr_t)blocks[count] % BLOCK_SIZE == 0U);
		for (unsigned int previous = 0; previous < count; ++previous) {
			valid = valid && blocks[count] != blocks[previous];
		}
	}

	void *extra;
	const int full = k_mem_slab_alloc(&pool, &extra, K_NO_WAIT);
	if (full == 0) {
		k_mem_slab_free(&pool, extra);
	}
	const unsigned int allocated = count;
	bool reused = false;
	if (count > 0U) {
		void *released = blocks[--count];
		k_mem_slab_free(&pool, released);
		if (k_mem_slab_alloc(&pool, &extra, K_NO_WAIT) == 0) {
			reused = extra == released;
			k_mem_slab_free(&pool, extra);
		}
	}
	while (count > 0U) {
		k_mem_slab_free(&pool, blocks[--count]);
	}
	const unsigned int used = k_mem_slab_num_used_get(&pool);
	printk("SLAB allocated=%u full=%d reused=%d used=%u valid=%d\n",
	       allocated, full, reused, used, valid);
	return valid && allocated == BLOCK_COUNT && full == -ENOMEM && reused && used == 0U;
}

bool queue_test(void)
{
	uint32_t value;
	bool passed = true;
	for (uint32_t index = 0; index < MESSAGE_CAPACITY; ++index) {
		passed = (k_msgq_put(&bounded_queue, &index, K_NO_WAIT) == 0) && passed;
	}
	const uint32_t wrap_value = MESSAGE_CAPACITY;
	const int full = k_msgq_put(&bounded_queue, &wrap_value, K_NO_WAIT);
	passed = (k_msgq_get(&bounded_queue, &value, K_NO_WAIT) == 0 && value == 0U) && passed;
	passed = (k_msgq_put(&bounded_queue, &wrap_value, K_NO_WAIT) == 0) && passed;
	for (uint32_t expected = 1; expected <= wrap_value; ++expected) {
		passed = (k_msgq_get(&bounded_queue, &value, K_NO_WAIT) == 0 && value == expected) &&
			 passed;
	}
	const int empty = k_msgq_get(&bounded_queue, &value, K_NO_WAIT);
	printk("QUEUE full=%d empty=%d fifo_and_wrap=%d\n", full, empty, passed);
	return passed && full == -ENOMSG && empty == -ENOMSG;
}

bool shared_ring_test(void)
{
	static _Alignas(OPENRT64_RING_ALIGNMENT) struct openrt64_ring ring;
	struct openrt64_message msg = { .opcode = OPENRT64_CLOCK_RATE, .value = 1234U };
	uint8_t frame[OPENRT64_FRAME_SIZE];
	openrt64_ring_init(&ring);
	const bool empty = openrt64_ring_pop(&ring, frame) == OPENRT64_RING_EMPTY;

	/* Seed an empty ring near wrap while neither endpoint is active. */
	ring.produced = ring.consumed = UINT32_MAX - 3U;
	bool passed = true;
	for (uint32_t index = 0; index < OPENRT64_RING_CAPACITY; ++index) {
		msg.sequence = index;
		openrt64_encode(frame, &msg);
		passed = openrt64_ring_push(&ring, frame) == OPENRT64_RING_OK && passed;
	}
	const bool full = openrt64_ring_push(&ring, frame) == OPENRT64_RING_FULL;
	for (uint32_t index = 0; index < OPENRT64_RING_CAPACITY; ++index) {
		passed = (openrt64_ring_pop(&ring, frame) == OPENRT64_RING_OK &&
			  openrt64_decode(&msg, frame) == 0 &&
			  msg.sequence == index && msg.opcode == OPENRT64_CLOCK_RATE &&
			  msg.value == 1234U) && passed;
	}
	const bool wrapped = ring.produced == 4U && ring.consumed == 4U;
	++ring.consumed;
	const bool invalid = openrt64_ring_pop(&ring, frame) == OPENRT64_RING_INVALID &&
			     openrt64_ring_push(&ring, frame) == OPENRT64_RING_INVALID;
	printk("RING empty=%d full=%d wrapped=%d bounded_invalid=%d fifo=%d\n",
	       empty, full, wrapped, invalid, passed);
	return empty && full && wrapped && invalid && passed;
}

bool channel_restart_test(void)
{
	static _Alignas(OPENRT64_CHANNEL_ALIGNMENT) struct openrt64_channel channel;
	struct openrt64_channel_client original, replacement;
	struct openrt64_message request = { .opcode = OPENRT64_CLOCK_RATE, .sequence = 1U };
	uint8_t sent[OPENRT64_FRAME_SIZE], received[OPENRT64_FRAME_SIZE];
	uint32_t epoch, previous;

	openrt64_channel_init(&channel);
	openrt64_encode(sent, &request);
	if (openrt64_channel_connect(&channel, &original) != OPENRT64_CHANNEL_OK ||
	    openrt64_channel_send(&channel, &original, sent) != OPENRT64_CHANNEL_RESETTING ||
	    openrt64_channel_poll(&channel, received, &previous) != OPENRT64_CHANNEL_RESETTING ||
	    openrt64_channel_send(&channel, &original, sent) != OPENRT64_CHANNEL_OK ||
	    openrt64_channel_poll(&channel, received, &previous) != OPENRT64_CHANNEL_OK ||
	    memcmp(sent, received, sizeof(sent)) != 0 || previous != 1U) {
		return false;
	}

	for (size_t slot = 0; slot < OPENRT64_RING_CAPACITY; ++slot) {
		if (openrt64_channel_send(&channel, &original, sent) != OPENRT64_CHANNEL_OK ||
		    openrt64_channel_reply(&channel, previous, sent) != OPENRT64_CHANNEL_OK) {
			return false;
		}
	}
	if (openrt64_channel_send(&channel, &original, sent) != OPENRT64_CHANNEL_FULL ||
	    openrt64_channel_reply(&channel, previous, sent) != OPENRT64_CHANNEL_FULL ||
	    openrt64_channel_connect(&channel, &replacement) != OPENRT64_CHANNEL_OK ||
	    openrt64_channel_reply(&channel, previous, sent) != OPENRT64_CHANNEL_RESETTING) {
		return false;
	}

	for (size_t slot = 0; slot < OPENRT64_RING_CAPACITY; ++slot) {
		if (openrt64_channel_poll(&channel, received, &epoch) != OPENRT64_CHANNEL_RESETTING ||
		    openrt64_channel_receive(&channel, &replacement, received) !=
			    OPENRT64_CHANNEL_RESETTING) {
			return false;
		}
	}
	request.sequence = 2U;
	openrt64_encode(sent, &request);
	if (openrt64_channel_poll(&channel, received, &epoch) != OPENRT64_CHANNEL_RESETTING ||
	    openrt64_channel_poll(&channel, received, &epoch) != OPENRT64_CHANNEL_EMPTY ||
	    openrt64_channel_receive(&channel, &replacement, received) != OPENRT64_CHANNEL_EMPTY ||
	    openrt64_channel_send(&channel, &original, sent) != OPENRT64_CHANNEL_RESETTING ||
	    openrt64_channel_send(&channel, &replacement, sent) != OPENRT64_CHANNEL_OK ||
	    openrt64_channel_poll(&channel, received, &epoch) != OPENRT64_CHANNEL_OK ||
	    memcmp(sent, received, sizeof(sent)) != 0 || epoch != 2U ||
	    openrt64_channel_reply(&channel, previous, sent) != OPENRT64_CHANNEL_RESETTING ||
	    openrt64_channel_reply(&channel, epoch, sent) != OPENRT64_CHANNEL_OK ||
	    openrt64_channel_receive(&channel, &replacement, received) != OPENRT64_CHANNEL_OK ||
	    memcmp(sent, received, sizeof(sent)) != 0) {
		return false;
	}

	/* Seed the exhausted epoch with both endpoints stopped. */
	channel.requested_epoch = UINT32_MAX;
	return openrt64_channel_connect(&channel, &replacement) == OPENRT64_CHANNEL_INVALID;
}

static struct openrt64_watchdog watchdog;
static struct k_thread hog_thread;
K_THREAD_STACK_DEFINE(hog_stack, 2048);
static atomic_t hog_started;
static atomic_t hog_done;

static void hog_cpu(void *a, void *b, void *c)
{
	ARG_UNUSED(a);
	ARG_UNUSED(b);
	ARG_UNUSED(c);

	atomic_set(&hog_started, 1);
	k_busy_wait(15000);
	atomic_set(&hog_done, 1);
}

bool watchdog_test(void)
{
	const int invalid = openrt64_watchdog_arm(&watchdog, 0);
	const int armed = openrt64_watchdog_arm(&watchdog, WATCHDOG_WINDOW);
	if (armed != 0) {
		return false;
	}
	const int64_t original = watchdog.deadline;
	k_sleep(K_TIMEOUT_ABS_TICKS(original - WATCHDOG_WINDOW / 2));
	const int fed = openrt64_watchdog_feed(&watchdog);
	const int64_t extended = watchdog.deadline;
	k_sleep(K_TIMEOUT_ABS_TICKS(original + 1));
	const int early = openrt64_watchdog_wait(&watchdog, K_NO_WAIT);
	k_thread_create(&hog_thread, hog_stack, K_THREAD_STACK_SIZEOF(hog_stack),
			hog_cpu, NULL, NULL, NULL, K_PRIO_PREEMPT(CONFIG_MAIN_THREAD_PRIORITY + 1),
			0, K_NO_WAIT);
	const int expired = openrt64_watchdog_wait(&watchdog, K_MSEC(50));
	const int64_t observed = k_uptime_ticks();
	const bool preempted = atomic_get(&hog_started) && !atomic_get(&hog_done);
	const int rejected = openrt64_watchdog_feed(&watchdog);
	const int duplicate = openrt64_watchdog_wait(&watchdog, K_NO_WAIT);
	k_thread_abort(&hog_thread);
	printk("WATCHDOG invalid=%d fed=%d early=%d expiry=%d dispatch_ticks=%lld "
	       "preempted=%d rejected=%d duplicate=%d\n",
	       invalid, fed, early, expired, (long long)(observed - extended), preempted,
	       rejected, duplicate);
	return invalid == -EINVAL && fed == 0 && extended > original && early == -EBUSY &&
	       expired == 0 && observed >= extended && preempted && rejected == -ETIMEDOUT &&
	       duplicate == -EBUSY;
}
