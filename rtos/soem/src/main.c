/* SPDX-License-Identifier: MIT */
#include <soem/soem.h>
#include <zephyr/kernel.h>
#include <zephyr/sys/printk.h>
#include <zephyr/sys/sys_io.h>

enum {
	REPLY_TIMEOUT_US = 250000,
	LOSS_TIMEOUT_US = 80000,
	UNTOUCHED = 0x5a5a,
};

static ecx_contextt context;

static bool check_read(const char *name, int timeout_us, int expected_wkc, uint16 expected_status,
		       unsigned int expected_rejections)
{
	uint16 status = UNTOUCHED;
	const unsigned int before = context.port.rejected_frames;
	const int64_t start = k_uptime_ticks();
	const int wkc = ecx_BRD(&context.port, 0, ECT_REG_ALSTAT, sizeof(status), &status, timeout_us);
	const uint64_t elapsed_us = k_ticks_to_us_floor64(k_uptime_ticks() - start);
	const unsigned int rejected = context.port.rejected_frames - before;
	status = etohs(status);
	printk("SOEM %s working_counter=%d al_status=0x%04x elapsed_us=%llu rejected_frames=%u\n",
	       name, wkc, (unsigned int)status, (unsigned long long)elapsed_us, rejected);
	return wkc == expected_wkc && status == expected_status && rejected == expected_rejections &&
	       (wkc >= 0 || elapsed_us >= (uint64_t)timeout_us);
}

static bool test_soem(void)
{
	if (!ecx_init(&context, "default") || context.mbxpool.mbxmutex == NULL) {
		printk("SOEM could not initialize the lab interface\n");
		ecx_close(&context);
		return false;
	}
	/* QEMU 10.0.2's e1000 holds RX for 1 s after enabling receive. */
	k_msleep(1100);
	const bool valid = check_read("valid", REPLY_TIMEOUT_US, 1, 0x0002, 0);
	const bool silent = check_read("silent", LOSS_TIMEOUT_US, EC_NOFRAME, UNTOUCHED, 0);
	const bool stale = check_read("stale", LOSS_TIMEOUT_US, EC_NOFRAME, UNTOUCHED, 2);
	const bool recovery = check_read("recovery", REPLY_TIMEOUT_US, 2, 0x0004, 0);
	ecx_close(&context);
	return valid && silent && stale && recovery;
}

int main(void)
{
	const bool passed = test_soem();
	printk("OPENRT64 SOEM %s\n", passed ? "PASS" : "FAIL");
	sys_out32(passed ? 0x20 : 0x21, 0xf4);
	return 0;
}
