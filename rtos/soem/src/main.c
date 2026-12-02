/* SPDX-License-Identifier: MIT */
#include <soem/soem.h>
#include <zephyr/kernel.h>
#include <zephyr/sys/printk.h>
#include <zephyr/sys/sys_io.h>

enum {
	REPLY_TIMEOUT_US = 250000,
	LOSS_TIMEOUT_US = 80000,
	UNTOUCHED = 0x5a5a,
	PDO_EXPECTED_WKC = 3,
	PDO_REPEATED_CYCLES = 24,
	PDO_LOSS_LIMIT = 3,
	PDO_SAFE_OUTPUT = 0,
	PDO_SAFE_INPUT = 0xa5,
	PDO_PRIME_ATTEMPTS = 2,
	AL_SM_WATCHDOG = 0x001b,
};

static ecx_contextt context;
/* The only mapped peer is the fixture with one byte in each direction. */
static uint8_t io_map[2];

struct pdo_sample {
	uint8_t value;
	bool fresh;
};

struct pdo_loop {
	struct pdo_sample sample;
	unsigned int invalid_cycles;
	bool output_inhibited;
};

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

static int exchange_pdo(struct pdo_sample *sample, uint8_t output, int timeout_us)
{
	const ec_slavet *slave = &context.slavelist[1];
	sample->fresh = false;
	*slave->outputs = output;
	const int sent = ecx_send_processdata(&context);
	const int wkc = ecx_receive_processdata(&context, timeout_us);
	if (sent > 0 && wkc == PDO_EXPECTED_WKC) {
		sample->value = *slave->inputs;
		sample->fresh = true;
	}
	return wkc;
}

static int run_pdo_cycle(struct pdo_loop *loop, uint8_t output, int timeout_us)
{
	if (loop->output_inhibited) {
		return EC_NOFRAME;
	}
	const int wkc = exchange_pdo(&loop->sample, output, timeout_us);
	if (loop->sample.fresh) {
		loop->invalid_cycles = 0;
	} else if (++loop->invalid_cycles == PDO_LOSS_LIMIT) {
		loop->output_inhibited = true;
		*context.slavelist[1].outputs = PDO_SAFE_OUTPUT;
	}
	return wkc;
}

static bool check_pdo_cycle(struct pdo_loop *loop, const char *name, uint8_t output,
			    int expected_wkc, uint8_t expected_raw, uint8_t expected_sample)
{
	const int timeout_us = expected_wkc == EC_NOFRAME ? LOSS_TIMEOUT_US : REPLY_TIMEOUT_US;
	const int64_t start = k_uptime_ticks();
	const int wkc = run_pdo_cycle(loop, output, timeout_us);
	const uint64_t elapsed_us = k_ticks_to_us_floor64(k_uptime_ticks() - start);
	const unsigned int raw = *context.slavelist[1].inputs;
	const struct pdo_sample *sample = &loop->sample;
	printk("SOEM pdo_%s working_counter=%d output=0x%02x raw_input=0x%02x "
	       "sample=0x%02x fresh=%u elapsed_us=%llu\n",
	       name, wkc, (unsigned int)output, raw, (unsigned int)sample->value,
	       (unsigned int)sample->fresh, (unsigned long long)elapsed_us);
	return wkc == expected_wkc && raw == expected_raw && sample->value == expected_sample &&
	       sample->fresh == (expected_wkc == PDO_EXPECTED_WKC) &&
	       (wkc != EC_NOFRAME || elapsed_us >= (uint64_t)timeout_us);
}

static bool recover_pdo(struct pdo_loop *loop)
{
	const ec_slavet *slave = &context.slavelist[1];
	ec_alstatust status = { 0 };
	const int wkc = ecx_FPRD(&context.port, slave->configadr, ECT_REG_ALSTAT,
				 sizeof(status), &status, REPLY_TIMEOUT_US);
	const uint16_t state = etohs(status.alstatus);
	const uint16_t code = etohs(status.alstatuscode);
	printk("SOEM pdo_outage_state working_counter=%d al_status=0x%04x al_status_code=0x%04x\n",
	       wkc, (unsigned int)state, (unsigned int)code);

	uint16_t request;
	if (wkc == 1 && state == (EC_STATE_SAFE_OP | EC_STATE_ERROR) && code == AL_SM_WATCHDOG) {
		request = EC_STATE_SAFE_OP | EC_STATE_ACK;
	} else if (wkc == 1 && (state == EC_STATE_OPERATIONAL || state == EC_STATE_SAFE_OP) &&
		   code == 0) {
		request = EC_STATE_SAFE_OP;
	} else {
		return false;
	}
	if (!request_slave_state("fallback_safe_op", request, EC_STATE_SAFE_OP)) {
		return false;
	}

	/* Keep recovery traffic separate from the application sample until OP is verified. */
	struct pdo_sample probe = { 0 };
	for (unsigned int attempt = 1; attempt <= PDO_PRIME_ATTEMPTS; ++attempt) {
		const int prime_wkc = exchange_pdo(&probe, PDO_SAFE_OUTPUT, LOSS_TIMEOUT_US);
		printk("SOEM pdo_reprime attempt=%u working_counter=%d fresh=%u\n",
		       attempt, prime_wkc, (unsigned int)probe.fresh);
		if (probe.fresh && probe.value == PDO_SAFE_INPUT) {
			break;
		}
		if (attempt == PDO_PRIME_ATTEMPTS) {
			return false;
		}
	}
	if (!request_slave_state("reentered_op", EC_STATE_OPERATIONAL, EC_STATE_OPERATIONAL)) {
		return false;
	}
	const int op_wkc = exchange_pdo(&probe, PDO_SAFE_OUTPUT, LOSS_TIMEOUT_US);
	printk("SOEM pdo_safe_output_in_op working_counter=%d output=0x00 input=0x%02x fresh=%u\n",
	       op_wkc, (unsigned int)probe.value, (unsigned int)probe.fresh);
	if (!probe.fresh || probe.value != PDO_SAFE_INPUT) {
		return false;
	}
	loop->invalid_cycles = 0;
	loop->output_inhibited = false;
	return true;
}

