/* SPDX-License-Identifier: MIT */
#include <cpuid.h>
#include <errno.h>
#include <soem/soem.h>
#include <zephyr/kernel.h>
#if OPENRT64_SOEM_TX_POOL_TEST
/* Zephyr's IPv4-disabled helpers leave parameters unused. */
#pragma GCC diagnostic push
#pragma GCC diagnostic ignored "-Wunused-parameter"
#include <zephyr/net/net_pkt.h>
#pragma GCC diagnostic pop
#endif
#include <zephyr/sys/byteorder.h>
#include <zephyr/sys/printk.h>
#include <zephyr/sys/sys_io.h>

enum {
	REPLY_TIMEOUT_US = 250000,
	LOSS_TIMEOUT_US = 80000,
	UNTOUCHED = 0x5a5a,
	PDO_EXPECTED_WKC = 3,
	PDO_SESSION_OFFSET = 1,
	PDO_SEQUENCE_OFFSET = PDO_SESSION_OFFSET + sizeof(uint64_t),
	PDO_CHANNEL_BYTES = PDO_SEQUENCE_OFFSET + sizeof(uint64_t),
	PDO_REPEATED_CYCLES = OPENRT64_SOEM_TIMING ? 24 : 256,
	PDO_LOSS_LIMIT = 3,
	PDO_SAFE_OUTPUT = 0,
	PDO_SAFE_INPUT = 0xa5,
	PDO_PRIME_ATTEMPTS = 2,
	PDO_SESSION_ATTEMPTS = 10,
	AL_SM_WATCHDOG = 0x001b,
	PDO_PERIOD_US = OPENRT64_SOEM_PERIOD_US,
	PDO_PERIOD_TICKS = CONFIG_SYS_CLOCK_TICKS_PER_SEC * PDO_PERIOD_US / USEC_PER_SEC,
	PDO_JITTER_LIMIT_NS = PDO_PERIOD_US == 100 ? 1000 : 10000,
	PDO_WAIT_GUARD_US = 2 * USEC_PER_SEC / CONFIG_SYS_CLOCK_TICKS_PER_SEC,
	PDO_RECOVERY_BUDGET_US = 20000,
	PDO_TIMING_SLOTS = 64,
	PDO_WARMUP_EXCHANGES = 3,
	PDO_WARMUP_BUDGET_US = 2000,
	PDO_OVERRUN_SLOT = 8,
	PDO_OVERRUN_US = 2 * PDO_PERIOD_US,
	PDO_REUSE_TEST_HOLDOFF_US = 2 * USEC_PER_SEC,
};

BUILD_ASSERT(!OPENRT64_SOEM_TIMING ||
	     ((PDO_PERIOD_US == 100 || PDO_PERIOD_US == 1000) && PDO_PERIOD_TICKS > 2 &&
	      IS_ENABLED(CONFIG_HPET_TIMER) && IS_ENABLED(CONFIG_TICKLESS_KERNEL) &&
	      IS_ENABLED(CONFIG_TIMEOUT_64BIT) &&
	      (CONFIG_SYS_CLOCK_TICKS_PER_SEC * PDO_PERIOD_US) % USEC_PER_SEC == 0));

static ecx_contextt context;
/* Each direction has a value byte, a boot session and a sequence in little-endian order. */
static uint8_t io_map[2 * PDO_CHANNEL_BYTES];
static uint64_t pdo_session;
static uint64_t pdo_sequence;
static unsigned int pdo_session_mismatches;
static unsigned int pdo_sequence_mismatches;

struct pdo_sample {
	uint8_t value;
	bool fresh;
};

struct pdo_loop {
	struct pdo_sample sample;
	unsigned int invalid_cycles;
	bool output_inhibited;
};

struct pdo_recovery {
	struct pdo_nic_timing initial_read;
	int64_t initial_read_finish_cycles;
	uint8_t initial_read_index;
	uint16_t initial_state;
	uint16_t status_code;
	int status_wkc;
	bool safe_op;
	unsigned int attempts;
	int prime_wkc[PDO_PRIME_ATTEMPTS];
	bool prime_fresh[PDO_PRIME_ATTEMPTS];
	bool op;
	int safe_output_wkc;
	struct pdo_sample safe_input;
};

static bool check_read(const char *name, int timeout_us, int expected_wkc, uint16 expected_status,
		       int expected_rejections)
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
	return wkc == expected_wkc && status == expected_status &&
	       (expected_rejections < 0 || rejected == (unsigned int)expected_rejections) &&
	       (wkc >= 0 || elapsed_us >= (uint64_t)timeout_us);
}

static bool release_discovery_mutexes(void)
{
	bool allocated = true;
	/* SOEM initializes these in ecx_config_init() and only closes the pool in ecx_close(). */
	for (size_t group = 0; group < EC_MAXGROUP; ++group) {
		osal_mutext **mutex = &context.grouplist[group].mbxtxqueue.mbxmutex;
		allocated = (*mutex != NULL) && allocated;
		osal_mutex_destroy(*mutex);
		*mutex = NULL;
	}
	return allocated;
}

static bool check_discovery(void)
{
	const unsigned int before = context.port.rejected_frames;
	const unsigned int before_wrong_register = context.port.wrong_register_frames;
	const int found = ecx_config_init(&context);
	if (found != 1 || context.slavecount != 1) {
		printk("SOEM discovery working_counter=%d slaves=%d\n", found, context.slavecount);
		return false;
	}

	const ec_slavet *slave = &context.slavelist[1];
	const uint16 initial = slave->state;
	const uint16 final = ecx_statecheck(&context, 1, EC_STATE_PRE_OP, REPLY_TIMEOUT_US);
	const unsigned int rejected = context.port.rejected_frames - before;
	const unsigned int wrong_register = context.port.wrong_register_frames - before_wrong_register;
	printk("SOEM discovery working_counter=%d slaves=%d station=0x%04x vendor=0x%08x product=0x%08x "
	       "revision=0x%08x serial=0x%08x init=0x%02x preop=0x%02x "
	       "al_status=0x%04x al_status_code=0x%04x rejected_frames=%u wrong_register=%u\n",
	       found, context.slavecount, (unsigned int)slave->configadr, (unsigned int)slave->eep_man,
	       (unsigned int)slave->eep_id, (unsigned int)slave->eep_rev,
	       (unsigned int)slave->eep_ser, (unsigned int)initial, (unsigned int)final,
	       (unsigned int)slave->state, (unsigned int)slave->ALstatuscode, rejected, wrong_register);
	return slave->configadr == EC_NODEOFFSET + 1 && slave->eep_man == 0x00005264 &&
	       slave->eep_id == 0x00000064 && slave->eep_rev == 0x00010002 &&
	       slave->eep_ser == 0x12345678 && initial == EC_STATE_INIT &&
	       final == EC_STATE_PRE_OP && slave->state == EC_STATE_PRE_OP &&
	       slave->ALstatuscode == 0 && wrong_register > 0;
}

static bool check_slave_state(const char *name, uint16_t expected)
{
	const uint16_t state = ecx_statecheck(&context, 1, expected, REPLY_TIMEOUT_US);
	const ec_slavet *slave = &context.slavelist[1];
	printk("SOEM %s state=0x%02x al_status=0x%04x al_status_code=0x%04x\n", name,
	       (unsigned int)state, (unsigned int)slave->state, (unsigned int)slave->ALstatuscode);
	return state == expected && slave->state == expected && slave->ALstatuscode == 0;
}