static bool check_pdo_outage(struct pdo_loop *loop, const char *name, uint8_t first_output,
			     uint8_t resumed_output, bool expect_recovery)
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
	if (inhibited_wkc != EC_NOFRAME || output != PDO_SAFE_OUTPUT || loop->sample.fresh) {
		return false;
	}
	const bool recovered = recover_pdo(loop);
	if (recovered != expect_recovery || loop->sample.fresh || loop->sample.value != last_input ||
	    loop->output_inhibited == recovered) {
		return false;
	}
	if (!recovered) {
		const int held_wkc = run_pdo_cycle(loop, resumed_output, LOSS_TIMEOUT_US);
		const unsigned int held_output = *context.slavelist[1].outputs;
		printk("SOEM pdo_recovery_blocked output=0x%02x fresh=%u\n", held_output,
		       (unsigned int)loop->sample.fresh);
		return held_wkc == EC_NOFRAME && held_output == PDO_SAFE_OUTPUT && !loop->sample.fresh;
	}
	const uint8_t resumed_input = resumed_output ^ 0xa5;
	return check_pdo_cycle(loop, "resumed", resumed_output, PDO_EXPECTED_WKC,
			       resumed_input, resumed_input);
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
	if (size != (int)sizeof(io_map) || group->Obytes != 1 || group->Ibytes != 1 ||
	    group->nsegments != 1 || group->IOsegment[0] != sizeof(io_map) ||
	    expected_wkc != PDO_EXPECTED_WKC || group->hasdc || group->blockLRW ||
	    slave->outputs != &io_map[0] || slave->inputs != &io_map[1] ||
	    !check_slave_state("safe_op", EC_STATE_SAFE_OP)) {
		return false;
	}

	struct pdo_loop loop = { 0 };
	if (!check_pdo_cycle(&loop, "prime", PDO_SAFE_OUTPUT, PDO_EXPECTED_WKC,
			     PDO_SAFE_INPUT, PDO_SAFE_INPUT) ||
	    !request_slave_state("operational", EC_STATE_OPERATIONAL, EC_STATE_OPERATIONAL)) {
		return false;
	}

	const bool normal = check_pdo_cycle(&loop, "valid", 0x12, PDO_EXPECTED_WKC, 0xb7, 0xb7);
	const bool loss = check_pdo_cycle(&loop, "lost", 0x27, EC_NOFRAME, 0xb7, 0xb7);
	const bool partial = check_pdo_cycle(&loop, "low_wkc", 0x36, 2, 0xe1, 0xb7);
	const bool recovery = check_pdo_cycle(&loop, "recovery", 0x48, PDO_EXPECTED_WKC, 0xed, 0xed);

	unsigned int valid_cycles = 0;
	for (unsigned int i = 0; i < PDO_REPEATED_CYCLES; ++i) {
		const uint8_t output = 0x80 + i;
		const int wkc = run_pdo_cycle(&loop, output, REPLY_TIMEOUT_US);
		if (wkc == PDO_EXPECTED_WKC && loop.sample.fresh && loop.sample.value == (output ^ 0xa5)) {
			++valid_cycles;
		} else {
			printk("SOEM pdo_cycle_failed cycle=%u working_counter=%d sample=0x%02x fresh=%u\n",
			       i, wkc, (unsigned int)loop.sample.value, (unsigned int)loop.sample.fresh);
		}
	}
	printk("SOEM pdo_repeated passing=%u total=%u\n", valid_cycles, PDO_REPEATED_CYCLES);
	const bool watchdog = check_pdo_outage(&loop, "watchdog_loss", 0x31, 0x4b, true);
	const bool reply_loss = watchdog && check_pdo_outage(&loop, "reply_loss", 0x61, 0x6b, true);
	const bool blocked = reply_loss && check_pdo_outage(&loop, "prime_loss", 0x71, 0x7b, false);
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
	printk("OPENRT64 SOEM %s\n", passed ? "PASS" : "FAIL");
	sys_out32(passed ? 0x20 : 0x21, 0xf4);
	return 0;
}