static bool request_slave_state(const char *name, uint16_t request, uint16_t expected)
{
	context.slavelist[1].state = request;
	const int wkc = ecx_writestate(&context, 1);
	return check_slave_state(name, expected) && wkc == 1;
}

static bool initialize_pdo_session(void)
{
	unsigned int eax, ebx, ecx, edx;
	if (!__get_cpuid(1, &eax, &ebx, &ecx, &edx) || !(ecx & bit_RDRND)) {
		return false;
	}
	for (unsigned int attempt = 0; attempt < PDO_SESSION_ATTEMPTS; ++attempt) {
		uint64_t session;
		unsigned char ready;
		/* QEMU exposes RDRAND when the lab CPU model enables it. */
		__asm__ volatile("rdrand %0; setc %1" : "=r"(session), "=qm"(ready) : : "cc");
		if (ready && session != 0) {
			pdo_session = session;
			return true;
		}
	}
	return false;
}

static int exchange_pdo(struct pdo_sample *sample, uint8_t output, int timeout_us)
{
	const ec_slavet *slave = &context.slavelist[1];
	sample->fresh = false;
	if (pdo_session == 0 || pdo_sequence == UINT64_MAX) {
		return EC_NOFRAME;
	}
	const uint64_t sequence = ++pdo_sequence;
	*slave->outputs = output;
	sys_put_le64(pdo_session, slave->outputs + PDO_SESSION_OFFSET);
	sys_put_le64(sequence, slave->outputs + PDO_SEQUENCE_OFFSET);
	const int sent = ecx_send_processdata(&context);
	const int wkc = ecx_receive_processdata(&context, timeout_us);
	if (sent > 0 && wkc == PDO_EXPECTED_WKC) {
		if (sys_get_le64(slave->inputs + PDO_SESSION_OFFSET) != pdo_session) {
			++pdo_session_mismatches;
		} else if (sys_get_le64(slave->inputs + PDO_SEQUENCE_OFFSET) == sequence) {
			sample->value = *slave->inputs;
			sample->fresh = true;
		} else {
			++pdo_sequence_mismatches;
		}
	}
	return wkc;
}

static void inhibit_pdo(struct pdo_loop *loop)
{
	loop->output_inhibited = true;
	loop->sample.fresh = false;
	*context.slavelist[1].outputs = PDO_SAFE_OUTPUT;
}

static void record_pdo_sample(struct pdo_loop *loop, const struct pdo_sample *sample)
{
	loop->sample.fresh = sample->fresh;
	if (sample->fresh) {
		loop->sample.value = sample->value;
		loop->invalid_cycles = 0;
	} else if (++loop->invalid_cycles == PDO_LOSS_LIMIT) {
		inhibit_pdo(loop);
	}
}

static int run_pdo_cycle(struct pdo_loop *loop, uint8_t output, int timeout_us)
{
	if (loop->output_inhibited) {
		return EC_NOFRAME;
	}
	struct pdo_sample sample = { 0 };
	const int wkc = exchange_pdo(&sample, output, timeout_us);
	record_pdo_sample(loop, &sample);
	return wkc;
}

static bool check_pdo_cycle(struct pdo_loop *loop, const char *name, uint8_t output,
			    int expected_wkc, uint8_t expected_raw, uint8_t expected_sample)
{
	const int timeout_us = expected_wkc == EC_NOFRAME ? LOSS_TIMEOUT_US : REPLY_TIMEOUT_US;
	const unsigned int before = context.port.pdo_rx_budget_exhaustions;
	const unsigned int reuse_before = context.port.pdo_reuse_deferrals;
	const int64_t start = k_uptime_ticks();
	const int wkc = run_pdo_cycle(loop, output, timeout_us);
	const uint64_t elapsed_us = k_ticks_to_us_floor64(k_uptime_ticks() - start);
	const bool budget_exhausted = context.port.pdo_rx_budget_exhaustions != before;
	const bool reuse_deferred = context.port.pdo_reuse_deferrals != reuse_before;
	const unsigned int raw = *context.slavelist[1].inputs;
	const struct pdo_sample *sample = &loop->sample;
	printk("SOEM pdo_%s working_counter=%d output=0x%02x raw_input=0x%02x "
	       "sample=0x%02x fresh=%u elapsed_us=%llu rx_budget_exhausted=%u reuse_deferred=%u\n",
	       name, wkc, (unsigned int)output, raw, (unsigned int)sample->value,
	       (unsigned int)sample->fresh, (unsigned long long)elapsed_us,
	       (unsigned int)budget_exhausted, (unsigned int)reuse_deferred);
	return wkc == expected_wkc && raw == expected_raw && sample->value == expected_sample &&
	       sample->fresh == (expected_wkc == PDO_EXPECTED_WKC) &&
	       (wkc != EC_NOFRAME || budget_exhausted || reuse_deferred || elapsed_us >= (uint64_t)timeout_us);
}

static int64_t monotonic_us(void)
{
	return k_cyc_to_us_floor64(k_cycle_get_64());
}

static int recovery_wait_us(int64_t deadline, int cap_us)
{
	/* Leave room for the kernel's timeout tick alignment. */
	return CLAMP(deadline - monotonic_us() - PDO_WAIT_GUARD_US, 0, cap_us);
}

static int read_recovery_status(int64_t deadline, ec_alstatust *status)
{
	const uint16_t address = context.slavelist[1].configadr;
	const int wait_us = recovery_wait_us(deadline, EC_TIMEOUTRET3);
	return wait_us == 0 ? EC_NOFRAME :
		ecx_FPRD(&context.port, address, ECT_REG_ALSTAT, sizeof(*status), status, wait_us);
}

static bool request_recovery_state(int64_t deadline, uint16_t request, uint16_t expected)
{
	const uint16_t address = context.slavelist[1].configadr;
	const int wait_us = recovery_wait_us(deadline, EC_TIMEOUTRET3);
	ec_alstatust status = { 0 };
	return wait_us > 0 &&
	       ecx_FPWRw(&context.port, address, ECT_REG_ALCTL, htoes(request), wait_us) == 1 &&
	       read_recovery_status(deadline, &status) == 1 &&
	       etohs(status.alstatus) == expected && etohs(status.alstatuscode) == 0;
}

static bool perform_pdo_recovery(int64_t deadline, struct pdo_recovery *trace, bool timing)
{
	ec_alstatust status = { 0 };
	if (timing) {
		context.port.pdo_timing = &trace->initial_read;
	}
	const int wkc = read_recovery_status(deadline, &status);
	if (timing) {
		trace->initial_read_finish_cycles = k_cycle_get_64();
		trace->initial_read_index = context.port.lastidx;
		context.port.pdo_timing = NULL;
	}
	const uint16_t state = etohs(status.alstatus);
	const uint16_t code = etohs(status.alstatuscode);
	trace->status_wkc = wkc;
	trace->initial_state = state;
	trace->status_code = code;

	uint16_t request;
	if (wkc == 1 && state == (EC_STATE_SAFE_OP | EC_STATE_ERROR) && code == AL_SM_WATCHDOG) {
		request = EC_STATE_SAFE_OP | EC_STATE_ACK;
	} else if (wkc == 1 && (state == EC_STATE_OPERATIONAL || state == EC_STATE_SAFE_OP) &&
		   code == 0) {
		request = EC_STATE_SAFE_OP;
	} else {
		return false;
	}
	trace->safe_op = request_recovery_state(deadline, request, EC_STATE_SAFE_OP);
	if (!trace->safe_op) {
		return false;
	}

	for (unsigned int i = 0; i < PDO_PRIME_ATTEMPTS; ++i) {
		const int wait_us = recovery_wait_us(deadline, EC_TIMEOUTRET3);
		if (wait_us == 0) {
			return false;
		}
		struct pdo_sample probe = { 0 };
		trace->prime_wkc[i] = exchange_pdo(&probe, PDO_SAFE_OUTPUT, wait_us);
		trace->prime_fresh[i] = probe.fresh;
		++trace->attempts;
		if (probe.fresh && probe.value == PDO_SAFE_INPUT) {
			break;
		}
		if (i + 1 == PDO_PRIME_ATTEMPTS) {
			return false;
		}
	}
	trace->op = request_recovery_state(deadline, EC_STATE_OPERATIONAL, EC_STATE_OPERATIONAL);
	const int wait_us = recovery_wait_us(deadline, EC_TIMEOUTRET3);
	if (!trace->op || wait_us == 0) {
		return false;
	}
	trace->safe_output_wkc = exchange_pdo(&trace->safe_input, PDO_SAFE_OUTPUT, wait_us);
	return trace->safe_input.fresh && trace->safe_input.value == PDO_SAFE_INPUT;
}

static bool recover_pdo(struct pdo_loop *loop, int budget_us, const char *phase)
{
	struct pdo_recovery trace = { .safe_output_wkc = EC_NOFRAME };
	const int64_t start = monotonic_us();
	const bool verified = perform_pdo_recovery(start + budget_us, &trace, phase != NULL);
	const int64_t elapsed = monotonic_us() - start;
	const bool recovered = verified && elapsed <= budget_us;

	printk("SOEM pdo_outage_state working_counter=%d al_status=0x%04x al_status_code=0x%04x\n",
	       trace.status_wkc, (unsigned int)trace.initial_state, (unsigned int)trace.status_code);
	if (phase) {
		printk("PDO RECOVERY %s index=%u attempts=%u first_send_cycles=%lld "
		       "receive_cycles=%lld finish_cycles=%lld wkc=%d\n",
		       phase, (unsigned int)trace.initial_read_index, trace.initial_read.send_attempts,
		       (long long)trace.initial_read.first_send_cycles, (long long)trace.initial_read.receive_cycles,
		       (long long)trace.initial_read_finish_cycles, trace.status_wkc);
	}
	if (trace.safe_op) {
		printk("SOEM fallback_safe_op state=0x04 al_status=0x0004 al_status_code=0x0000\n");
	}
	for (unsigned int i = 0; i < trace.attempts; ++i) {
		printk("SOEM pdo_reprime attempt=%u working_counter=%d fresh=%u\n", i + 1,
		       trace.prime_wkc[i], (unsigned int)trace.prime_fresh[i]);
	}
	if (trace.op) {
		printk("SOEM reentered_op state=0x08 al_status=0x0008 al_status_code=0x0000\n");
		printk("SOEM pdo_safe_output_in_op working_counter=%d output=0x00 input=0x%02x fresh=%u\n",
		       trace.safe_output_wkc, (unsigned int)trace.safe_input.value,
		       (unsigned int)trace.safe_input.fresh);
	}
	printk("SOEM pdo_recovery_budget elapsed_us=%lld budget_us=%d recovered=%u\n",
	       (long long)elapsed, budget_us, (unsigned int)recovered);
	if (recovered) {
		loop->invalid_cycles = 0;
		loop->output_inhibited = false;
	}
	return recovered;
}

static bool inhibit_pdo_after_losses(struct pdo_loop *loop, const char *name, uint8_t first_output,
				     uint8_t resumed_output)
{
	const uint8_t last_input = loop->sample.value;
	for (unsigned int i = 0; i < PDO_LOSS_LIMIT; ++i) {
		const uint8_t output = first_output + i;
		if (!check_pdo_cycle(loop, name, output, EC_NOFRAME, last_input, last_input) ||
		    loop->invalid_cycles != i + 1 ||
		    loop->output_inhibited != (i + 1 == PDO_LOSS_LIMIT)) {
			return false;
		}
	}
	const int inhibited_wkc = run_pdo_cycle(loop, resumed_output, LOSS_TIMEOUT_US);
	const unsigned int output = *context.slavelist[1].outputs;
	printk("SOEM pdo_inhibited case=%s invalid_cycles=%u output=0x%02x fresh=%u\n",
	       name, loop->invalid_cycles, output, (unsigned int)loop->sample.fresh);
	return inhibited_wkc == EC_NOFRAME && output == PDO_SAFE_OUTPUT &&
	       !loop->sample.fresh && loop->sample.value == last_input && loop->output_inhibited;
}

static bool check_pdo_held(struct pdo_loop *loop, uint8_t output, uint8_t last_input)
{
	const int wkc = run_pdo_cycle(loop, output, LOSS_TIMEOUT_US);
	return wkc == EC_NOFRAME && *context.slavelist[1].outputs == PDO_SAFE_OUTPUT &&
	       loop->output_inhibited && !loop->sample.fresh && loop->sample.value == last_input;
}

static bool check_pdo_outage(struct pdo_loop *loop, const char *name, uint8_t first_output,
			     uint8_t resumed_output, bool expect_recovery, int budget_us,
			     unsigned int expected_rx_exhaustions)
{
	const uint8_t last_input = loop->sample.value;
	const unsigned int rx_before = context.port.pdo_rx_budget_exhaustions;
	const unsigned int rejected_before = context.port.rejected_frames;
	if (!inhibit_pdo_after_losses(loop, name, first_output, resumed_output)) {
		return false;
	}
	const unsigned int exhausted = context.port.pdo_rx_budget_exhaustions - rx_before;
	const unsigned int rejected = context.port.rejected_frames - rejected_before;
	if (expected_rx_exhaustions != 0U) {
		printk("SOEM pdo_rx_budget exhausted=%u rejected_frames=%u frames_per_wait=%u\n",
		       exhausted, rejected, PDO_RX_FRAME_BUDGET);
	}
	if (exhausted != expected_rx_exhaustions ||
	    (exhausted != 0U && rejected != exhausted * PDO_RX_FRAME_BUDGET)) {
		return false;
	}
	const bool recovered = recover_pdo(loop, budget_us, NULL);
	if (recovered != expect_recovery || loop->sample.fresh || loop->sample.value != last_input ||
	    loop->output_inhibited == recovered) {
		return false;
	}
	if (!recovered) {
		const bool held = check_pdo_held(loop, resumed_output, last_input);
		const unsigned int held_output = *context.slavelist[1].outputs;
		printk("SOEM pdo_recovery_blocked output=0x%02x fresh=%u\n", held_output,
		       (unsigned int)loop->sample.fresh);
		return held;
	}
	const uint8_t resumed_input = resumed_output ^ 0xa5;
	return check_pdo_cycle(loop, "resumed", resumed_output, PDO_EXPECTED_WKC,
			       resumed_input, resumed_input);
}

static bool check_pdo_reuse_holdoff(struct pdo_loop *loop)
{
	ecx_portt *const port = &context.port;
	const uint64_t lab_holdoff = port->pdo_reuse_holdoff_cycles;
	const unsigned int before = port->pdo_reuse_deferrals;
	const uint8_t wire_index = port->next_pdo_wire_index;
	const uint8_t resumed = 0x2b;
	const uint8_t last_input = loop->sample.value;

	/* Extend the quiet period for the functional test so the next index is still held. */
	port->pdo_reuse_holdoff_cycles = k_us_to_cyc_ceil64(PDO_REUSE_TEST_HOLDOFF_US);
	const bool held = inhibit_pdo_after_losses(loop, "reuse_holdoff", 0x21, resumed);
	const unsigned int deferrals = port->pdo_reuse_deferrals - before;
	const bool same_index = port->next_pdo_wire_index == wire_index;
	printk("SOEM pdo_reuse_holdoff index=%u deferred=%u held=%u same_index=%u\n",
	       (unsigned int)wire_index, deferrals, (unsigned int)held, (unsigned int)same_index);

	const unsigned int expected_deferrals = PDO_LOSS_LIMIT + PDO_PRIME_ATTEMPTS;
	const bool recovery_held = held && deferrals == PDO_LOSS_LIMIT && same_index &&
				   !recover_pdo(loop, PDO_RECOVERY_BUDGET_US, NULL) &&
				   check_pdo_held(loop, resumed, last_input) &&
				   port->pdo_reuse_deferrals - before == expected_deferrals &&
				   port->next_pdo_wire_index == wire_index;
	printk("SOEM pdo_reuse_recovery_held held=%u total_deferred=%u\n",
	       (unsigned int)recovery_held, port->pdo_reuse_deferrals - before);
	bool recovered = false;
	if (recovery_held) {
		/* Wait outside PDO dispatch, then recover with the test holdoff still in force. */
		k_sleep(K_USEC(PDO_REUSE_TEST_HOLDOFF_US));
		recovered = recover_pdo(loop, PDO_RECOVERY_BUDGET_US, NULL) &&
			    !loop->sample.fresh && loop->sample.value == last_input &&
			    check_pdo_cycle(loop, "resumed_after_reuse_holdoff", resumed, PDO_EXPECTED_WKC,
					    resumed ^ 0xa5, resumed ^ 0xa5) &&
			    port->pdo_reuse_deferrals - before == expected_deferrals;
	}
	port->pdo_reuse_holdoff_cycles = lab_holdoff;
	return recovered;
}

static bool check_pdo_socket_reopen(struct pdo_loop *loop)
{
	ecx_portt *const port = &context.port;
	const uint8_t resumed = 0x2d;
	const uint8_t last_input = loop->sample.value;
	inhibit_pdo(loop);
	if (!request_slave_state("reopen_safe_op", EC_STATE_SAFE_OP, EC_STATE_SAFE_OP)) {
		return false;
	}

	const uint8_t next_index = port->next_pdo_wire_index;
	const uint8_t last_control_index = port->lastidx;
	const uint64_t last_tx = port->pdo_last_tx_cycles[next_index - EC_MAXBUF];
	if (!openrt64_soem_reopen(port) || port->lastidx != last_control_index ||
	    port->next_pdo_wire_index != next_index ||
	    port->pdo_last_tx_cycles[next_index - EC_MAXBUF] != last_tx) {
		return false;
	}
	const uint64_t started = port->reopen_activity_cycles;
	struct pdo_sample probe = { 0 };
	/* Exercise the port gate separately from the application output inhibition. */
	const bool blocked = exchange_pdo(&probe, PDO_SAFE_OUTPUT, EC_TIMEOUTRET3) == EC_NOFRAME &&
			     !probe.fresh && port->next_pdo_wire_index == next_index &&
			     check_pdo_held(loop, resumed, last_input);
	if (!blocked) {
		return false;
	}

	const int64_t deadline = monotonic_us() + USEC_PER_SEC;
	int result = -EAGAIN;
	while (result == -EAGAIN && monotonic_us() < deadline) {
		result = openrt64_soem_rearm(port);
		if (result == -EAGAIN) {
			k_msleep(1);
		}
	}
	const uint64_t now = k_cycle_get_64();
	const uint64_t quiet_us = k_cyc_to_us_floor64(now - MIN(now, port->reopen_activity_cycles));
	const uint64_t elapsed_us = k_cyc_to_us_floor64(now - MIN(now, started));
	printk("SOEM pdo_socket_reopen result=%d blocked=%u drained=%u quiet_us=%llu elapsed_us=%llu "
	       "next_index=%u\n", result, (unsigned int)blocked, port->reopen_discarded,
	       (unsigned long long)quiet_us, (unsigned long long)elapsed_us, (unsigned int)next_index);
	return result == 0 && monotonic_us() <= deadline && port->reopen_discarded > 0 &&
	       quiet_us >= SOEM_REOPEN_QUIET_MS * USEC_PER_MSEC && check_pdo_held(loop, resumed, last_input) &&
	       recover_pdo(loop, PDO_RECOVERY_BUDGET_US, NULL) && !loop->sample.fresh &&
	       loop->sample.value == last_input &&
	       check_pdo_cycle(loop, "resumed_after_socket_reopen", resumed, PDO_EXPECTED_WKC,
			       resumed ^ 0xa5, resumed ^ 0xa5);
}

static bool check_pdo_sequence(struct pdo_loop *loop)
{
	const uint8_t last_input = loop->sample.value;
	const unsigned int before = pdo_sequence_mismatches;
	const uint8_t resumed = 0x4e;
	for (unsigned int i = 0; i < PDO_LOSS_LIMIT; ++i) {
		/* A complete WKC cannot make an old application sample fresh. */
		if (run_pdo_cycle(loop, 0x41 + i, REPLY_TIMEOUT_US) != PDO_EXPECTED_WKC ||
		    loop->sample.fresh || loop->sample.value != last_input ||
		    pdo_sequence_mismatches - before != i + 1 || loop->invalid_cycles != i + 1) {
			return false;
		}
	}
	if (!check_pdo_held(loop, resumed, last_input)) {
		return false;
	}

	const bool recovered = recover_pdo(loop, PDO_RECOVERY_BUDGET_US, NULL);
	const unsigned int mismatches = pdo_sequence_mismatches - before;
	printk("SOEM pdo_sequence stale_application=%u stale_prime=%u recovered=%u\n",
	       PDO_LOSS_LIMIT, mismatches - PDO_LOSS_LIMIT, (unsigned int)recovered);
	return recovered && mismatches == PDO_LOSS_LIMIT + 1U && !loop->sample.fresh &&
	       loop->sample.value == last_input &&
	       check_pdo_cycle(loop, "resumed_after_stale_sequence", resumed, PDO_EXPECTED_WKC,
			       resumed ^ 0xa5, resumed ^ 0xa5);
}

static bool check_late_pdo_status(struct pdo_loop *loop)
{
	const uint8_t resumed = 0x5b;
	const uint8_t last_input = loop->sample.value;
	if (!inhibit_pdo_after_losses(loop, "late_al_status", 0x51, resumed)) {
		return false;
	}
	const bool expired = !recover_pdo(loop, PDO_RECOVERY_BUDGET_US, NULL) &&
			     check_pdo_held(loop, resumed, last_input);
	printk("SOEM pdo_status_readback_expired held=%u\n", (unsigned int)expired);
	if (!expired) {
		return false;
	}

	const unsigned int before = context.port.rejected_frames;
	const bool held = !recover_pdo(loop, PDO_RECOVERY_BUDGET_US, NULL) &&
			  check_pdo_held(loop, resumed, last_input);
	const unsigned int rejected = context.port.rejected_frames - before;
	printk("SOEM pdo_status_late_reply held=%u rejected_frames=%u\n",
	       (unsigned int)held, rejected);
	const uint8_t expected_input = resumed ^ 0xa5;
	return held && rejected == 1 && recover_pdo(loop, PDO_RECOVERY_BUDGET_US, NULL) &&
	       !loop->sample.fresh && loop->sample.value == last_input &&
	       check_pdo_cycle(loop, "resumed_after_late_status", resumed, PDO_EXPECTED_WKC,
			       expected_input, expected_input);
}

enum pdo_slot_action { PDO_EXCHANGED, PDO_EARLY, PDO_SKIPPED, PDO_INHIBITED, PDO_NO_BUDGET };

struct pdo_slot {
	int64_t release_cycles;
	int64_t wait_enter_cycles;
	int64_t last_early_cycles;
	int64_t start_cycles;
	int64_t finish_cycles;
	struct pdo_nic_timing nic;
	enum pdo_slot_action action;
	int wkc;
	bool fresh;
	bool bad_payload;
};

static struct pdo_slot pdo_slots[PDO_TIMING_SLOTS];

static int64_t cycle_error_ns(int64_t cycles)
{
	const int64_t nanoseconds = k_cyc_to_ns_floor64(cycles < 0 ? -cycles : cycles);
	return cycles < 0 ? -nanoseconds : nanoseconds;
}

#if OPENRT64_SOEM_TX_TRACE
static uint64_t read_tx_clock(void)
{
#if OPENRT64_SOEM_TX_TSC
	return openrt64_tx_tsc();
#else
	return k_cycle_get_64();
#endif
}

static uint64_t min_tx_clock_read_pair(void)
{
	uint64_t minimum = UINT64_MAX;
	for (unsigned int i = 0; i < 16; ++i) {
		const uint64_t before = read_tx_clock();
		const uint64_t after = read_tx_clock();
		minimum = MIN(minimum, after - before);
	}
	return minimum;
}

static long long tx_offset(const struct pdo_nic_timing *nic, enum openrt64_tx_point point)
{
#if OPENRT64_SOEM_TX_TSC
	return nic->tx_cycles[point] ? nic->tx_cycles[point] - nic->tsc_send_start : -1;
#else
	return nic->tx_cycles[point] ? cycle_error_ns(nic->tx_cycles[point] - nic->send_start_cycles) : -1;
#endif
}
#endif

#if OPENRT64_SOEM_TX_TSC
struct tx_clock_anchor {
	uint64_t before;
	uint64_t hpet;
	uint64_t after;
};

static struct tx_clock_anchor sample_tx_clock(void)
{
	const uint64_t before = openrt64_tx_tsc();
	const uint64_t hpet = k_cycle_get_64();
	const uint64_t after = openrt64_tx_tsc();
	return (struct tx_clock_anchor){ .before = before, .hpet = hpet, .after = after };
}

static void print_tx_clock_anchor(const char *phase, const struct tx_clock_anchor *anchor)
{
	printk("PDO TX_ANCHOR %s before=%llu hpet=%llu after=%llu\n", phase,
	       (unsigned long long)anchor->before, (unsigned long long)anchor->hpet,
	       (unsigned long long)anchor->after);
}
#endif

static void measure_pdo_slot(struct pdo_loop *loop, struct pdo_slot *sample, int64_t deadline,
			    uint8_t output, bool overrun)
{
	struct pdo_sample probe = { 0 };
	if (loop->output_inhibited) {
		sample->action = PDO_INHIBITED;
		return;
	}
	const int64_t cutoff_us = (int64_t)k_cyc_to_us_floor64(deadline) - PDO_WAIT_GUARD_US;
	const int64_t available = cutoff_us - (int64_t)k_cyc_to_us_floor64(sample->start_cycles);
	if (available <= 0) {
		sample->action = PDO_NO_BUDGET;
	} else {
		sample->nic.slot_cutoff_us = cutoff_us;
		context.port.pdo_timing = &sample->nic;
		sample->wkc = exchange_pdo(&probe, output, available);
		context.port.pdo_timing = NULL;
		if (sample->nic.send_cutoff) {
			sample->action = PDO_NO_BUDGET;
		} else if (overrun) {
			k_busy_wait(PDO_OVERRUN_US);
		}
	}
	sample->bad_payload = probe.fresh && probe.value != (output ^ 0xa5);
	sample->finish_cycles = k_cycle_get_64();
	probe.fresh &= !sample->bad_payload && sample->finish_cycles <= deadline;
	sample->fresh = probe.fresh;
	record_pdo_sample(loop, &probe);
}

#if OPENRT64_SOEM_TX_POOL_TEST
enum { PDO_POOL_TEST_BUDGET_US = 1000, PDO_STOCK_WAIT_MIN_US = 900000 };

static bool probe_tx_pool(bool buffers)
{
	struct net_buf *held_buffers[CONFIG_NET_BUF_TX_COUNT];
	struct net_pkt *held_packets[CONFIG_NET_PKT_TX_COUNT];
	const unsigned int capacity = buffers ? ARRAY_SIZE(held_buffers) : ARRAY_SIZE(held_packets);
	unsigned int held = 0;

	for (; held < capacity; ++held) {
		if (buffers) {
			held_buffers[held] = net_pkt_get_reserve_tx_data(1, K_NO_WAIT);
			if (!held_buffers[held]) {
				break;
			}
		} else {
			held_packets[held] = net_pkt_alloc(K_NO_WAIT);
			if (!held_packets[held]) {
				break;
			}
		}
	}

	struct pdo_slot slot = { .wkc = EC_NOFRAME };
	if (held == capacity) {
		struct pdo_loop probe = { 0 };
		slot.start_cycles = k_cycle_get_64();
		const int64_t deadline = slot.start_cycles + k_us_to_cyc_ceil64(PDO_POOL_TEST_BUDGET_US);
		measure_pdo_slot(&probe, &slot, deadline, PDO_SAFE_OUTPUT, false);
	}
	for (unsigned int i = 0; i < held; ++i) {
		if (buffers) {
			net_buf_unref(held_buffers[i]);
		} else {
			net_pkt_unref(held_packets[i]);
		}
	}

	const int64_t send_ns = slot.nic.send_end_cycles ?
		cycle_error_ns(slot.nic.send_end_cycles - slot.nic.send_start_cycles) : -1;
	const int64_t slot_ns = slot.finish_cycles ?
		cycle_error_ns(slot.finish_cycles - slot.start_cycles) : -1;
	const bool duration_ok = OPENRT64_SOEM_TX_NO_WAIT ?
		(slot_ns > 0 && slot_ns < PDO_POOL_TEST_BUDGET_US * NSEC_PER_USEC) :
		send_ns >= PDO_STOCK_WAIT_MIN_US * NSEC_PER_USEC;
	const bool passed = held == capacity && slot.nic.send_attempts == 1 &&
		slot.nic.send_errno == ENOBUFS && slot.nic.receive_cycles == 0 &&
		slot.wkc == EC_NOFRAME && !slot.fresh && duration_ok;
	printk("PDO TX_POOL %s mode=%s held=%u capacity=%u errno=%d attempts=%u fresh=%u "
	       "send_ns=%lld slot_ns=%lld result=%s\n", buffers ? "buffer" : "packet",
	       OPENRT64_SOEM_TX_NO_WAIT ? "no_wait" : "stock", held, capacity, slot.nic.send_errno,
	       slot.nic.send_attempts, (unsigned int)slot.fresh, (long long)send_ns,
	       (long long)slot_ns, passed ? "PASS" : "FAIL");
	return passed;
}

static bool verify_pool_safe_output(void)
{
	struct pdo_sample sample = { 0 };
	return exchange_pdo(&sample, PDO_SAFE_OUTPUT, PDO_RECOVERY_BUDGET_US) == PDO_EXPECTED_WKC &&
	       sample.fresh && sample.value == PDO_SAFE_INPUT;
}

static bool test_tx_pool_backpressure(void)
{
	if (!verify_pool_safe_output()) {
		return false;
	}
	/* Reacquiring the entire packet slab after buffer exhaustion checks that it was released. */
	const bool buffers = probe_tx_pool(true);
	if (!verify_pool_safe_output()) {
		return false;
	}
	const bool packets = probe_tx_pool(false);
	return verify_pool_safe_output() && buffers && packets;
}
#endif

static bool warm_up_pdo(struct pdo_loop *loop, const char *phase)
{
	inhibit_pdo(loop);
	/* Keep the scheduled output inhibited until every safe exchange is verified. */
	struct pdo_loop warmup = { 0 };
	const int64_t budget_cycles = k_us_to_cyc_ceil64(PDO_WARMUP_BUDGET_US);
	for (unsigned int i = 0; i < PDO_WARMUP_EXCHANGES; ++i) {
		struct pdo_slot slot = { .wkc = EC_NOFRAME };
		slot.start_cycles = k_cycle_get_64();
		measure_pdo_slot(&warmup, &slot, slot.start_cycles + budget_cycles, PDO_SAFE_OUTPUT, false);
		if (!slot.fresh) {
			printk("PDO WARMUP %s failed attempt=%u wkc=%d bad_payload=%u\n",
			       phase, i + 1, slot.wkc, (unsigned int)slot.bad_payload);
			return false;
		}
	}
	*loop = warmup;
	return true;
}

static bool measure_pdo_phase(struct pdo_loop *loop, bool inject_faults)
{
	const char *name = inject_faults ? "fault" : "nominal";
	if (OPENRT64_SOEM_WARMUP && !warm_up_pdo(loop, name)) {
		return false;
	}
	const uint8_t first_output = inject_faults ? 0x80 : 0x20;
	const int64_t cycles_per_tick = sys_clock_hw_cycles_per_sec() / CONFIG_SYS_CLOCK_TICKS_PER_SEC;
	const int64_t period_cycles = PDO_PERIOD_TICKS * cycles_per_tick;
#if OPENRT64_SOEM_TX_TRACE
	const uint64_t clock_read_pair = min_tx_clock_read_pair();
#endif
#if OPENRT64_SOEM_TX_TSC
	const struct tx_clock_anchor idle = sample_tx_clock();
	k_msleep(10);
	const struct tx_clock_anchor begin = sample_tx_clock();
#endif
#if OPENRT64_SOEM_WIRE_TRACE
	openrt64_wire_start(first_output, PDO_TIMING_SLOTS);
#endif
#if OPENRT64_SOEM_RX_TRACE
	openrt64_rx_trace_enable(true);
#endif
	const int64_t epoch = k_uptime_ticks() + 2 * PDO_PERIOD_TICKS;

	/* Like the periodic lab, keep the release grid fixed and never replay expired slots. */
	for (unsigned int i = 0; i < PDO_TIMING_SLOTS; ++i) {
		const int64_t release_tick = epoch + i * PDO_PERIOD_TICKS;
		const int64_t release_cycles = release_tick * cycles_per_tick;
		const int64_t wait_enter_cycles = k_cycle_get_64();
		int64_t last_early_cycles = 0;
		int64_t start_cycles = wait_enter_cycles;
		if (OPENRT64_SOEM_SPIN_RELEASE) {
			/* This lab probe keeps the vCPU awake between releases. */
			while (start_cycles < release_cycles) {
				last_early_cycles = start_cycles;
				arch_nop();
				start_cycles = k_cycle_get_64();
			}
		} else {
			if (k_uptime_ticks() < release_tick) {
				k_sleep(K_TIMEOUT_ABS_TICKS(release_tick));
			}
			start_cycles = k_cycle_get_64();
		}
		struct pdo_slot *entry = &pdo_slots[i];
		*entry = (struct pdo_slot) {
			.release_cycles = release_cycles,
			.wait_enter_cycles = wait_enter_cycles,
			.last_early_cycles = last_early_cycles,
			.start_cycles = start_cycles,
			.wkc = EC_NOFRAME,
		};
		const int64_t deadline = entry->release_cycles + period_cycles;
		if (entry->start_cycles >= deadline || entry->start_cycles < entry->release_cycles) {
			entry->action = entry->start_cycles >= deadline ? PDO_SKIPPED : PDO_EARLY;
			if (!loop->output_inhibited) {
				record_pdo_sample(loop, &(struct pdo_sample){ 0 });
			}
			continue;
		}
		measure_pdo_slot(loop, entry, deadline, first_output + i,
				 inject_faults && i == PDO_OVERRUN_SLOT);
	}

#if OPENRT64_SOEM_RX_TRACE && !OPENRT64_SOEM_WIRE_TRACE
	openrt64_rx_trace_enable(false);
#endif
#if OPENRT64_SOEM_TX_TSC && !OPENRT64_SOEM_WIRE_TRACE
	const struct tx_clock_anchor end = sample_tx_clock();
#endif
	/* Retain control-plane work outside the measured release grid. */
	loop->output_inhibited = true;
	loop->sample.fresh = false;
	*context.slavelist[1].outputs = PDO_SAFE_OUTPUT;
	const bool recovered = recover_pdo(loop, PDO_RECOVERY_BUDGET_US, name);

#if OPENRT64_SOEM_WIRE_TRACE
	openrt64_rx_trace_enable(false);
	const struct tx_clock_anchor end = sample_tx_clock();
	openrt64_wire_print(name);
#endif
#if OPENRT64_SOEM_TX_TSC
	printk("PDO TX_CLOCK %s read_pair_min_ticks=%llu socket_trace=%u rx_trace=%u\n", name,
	       (unsigned long long)clock_read_pair, OPENRT64_SOEM_TX_SOCKET, OPENRT64_SOEM_RX_TRACE);
	print_tx_clock_anchor(name, &idle);
	print_tx_clock_anchor(name, &begin);
	print_tx_clock_anchor(name, &end);
#elif OPENRT64_SOEM_TX_TRACE
	printk("PDO TX_CLOCK %s read_pair_min_ns=%lld\n", name, (long long)cycle_error_ns(clock_read_pair));
#endif

	const char *actions[] = { "exchange", "early", "skipped", "inhibited", "no_budget" };
	unsigned int fresh = 0, late = 0, skipped = 0, early = 0, inhibited = 0, bad_payload = 0;
	unsigned int no_frame = 0, wrong_wkc = 0, no_budget = 0;
	int64_t max_release_error = 0;
	for (unsigned int i = 0; i < PDO_TIMING_SLOTS; ++i) {
		const struct pdo_slot *entry = &pdo_slots[i];
		const int64_t start_error = cycle_error_ns(entry->start_cycles - entry->release_cycles);
		const int64_t response = entry->finish_cycles == 0 ? -1 :
			cycle_error_ns(entry->finish_cycles - entry->release_cycles);
		const bool expired = entry->finish_cycles > entry->release_cycles + period_cycles;
		printk("PDO TRACE %s slot=%u release_cycles=%lld start_error_ns=%lld response_ns=%lld "
		       "action=%s wkc=%d fresh=%u late=%u bad_payload=%u\n",
		       name, i, (long long)entry->release_cycles, (long long)start_error,
		       (long long)response, actions[entry->action], entry->wkc,
		       (unsigned int)entry->fresh, (unsigned int)expired,
		       (unsigned int)entry->bad_payload);
		const struct pdo_nic_timing *nic = &entry->nic;
		printk("PDO STAGES %s slot=%u wait_enter_error_ns=%lld poll_gap_ns=%lld "
		       "prepare_ns=%lld send_ns=%lld receive_ns=%lld finish_ns=%lld\n",
		       name, i,
		       (long long)cycle_error_ns(entry->wait_enter_cycles - entry->release_cycles),
		       (long long)(entry->last_early_cycles ?
			cycle_error_ns(entry->start_cycles - entry->last_early_cycles) : -1),
		       (long long)(nic->send_start_cycles ?
			cycle_error_ns(nic->send_start_cycles - entry->start_cycles) : -1),
		       (long long)(nic->send_end_cycles ?
			cycle_error_ns(nic->send_end_cycles - nic->send_start_cycles) : -1),
		       (long long)(nic->receive_cycles ?
			cycle_error_ns(nic->receive_cycles - nic->send_end_cycles) : -1),
		       (long long)(nic->receive_cycles ?
			cycle_error_ns(entry->finish_cycles - nic->receive_cycles) : -1));
#if OPENRT64_SOEM_TX_TSC
		printk("PDO TX %s slot=%u driver_ticks=%lld tdt_ticks=%lld tdt_return_ticks=%lld "
		       "desc_status_ticks=%lld call_ticks=%lld tdt_enter=%llu tdt_exit=%llu\n", name, i,
		       tx_offset(nic, OPENRT64_TX_DRIVER_ENTRY), tx_offset(nic, OPENRT64_TX_TDT_WRITE),
		       tx_offset(nic, OPENRT64_TX_TDT_RETURN), tx_offset(nic, OPENRT64_TX_DESC_STATUS),
		       (long long)(nic->tsc_send_end ? nic->tsc_send_end - nic->tsc_send_start : -1),
		       (unsigned long long)nic->tx_cycles[OPENRT64_TX_TDT_WRITE],
		       (unsigned long long)nic->tx_cycles[OPENRT64_TX_TDT_RETURN]);
#elif OPENRT64_SOEM_TX_TRACE
		printk("PDO TX %s slot=%u driver_ns=%lld tdt_ns=%lld tdt_return_ns=%lld desc_status_ns=%lld\n",
		       name, i, tx_offset(nic, OPENRT64_TX_DRIVER_ENTRY),
		       tx_offset(nic, OPENRT64_TX_TDT_WRITE), tx_offset(nic, OPENRT64_TX_TDT_RETURN),
		       tx_offset(nic, OPENRT64_TX_DESC_STATUS));
#endif
#if OPENRT64_SOEM_TX_SOCKET
		printk("PDO TX_SOCKET %s slot=%u alloc_start_ticks=%lld alloc_end_ticks=%lld "
		       "copy_start_ticks=%lld copy_end_ticks=%lld\n", name, i,
		       tx_offset(nic, OPENRT64_TX_ALLOC_START), tx_offset(nic, OPENRT64_TX_ALLOC_END),
		       tx_offset(nic, OPENRT64_TX_COPY_START), tx_offset(nic, OPENRT64_TX_COPY_END));
#endif
#if OPENRT64_SOEM_RX_TRACE
		const uint64_t *rx = nic->rx_stamps.ticks;
		printk("PDO RX %s slot=%u send_return=%llu irq=%llu descriptor=%llu handoff=%llu "
		       "worker=%llu queue=%llu read=%llu\n", name, i,
		       (unsigned long long)(nic->rx_read ? nic->tsc_send_end : 0),
		       (unsigned long long)rx[OPENRT64_RX_IRQ], (unsigned long long)rx[OPENRT64_RX_DESCRIPTOR],
		       (unsigned long long)rx[OPENRT64_RX_HANDOFF], (unsigned long long)rx[OPENRT64_RX_WORKER],
		       (unsigned long long)rx[OPENRT64_RX_SOCKET_QUEUE], (unsigned long long)nic->rx_read);
#endif
#if OPENRT64_SOEM_RX_POLL_TRACE
		const struct pdo_rx_poll *poll = &nic->poll;
		const char *const outcomes[] = {
			[PDO_POLL_NO_WAIT] = "no_wait",
			[PDO_POLL_DEADLINE] = "deadline",
			[PDO_POLL_SELECT_STOP] = "select_stop",
			[PDO_POLL_SOCKET_ERROR] = "socket_error",
			[PDO_POLL_EXPIRED] = "expired",
			[PDO_POLL_MATCHED] = "matched",
			[PDO_POLL_FRAME_BUDGET] = "frame_budget",
		};
		printk("PDO RX_POLL %s slot=%u send_return=%llu enter=%llu first_call=%llu last_call=%llu "
		       "last_return=%llu leave=%llu deadline_us=%lld initial_us=%lld waits=%u "
		       "calls=%u empty=%u rejected=%u outcome=%s\n", name, i,
		       (unsigned long long)nic->tsc_send_end, (unsigned long long)poll->enter,
		       (unsigned long long)poll->first_call, (unsigned long long)poll->last_call,
		       (unsigned long long)poll->last_return, (unsigned long long)poll->leave,
		       (long long)poll->deadline_us, (long long)poll->initial_us, poll->waits,
		       poll->calls, poll->empty, poll->rejected, outcomes[poll->outcome]);
#endif
		fresh += entry->fresh;
		late += expired;
		skipped += entry->action == PDO_SKIPPED;
		early += entry->action == PDO_EARLY;
		inhibited += entry->action == PDO_INHIBITED;
		no_budget += entry->action == PDO_NO_BUDGET;
		no_frame += entry->action == PDO_EXCHANGED && entry->wkc == EC_NOFRAME;
		wrong_wkc += entry->action == PDO_EXCHANGED && entry->wkc >= 0 &&
			     entry->wkc != PDO_EXPECTED_WKC;
		bad_payload += entry->bad_payload;
		if (entry->action != PDO_SKIPPED) {
			max_release_error = MAX(max_release_error, start_error < 0 ? -start_error : start_error);
		}
	}
	const bool met = fresh == PDO_TIMING_SLOTS && late == 0 && skipped == 0 && early == 0 &&
			 max_release_error < PDO_JITTER_LIMIT_NS;
	const bool overrun_injected = inject_faults &&
		pdo_slots[PDO_OVERRUN_SLOT].action == PDO_EXCHANGED;
	printk("PDO TIMING %s wait=%s slots=%u fresh=%u late=%u skipped=%u early=%u inhibited=%u "
	       "no_budget=%u no_frame=%u wrong_wkc=%u overrun_injected=%u "
	       "max_release_error_ns=%lld goal=%s period_us=%u receive_guard_us=%u jitter_limit_ns=%u warmup=%u\n",
	       name, OPENRT64_SOEM_SPIN_RELEASE ? "spin" : "sleep", PDO_TIMING_SLOTS,
	       fresh, late, skipped, early, inhibited, no_budget, no_frame, wrong_wkc,
	       (unsigned int)overrun_injected,
	       (long long)max_release_error, met ? "MET" : "MISSED", PDO_PERIOD_US, PDO_WAIT_GUARD_US,
	       PDO_JITTER_LIMIT_NS, OPENRT64_SOEM_WARMUP ? PDO_WARMUP_EXCHANGES : 0);
	return recovered && bad_payload == 0;
}

static bool prime_pdo_on_startup(struct pdo_sample *sample)
{
	const unsigned int before = pdo_session_mismatches;
	for (unsigned int attempt = 1; attempt <= PDO_PRIME_ATTEMPTS; ++attempt) {
		const int wkc = exchange_pdo(sample, PDO_SAFE_OUTPUT, REPLY_TIMEOUT_US);
		const bool ready = sample->fresh && sample->value == PDO_SAFE_INPUT;
		printk("SOEM pdo_startup_prime attempt=%u working_counter=%d fresh=%u stale_session=%u ready=%u\n",
		       attempt, wkc, (unsigned int)sample->fresh, pdo_session_mismatches - before,
		       (unsigned int)ready);
		if (ready) {
			return true;
		}
	}
	return false;
}

static bool check_pdo(void)
{
	const int size = ecx_config_map_group(&context, io_map, 0);
	const ec_groupt *group = &context.grouplist[0];
	const ec_slavet *slave = &context.slavelist[1];
	const int expected_wkc = 2 * group->outputsWKC + group->inputsWKC;
	printk("SOEM pdo_map bytes=%d outputs=%u inputs=%u segments=%u expected_wkc=%d\n",
	       size, (unsigned int)group->Obytes, (unsigned int)group->Ibytes,
	       (unsigned int)group->nsegments, expected_wkc);
	if (size != (int)sizeof(io_map) || group->Obytes != PDO_CHANNEL_BYTES || group->Ibytes != PDO_CHANNEL_BYTES ||
	    group->nsegments != 1 || group->IOsegment[0] != sizeof(io_map) ||
	    expected_wkc != PDO_EXPECTED_WKC || group->hasdc || group->blockLRW ||
	    slave->outputs != &io_map[0] || slave->inputs != &io_map[PDO_CHANNEL_BYTES] ||
	    !check_slave_state("safe_op", EC_STATE_SAFE_OP)) {
		return false;
	}

	struct pdo_loop loop = { .output_inhibited = true };
	if (!prime_pdo_on_startup(&loop.sample) ||
	    !request_slave_state("operational", EC_STATE_OPERATIONAL, EC_STATE_OPERATIONAL)) {
		return false;
	}
	loop.output_inhibited = false;

	const bool normal = check_pdo_cycle(&loop, "valid", 0x12, PDO_EXPECTED_WKC, 0xb7, 0xb7);
	const bool loss = check_pdo_cycle(&loop, "lost", 0x27, EC_NOFRAME, 0xb7, 0xb7);
	const bool partial = check_pdo_cycle(&loop, "low_wkc", 0x36, 2, 0xe1, 0xb7);
	const unsigned int rejected_before = context.port.rejected_frames;
	const bool recovered = check_pdo_cycle(&loop, "recovery", 0x48, PDO_EXPECTED_WKC, 0xed, 0xed);
	const unsigned int rejected = context.port.rejected_frames - rejected_before;
	printk("SOEM pdo_rx_below_budget rejected_frames=%u recovered=%u\n", rejected, (unsigned int)recovered);
	const bool recovery = recovered && rejected == PDO_RX_FRAME_BUDGET - 1;

	unsigned int valid_cycles = 0;
	for (unsigned int i = 0; i < PDO_REPEATED_CYCLES; ++i) {
		const uint8_t output = 0x80 + i % 0x80;
		const int wkc = run_pdo_cycle(&loop, output, REPLY_TIMEOUT_US);
		if (wkc == PDO_EXPECTED_WKC && loop.sample.fresh && loop.sample.value == (output ^ 0xa5)) {
			++valid_cycles;
		} else {
			printk("SOEM pdo_cycle_failed cycle=%u working_counter=%d sample=0x%02x fresh=%u\n",
			       i, wkc, (unsigned int)loop.sample.value, (unsigned int)loop.sample.fresh);
		}
	}
	printk("SOEM pdo_repeated passing=%u total=%u\n", valid_cycles, PDO_REPEATED_CYCLES);
#if OPENRT64_SOEM_TX_POOL_TEST
	if (!test_tx_pool_backpressure()) {
		printk("SOEM PDO transmit pool test failed\n");
		return false;
	}
#endif
	if (OPENRT64_SOEM_TIMING) {
		const bool nominal = measure_pdo_phase(&loop, false);
		const bool faults = nominal && measure_pdo_phase(&loop, true);
		return normal && loss && partial && recovery && valid_cycles == PDO_REPEATED_CYCLES &&
		       faults;
	}
	const bool holdoff = valid_cycles == PDO_REPEATED_CYCLES && check_pdo_reuse_holdoff(&loop);
	const bool reopened = holdoff && check_pdo_socket_reopen(&loop);
	const bool fresh_sequence = reopened && check_pdo_sequence(&loop);
	const bool watchdog = fresh_sequence && check_pdo_outage(&loop, "watchdog_loss", 0x31, 0x4b, true,
							 REPLY_TIMEOUT_US, 0);
	const bool reply_loss = watchdog && check_pdo_outage(&loop, "reply_loss", 0x61, 0x6b, true,
						   PDO_RECOVERY_BUDGET_US, PDO_LOSS_LIMIT);
	const bool late_status = reply_loss && check_late_pdo_status(&loop);
	const bool blocked = late_status && check_pdo_outage(&loop, "prime_loss", 0x71, 0x7b, false,
						    REPLY_TIMEOUT_US, 0);
	return normal && loss && partial && recovery && valid_cycles == PDO_REPEATED_CYCLES &&
	       blocked;
}

static bool check_no_slave(void)
{
	const int found = ecx_config_init(&context);
	const ec_slavet *slave = &context.slavelist[1];
	printk("SOEM no_slave working_counter=%d slaves=%d station=0x%04x\n",
	       found, context.slavecount, (unsigned int)slave->configadr);
	return found == EC_NOFRAME && context.slavecount == 0 && slave->configadr == 0 &&
	       slave->state == EC_STATE_NONE &&
	       slave->eep_man == 0 && slave->eep_id == 0 && slave->eep_rev == 0 && slave->eep_ser == 0;
}

static bool test_soem(void)
{
#if OPENRT64_SOEM_TX_TSC
	unsigned int eax, ebx, ecx, edx;
	if (!__get_cpuid(1, &eax, &ebx, &ecx, &edx) || !(edx & BIT(4)) || !(edx & bit_SSE2)) {
		printk("SOEM TSC trace requires a timestamp counter and SSE2\n");
		return false;
	}
#endif
	if (!initialize_pdo_session()) {
		printk("SOEM could not obtain a PDO boot session from RDRAND\n");
		return false;
	}
	if (!ecx_init(&context, "default") || context.mbxpool.mbxmutex == NULL) {
		printk("SOEM could not initialize the lab interface\n");
		ecx_close(&context);
		return false;
	}
	/* QEMU 10.0.2's e1000 holds RX for 1 s after enabling receive. */
	k_msleep(1100);
	const bool valid = check_read("valid", REPLY_TIMEOUT_US, 1, 0x0002, 0);
	/* A retry of the readiness read may leave a duplicate reply in flight. */
	const bool silent = check_read("silent", LOSS_TIMEOUT_US, EC_NOFRAME, UNTOUCHED, -1);
	const bool stale = check_read("stale", LOSS_TIMEOUT_US, EC_NOFRAME, UNTOUCHED, 2);
	const bool recovery = check_read("recovery", REPLY_TIMEOUT_US, 2, 0x0004, 0);
	const bool discovered = check_discovery();
	const bool pdo = discovered && check_pdo();
	const bool discovery_queues = release_discovery_mutexes();
	const bool no_slave = check_no_slave();
	const bool no_slave_queues = release_discovery_mutexes();
	ecx_close(&context);
	return valid && silent && stale && recovery && pdo && no_slave &&
	       discovery_queues && no_slave_queues;
}

int main(void)
{
	const bool passed = test_soem();
	if (OPENRT64_SOEM_TIMING) {
		printk("OPENRT64 SOEM TIMING %s\n", passed ? "CAPTURED" : "INVALID");
	} else {
		printk("OPENRT64 SOEM %s\n", passed ? "PASS" : "FAIL");
	}
	sys_out32(passed ? 0x20 : 0x21, 0xf4);
	return 0;
}
