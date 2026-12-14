/* SPDX-License-Identifier: MIT */
#include <errno.h>
#include <string.h>
#include <soem/soem.h>
#include <zephyr/kernel.h>
/* Zephyr's IPv4-disabled fallback leaves parameters unused. */
#pragma GCC diagnostic push
#pragma GCC diagnostic ignored "-Wunused-parameter"
#include <zephyr/net/ethernet.h>
#include <zephyr/net/socket.h>
#pragma GCC diagnostic pop
#include <zephyr/sys/byteorder.h>
#include <zephyr/sys/fdtable.h>
#if OPENRT64_SOEM_RX_TRACE
#include <zephyr/net/net_pkt.h>
#include <zephyr/sys/atomic.h>
#endif

enum { MIN_FRAME_BYTES = 60 };

BUILD_ASSERT(EC_MAXBUF < UINT8_MAX, "PDO wire indexes require space above the SOEM buffer indexes");

#if OPENRT64_SOEM_TX_TRACE
/* In this lab configuration the Ethernet callback runs inline on the sending thread. */
static struct pdo_nic_timing *active_tx_trace;

void openrt64_tx_mark(enum openrt64_tx_point point)
{
	if (active_tx_trace) {
#if OPENRT64_SOEM_TX_TSC
		active_tx_trace->tx_cycles[point] = openrt64_tx_tsc();
#else
		active_tx_trace->tx_cycles[point] = k_cycle_get_64();
#endif
	}
}
#endif

#if OPENRT64_SOEM_RX_TRACE
BUILD_ASSERT(CONFIG_NET_PKT_CONTROL_BLOCK_SIZE >= sizeof(struct openrt64_rx_stamps));

static atomic_t rx_trace_enabled;
/* Only the SOEM thread consumes this AF_PACKET socket in the lab. */
static struct openrt64_rx_stamps socket_rx_stamps;
static const void *active_rx_buffer;
#if OPENRT64_SOEM_RX_PATH_TRACE
static void wire_mark(struct net_pkt *pkt, enum openrt64_rx_point point, uint64_t now);
#endif

void openrt64_rx_trace_enable(bool enabled)
{
	atomic_set(&rx_trace_enabled, enabled);
}

uint64_t openrt64_rx_irq_stamp(void)
{
	return atomic_get(&rx_trace_enabled) ? openrt64_tx_tsc() : 0;
}

void openrt64_rx_record_descriptor(struct net_pkt *pkt, uint64_t irq, uint64_t descriptor)
{
	/* The packet allocator clears the control block and AF_PACKET clones it. */
	const uint64_t stamps[] = { irq, descriptor };
	memcpy(net_pkt_cb(pkt), stamps, sizeof(stamps));
}

void openrt64_rx_mark(struct net_pkt *pkt, enum openrt64_rx_point point)
{
	uint8_t *stamps = net_pkt_cb(pkt);
	uint64_t irq;
	memcpy(&irq, stamps, sizeof(irq));
	if (irq != 0) {
		const uint64_t now = openrt64_tx_tsc();
		memcpy(stamps + point * sizeof(now), &now, sizeof(now));
#if OPENRT64_SOEM_RX_PATH_TRACE
		wire_mark(pkt, point, now);
#endif
	}
}

void openrt64_rx_copy_stamps(struct net_pkt *pkt, const void *buffer)
{
	if (active_rx_buffer && active_rx_buffer == buffer) {
		memcpy(&socket_rx_stamps, net_pkt_cb(pkt), sizeof(socket_rx_stamps));
	}
}
#endif

#if OPENRT64_SOEM_WIRE_TRACE
enum {
	WIRE_DATA = ETH_HEADERSIZE + sizeof(ec_comt),
	WIRE_SESSION = 1,
	WIRE_SEQUENCE = WIRE_SESSION + sizeof(uint64_t),
	WIRE_CHANNEL_BYTES = WIRE_SEQUENCE + sizeof(uint64_t),
	WIRE_WKC = WIRE_DATA + 2 * WIRE_CHANNEL_BYTES,
};

struct wire_descriptor {
	uint64_t session, sequence, irq, descriptor;
	uint16_t wkc;
	uint8_t output, index;
	bool echo;
#if OPENRT64_SOEM_RX_PATH_TRACE
	uint64_t handoff, worker, queue, dequeue, finish;
	int64_t slot_cutoff_us;
	enum openrt64_rx_outcome outcome;
#endif
};

static struct wire_descriptor wire_descriptors[128];
static unsigned int wire_count, wire_overflow, wire_end_output;
static uint8_t wire_first_output;

void openrt64_wire_start(uint8_t first_output, unsigned int slots)
{
	wire_count = 0;
	wire_overflow = 0;
	wire_first_output = first_output;
	wire_end_output = first_output + slots;
}

unsigned int openrt64_wire_descriptor(const uint8_t *frame, size_t length, uint64_t irq, uint64_t descriptor)
{
	if (length < WIRE_WKC + EC_WKCSIZE ||
	    sys_get_be16(frame + offsetof(ec_etherheadert, etype)) != ETH_P_ECAT) {
		return 0;
	}
	const uint8_t *datagram = frame + ETH_HEADERSIZE;
	const uint8_t *data = frame + WIRE_DATA;
	if (datagram[offsetof(ec_comt, command)] != EC_CMD_LRW ||
	    sys_get_le16(datagram + offsetof(ec_comt, dlength)) != 2 * WIRE_CHANNEL_BYTES ||
	    data[0] < wire_first_output || data[0] >= wire_end_output) {
		return 0;
	}
	if (wire_count == ARRAY_SIZE(wire_descriptors)) {
		++wire_overflow;
		return 0;
	}
	wire_descriptors[wire_count++] = (struct wire_descriptor) {
		.session = sys_get_le64(data + WIRE_SESSION),
		.sequence = sys_get_le64(data + WIRE_SEQUENCE),
		.irq = irq,
		.descriptor = descriptor,
		.wkc = sys_get_le16(frame + WIRE_WKC),
		.output = data[0],
		.index = datagram[offsetof(ec_comt, index)],
		.echo = memcmp(data + WIRE_SESSION, data + WIRE_CHANNEL_BYTES + WIRE_SESSION,
			       WIRE_CHANNEL_BYTES - WIRE_SESSION) == 0,
	};
	return wire_count;
}

#if OPENRT64_SOEM_RX_PATH_TRACE
/* The guest uses one vCPU. Guard updates so disabling the trace freezes the rows. */
static struct wire_descriptor *wire_lookup(unsigned int token, uint64_t descriptor)
{
	if (token == 0 || token > wire_count || !atomic_get(&rx_trace_enabled)) {
		return NULL;
	}
	struct wire_descriptor *row = &wire_descriptors[token - 1];
	return row->descriptor == descriptor ? row : NULL;
}

static unsigned int wire_packet_token(struct net_pkt *pkt)
{
	const uint8_t *cb = net_pkt_cb(pkt);
	unsigned int token;
	memcpy(&token, cb + offsetof(struct openrt64_rx_stamps, wire_token), sizeof(token));
	return token;
}

static uint64_t wire_packet_descriptor(struct net_pkt *pkt)
{
	const uint8_t *cb = net_pkt_cb(pkt);
	uint64_t descriptor;
	memcpy(&descriptor, cb + OPENRT64_RX_DESCRIPTOR * sizeof(descriptor), sizeof(descriptor));
	return descriptor;
}

void openrt64_rx_link(struct net_pkt *pkt, unsigned int token)
{
	uint8_t *cb = net_pkt_cb(pkt);
	memcpy(cb + offsetof(struct openrt64_rx_stamps, wire_token), &token, sizeof(token));
}

static void wire_mark(struct net_pkt *pkt, enum openrt64_rx_point point, uint64_t now)
{
	const unsigned int token = wire_packet_token(pkt);
	if (!token) {
		return;
	}
	const unsigned int key = irq_lock();
	struct wire_descriptor *row = wire_lookup(token, wire_packet_descriptor(pkt));
	if (row) {
		switch (point) {
		case OPENRT64_RX_HANDOFF:
			row->handoff = now;
			break;
		case OPENRT64_RX_WORKER:
			row->worker = now;
			break;
		case OPENRT64_RX_SOCKET_QUEUE:
			row->queue = now;
			break;
		default:
			break;
		}
	}
	irq_unlock(key);
}

void openrt64_rx_dequeue(struct net_pkt *pkt)
{
	const unsigned int token = wire_packet_token(pkt);
	if (!token) {
		return;
	}
	const unsigned int key = irq_lock();
	struct wire_descriptor *row = wire_lookup(token, wire_packet_descriptor(pkt));
	if (row) {
		row->dequeue = openrt64_tx_tsc();
	}
	irq_unlock(key);
}

static void wire_finish(unsigned int token, uint64_t descriptor, enum openrt64_rx_outcome outcome,
			uint64_t now, int64_t slot_cutoff_us)
{
	if (!token) {
		return;
	}
	const unsigned int key = irq_lock();
	struct wire_descriptor *row = wire_lookup(token, descriptor);
	if (row && row->outcome == OPENRT64_RX_PENDING &&
	    (outcome != OPENRT64_RX_STACK_DROP || !row->queue)) {
		row->outcome = outcome;
		row->finish = now ? now : openrt64_tx_tsc();
		row->slot_cutoff_us = slot_cutoff_us;
	}
	irq_unlock(key);
}

void openrt64_rx_driver_drop(unsigned int token, uint64_t descriptor, enum openrt64_rx_outcome reason)
{
	wire_finish(token, descriptor, reason, 0, 0);
}

void openrt64_rx_packet_drop(struct net_pkt *pkt, enum openrt64_rx_outcome reason)
{
	wire_finish(wire_packet_token(pkt), wire_packet_descriptor(pkt), reason, 0, 0);
}

static void wire_socket_result(enum openrt64_rx_outcome outcome, uint64_t read, int64_t slot_cutoff_us)
{
	if (read) {
		wire_finish(socket_rx_stamps.wire_token, socket_rx_stamps.ticks[OPENRT64_RX_DESCRIPTOR],
			    outcome, read, slot_cutoff_us);
	}
}
#endif

void openrt64_wire_print(const char *phase)
{
	printk("PDO WIRE_COUNT %s count=%u overflow=%u\n", phase, wire_count, wire_overflow);
#if OPENRT64_SOEM_RX_PATH_TRACE
	printk("PDO RX_PATH_COUNT %s count=%u\n", phase, wire_count);
#endif
	for (unsigned int i = 0; i < wire_count; ++i) {
		const struct wire_descriptor *row = &wire_descriptors[i];
		printk("PDO WIRE %s output=%u index=%u session=%llu sequence=%llu wkc=%u echo=%u "
		       "irq=%llu descriptor=%llu\n", phase, (unsigned int)row->output, (unsigned int)row->index,
		       (unsigned long long)row->session, (unsigned long long)row->sequence,
		       (unsigned int)row->wkc, (unsigned int)row->echo, (unsigned long long)row->irq,
		       (unsigned long long)row->descriptor);
#if OPENRT64_SOEM_RX_PATH_TRACE
		static const char *const outcomes[] = {
			[OPENRT64_RX_PENDING] = "pending", [OPENRT64_RX_DRIVER_ALLOC] = "driver_alloc",
			[OPENRT64_RX_DRIVER_COPY] = "driver_copy", [OPENRT64_RX_DRIVER_HANDOFF] = "driver_handoff",
			[OPENRT64_RX_STACK_DROP] = "stack_drop", [OPENRT64_RX_CLONE_ALLOC] = "clone_alloc",
			[OPENRT64_RX_CLONE_DROP] = "clone_drop", [OPENRT64_RX_SOCKET_COPY] = "socket_copy",
			[OPENRT64_RX_EXPIRED] = "expired", [OPENRT64_RX_MISMATCH] = "mismatch",
			[OPENRT64_RX_MATCHED] = "matched",
		};
		printk("PDO RX_PATH %s descriptor=%llu handoff=%llu worker=%llu queue=%llu dequeue=%llu "
		       "finish=%llu outcome=%s slot_cutoff_us=%lld\n", phase, (unsigned long long)row->descriptor,
		       (unsigned long long)row->handoff, (unsigned long long)row->worker,
		       (unsigned long long)row->queue, (unsigned long long)row->dequeue,
		       (unsigned long long)row->finish, outcomes[row->outcome], (long long)row->slot_cutoff_us);
#endif
	}
}
#endif

static struct sockaddr_ll packet_address(int ifindex)
{
	return (struct sockaddr_ll) {
		.sll_family = AF_PACKET,
		.sll_protocol = htons(ETH_P_ECAT),
		.sll_ifindex = ifindex,
	};
}

static int open_packet_socket(int ifindex)
{
	const struct sockaddr_ll link = packet_address(ifindex);
	const int socket = zsock_socket(AF_PACKET, SOCK_RAW, link.sll_protocol);
	if (socket >= 0 && zsock_bind(socket, (const struct sockaddr *)&link, sizeof(link)) < 0) {
		zsock_close(socket);
		return -1;
	}
	return socket;
}

int ecx_setupnic(ecx_portt *port, const char *ifname, int secondary)
{
	if (secondary) {
		return 0;
	}
	port->socket = -1;
	if (!ifname || strcmp(ifname, "default") != 0) {
		return 0;
	}
	struct net_if *iface = net_if_get_default();
	if (!iface || !net_if_is_up(iface)) {
		return 0;
	}
	const struct net_linkaddr *mac = net_if_get_link_addr(iface);
	if (!mac || mac->len != NET_ETH_ADDR_LEN) {
		return 0;
	}
	port->ifindex = net_if_get_by_iface(iface);
	port->socket = open_packet_socket(port->ifindex);
	if (port->socket < 0) {
		return 0;
	}
	port->reopening = false;
	port->lastidx = 0;
	port->next_pdo_wire_index = EC_MAXBUF;
	port->rejected_frames = 0;
	port->wrong_register_frames = 0;
	port->pdo_rx_budget_exhaustions = 0;
	port->pdo_reuse_deferrals = 0;
	port->pdo_timing = NULL;
	/* Exercise the guard with a 1 ms holdoff in the QEMU lab. */
	port->pdo_reuse_holdoff_cycles = k_us_to_cyc_ceil64(USEC_PER_MSEC);
	for (size_t i = 0; i < ARRAY_SIZE(port->pdo_last_tx_cycles); ++i) {
		port->pdo_last_tx_cycles[i] = UINT64_MAX;
	}
	memset(port->rxbufstat, EC_BUF_EMPTY, sizeof(port->rxbufstat));
	for (size_t idx = 0; idx < EC_MAXBUF; ++idx) {
		uint8_t *frame = port->txbuf[idx];
		memset(frame, 0xff, NET_ETH_ADDR_LEN);
		memcpy(frame + NET_ETH_ADDR_LEN, mac->addr, NET_ETH_ADDR_LEN);
		sys_put_be16(ETH_P_ECAT, frame + offsetof(ec_etherheadert, etype));
	}
	return 1;
}

int ecx_closenic(ecx_portt *port)
{
	const int socket = port->socket;
	port->socket = -1;
	return socket < 0 ? 0 : zsock_close(socket);
}

bool openrt64_soem_reopen(ecx_portt *port)
{
	if (port->socket < 0 || port->reopening) {
		return false;
	}
	for (size_t idx = 0; idx < EC_MAXBUF; ++idx) {
		if (port->rxbufstat[idx] != EC_BUF_EMPTY) {
			return false;
		}
	}

	port->reopening = true;
	if (ecx_closenic(port) < 0) {
		return false;
	}
	/* Preserve transaction indexes and PDO send timestamps across socket replacement. */
	port->socket = open_packet_socket(port->ifindex);
	port->reopen_activity_cycles = k_cycle_get_64();
	port->reopen_discarded = 0;
	return port->socket >= 0;
}

int openrt64_soem_rearm(ecx_portt *port)
{
	if (port->socket < 0 || !port->reopening) {
		return -EINVAL;
	}
	for (unsigned int i = 0; i < SOEM_REOPEN_DRAIN_BUDGET; ++i) {
		const ssize_t received = zsock_recv(port->socket, port->incoming,
						   sizeof(port->incoming), ZSOCK_MSG_DONTWAIT);
		const uint64_t now = k_cycle_get_64();
		if (now < port->reopen_activity_cycles) {
			return -EIO;
		}
		if (received >= 0) {
			++port->reopen_discarded;
			port->reopen_activity_cycles = now;
			continue;
		}
		if (errno != EAGAIN) {
			return -EIO;
		}
		if (now - port->reopen_activity_cycles < k_ms_to_cyc_ceil64(SOEM_REOPEN_QUIET_MS)) {
			return -EAGAIN;
		}
		port->reopening = false;
		return 0;
	}
	return -EAGAIN;
}

void ecx_setbufstat(ecx_portt *port, uint8 idx, int state)
{
	port->rxbufstat[idx] = state;
}

uint8 ecx_getindex(ecx_portt *port)
{
	/* The lab waits for each request before sending the next. */
	uint8 idx = (port->lastidx + 1) % EC_MAXBUF;
	__ASSERT_NO_MSG(port->rxbufstat[port->lastidx] == EC_BUF_EMPTY);
	port->lastidx = idx;
	port->rxbufstat[idx] = EC_BUF_ALLOC;
	return idx;
}

int ecx_outframe_red(ecx_portt *port, uint8 idx)
{
	if (port->socket < 0 || port->reopening) {
		return -1;
	}
	uint8_t *frame = port->txbuf[idx];
	const size_t length = port->txbuflength[idx];
	const size_t wire_bytes = MAX(length, MIN_FRAME_BYTES);
	uint8_t *datagram = frame + ETH_HEADERSIZE;
	const size_t index_offset = offsetof(ec_comt, index);
	const bool new_pdo = port->rxbufstat[idx] == EC_BUF_ALLOC &&
		datagram[offsetof(ec_comt, command)] == EC_CMD_LRW &&
		(sys_get_le16(datagram + offsetof(ec_comt, dlength)) & EC_DATAGRAMFOLLOWS) == 0U;
	uint8_t wire_index = datagram[index_offset];
	if (new_pdo) {
		/* The lab's single-datagram PDOs rotate through the unused wire indexes. */
		wire_index = port->next_pdo_wire_index;
		const uint64_t last_tx = port->pdo_last_tx_cycles[wire_index - EC_MAXBUF];
		const uint64_t now = k_cycle_get_64();
		if (last_tx != UINT64_MAX &&
		    (now < last_tx || now - last_tx < port->pdo_reuse_holdoff_cycles)) {
			/* Preserve this index and let SOEM see a missed exchange without waiting. */
			++port->pdo_reuse_deferrals;
			return -1;
		}
	}
	memset(frame + length, 0, wire_bytes - length);
	const struct sockaddr_ll link = packet_address(port->ifindex);
	struct pdo_nic_timing *timing = OPENRT64_SOEM_TIMING ? port->pdo_timing : NULL;
	if (timing) {
		timing->send_start_cycles = k_cycle_get_64();
		if (timing->slot_cutoff_us > 0 &&
		    (int64_t)k_cyc_to_us_floor64(timing->send_start_cycles) >= timing->slot_cutoff_us) {
			timing->send_cutoff = true;
			return -1;
		}
		if (timing->send_attempts++ == 0) {
			timing->first_send_cycles = timing->send_start_cycles;
		}
	}
	if (new_pdo) {
		datagram[index_offset] = wire_index;
		port->next_pdo_wire_index = wire_index == UINT8_MAX ? EC_MAXBUF : wire_index + 1U;
	}
#if OPENRT64_SOEM_TX_TRACE
	active_tx_trace = timing && timing->slot_cutoff_us > 0 ? timing : NULL;
	if (active_tx_trace) {
		memset(active_tx_trace->tx_cycles, 0, sizeof(active_tx_trace->tx_cycles));
#if OPENRT64_SOEM_TX_TSC
		active_tx_trace->tsc_send_start = openrt64_tx_tsc();
#endif
	}
#endif
	const ssize_t sent = zsock_sendto(port->socket, frame, wire_bytes, ZSOCK_MSG_DONTWAIT,
					 (const struct sockaddr *)&link, sizeof(link));
#if OPENRT64_SOEM_TX_TSC
	if (active_tx_trace) {
		active_tx_trace->tsc_send_end = openrt64_tx_tsc();
	}
#endif
#if OPENRT64_SOEM_TX_POOL_TEST
	if (timing) {
		timing->send_errno = sent < 0 ? errno : 0;
	}
#endif
	if (timing || wire_index >= EC_MAXBUF) {
		const uint64_t finished = k_cycle_get_64();
		if (timing) {
			timing->send_end_cycles = finished;
		}
		if (wire_index >= EC_MAXBUF) {
			/* Retain the timestamp even if the driver reports a send error. */
			port->pdo_last_tx_cycles[wire_index - EC_MAXBUF] = finished;
		}
	}
#if OPENRT64_SOEM_TX_TRACE
	active_tx_trace = NULL;
#endif
	if (sent != (ssize_t)wire_bytes) {
		return -1;
	}
	port->rxbufstat[idx] = EC_BUF_TX;
	return sent;
}

static int match_frame(ecx_portt *port, uint8 idx, ssize_t received)
{
	const uint8_t *ethernet = port->incoming;
	const uint8_t *payload = ethernet + ETH_HEADERSIZE;
	const size_t payload_bytes = port->txbuflength[idx] - ETH_HEADERSIZE;
	const size_t wkc_offset = payload_bytes - EC_WKCSIZE;
	const size_t index_offset = offsetof(ec_comt, index);
	const size_t cmd_offset = offsetof(ec_comt, command);
	const size_t position_offset = offsetof(ec_comt, ADP);
	const size_t register_offset = offsetof(ec_comt, ADO);
	const uint8_t *request = port->txbuf[idx] + ETH_HEADERSIZE;
	const uint8_t command = request[cmd_offset];
	/* The low word of a logical address also stays unchanged in the reply. */
	const bool fixed_address = command == EC_CMD_FPRD || command == EC_CMD_FPWR ||
				   command == EC_CMD_LRW;
	if (received < port->txbuflength[idx] ||
	    sys_get_be16(ethernet + offsetof(ec_etherheadert, etype)) != ETH_P_ECAT ||
	    sys_get_le16(payload) != EC_ECATTYPE + wkc_offset ||
	    payload[index_offset] != request[index_offset] || payload[cmd_offset] != command ||
	    sys_get_le16(payload + offsetof(ec_comt, dlength)) !=
		    sys_get_le16(request + offsetof(ec_comt, dlength)) ||
	    (fixed_address && sys_get_le16(payload + position_offset) !=
			      sys_get_le16(request + position_offset)) ||
	    memcmp(ethernet + NET_ETH_ADDR_LEN, port->txbuf[idx] + NET_ETH_ADDR_LEN,
		   NET_ETH_ADDR_LEN) != 0) {
		return EC_NOFRAME;
	}
	if (sys_get_le16(payload + register_offset) != sys_get_le16(request + register_offset)) {
		++port->wrong_register_frames;
		return EC_NOFRAME;
	}
	memcpy(port->rxbuf[idx], payload, payload_bytes);
	port->rxbufstat[idx] = EC_BUF_COMPLETE;
	return sys_get_le16(payload + wkc_offset);
}

static int64_t uptime_us(void)
{
	return k_cyc_to_us_floor64(k_cycle_get_64());
}

static int wait_until(ecx_portt *port, uint8 idx, int64_t deadline, bool limit_pdo_rx,
		      bool poll_until_deadline)
{
	struct pdo_nic_timing *timing = OPENRT64_SOEM_TIMING ? port->pdo_timing : NULL;
	unsigned int rejected = 0;
#if OPENRT64_SOEM_RX_POLL_TRACE
	struct pdo_rx_poll *poll = timing && timing->slot_cutoff_us > 0 ? &timing->poll : NULL;
	if (poll) {
		/* The timing guest sends one PDO frame per slot. Record unexpected extra waits. */
		const unsigned int waits = poll->waits + 1;
		*poll = (struct pdo_rx_poll){
			.enter = openrt64_tx_tsc(),
			.deadline_us = deadline,
			.waits = waits,
			.outcome = PDO_POLL_DEADLINE,
		};
	}
#endif
	int64_t remaining = deadline - uptime_us();
#if OPENRT64_SOEM_RX_POLL_TRACE
	if (poll) {
		poll->initial_us = remaining;
	}
#endif
	for (; remaining > 0; remaining = deadline - uptime_us()) {
		/* Short recovery and cyclic waits have no room for a tick-aligned socket wait. */
		const bool poll_receive =
			poll_until_deadline || (OPENRT64_SOEM_TIMING && remaining < USEC_PER_MSEC);
		if (!poll_receive) {
			const struct timespec wait = {
				.tv_sec = remaining / USEC_PER_SEC,
				.tv_nsec = (remaining % USEC_PER_SEC) * NSEC_PER_USEC,
			};
			struct zvfs_fd_set ready;
			ZVFS_FD_ZERO(&ready);
			ZVFS_FD_SET(port->socket, &ready);
			const int polled = zvfs_select(port->socket + 1, &ready, NULL, NULL, &wait, NULL);
			if (polled == 0) {
				continue;
			}
			if (polled < 0 || !ZVFS_FD_ISSET(port->socket, &ready) || uptime_us() >= deadline) {
#if OPENRT64_SOEM_RX_POLL_TRACE
				if (poll) {
					poll->outcome = PDO_POLL_SELECT_STOP;
				}
#endif
				break;
			}
		}
#if OPENRT64_SOEM_RX_TRACE
		const bool trace_rx = (OPENRT64_SOEM_RX_PATH_TRACE || (timing && timing->slot_cutoff_us > 0)) &&
				      atomic_get(&rx_trace_enabled);
		if (trace_rx) {
			socket_rx_stamps = (struct openrt64_rx_stamps){ 0 };
			active_rx_buffer = port->incoming;
		}
#endif
#if OPENRT64_SOEM_RX_POLL_TRACE
		if (poll) {
			poll->last_call = openrt64_tx_tsc();
			if (poll->calls++ == 0) {
				poll->first_call = poll->last_call;
			}
		}
#endif
		const ssize_t received = zsock_recv(port->socket, port->incoming,
						   sizeof(port->incoming), ZSOCK_MSG_DONTWAIT);
#if OPENRT64_SOEM_RX_POLL_TRACE
		const uint64_t poll_return = poll ? openrt64_tx_tsc() : 0;
		if (poll) {
			poll->last_return = poll_return;
		}
#endif
#if OPENRT64_SOEM_RX_TRACE
#if OPENRT64_SOEM_RX_POLL_TRACE
		const uint64_t rx_read = trace_rx && received >= 0 ?
			(poll_return ? poll_return : openrt64_tx_tsc()) : 0;
#else
		const uint64_t rx_read = trace_rx && received >= 0 ? openrt64_tx_tsc() : 0;
#endif
		active_rx_buffer = NULL;
#endif
		if (received < 0 && errno != EAGAIN) {
#if OPENRT64_SOEM_RX_POLL_TRACE
			if (poll) {
				poll->outcome = PDO_POLL_SOCKET_ERROR;
			}
#endif
			break;
		}
		if (received < 0) {
#if OPENRT64_SOEM_RX_POLL_TRACE
			if (poll) {
				++poll->empty;
			}
#endif
			if (poll_receive) {
				k_busy_wait(10);
			}
			continue;
		}
		const int64_t received_cycles = k_cycle_get_64();
		if ((int64_t)k_cyc_to_us_floor64(received_cycles) >= deadline) {
#if OPENRT64_SOEM_RX_PATH_TRACE
			wire_socket_result(OPENRT64_RX_EXPIRED, rx_read, timing ? timing->slot_cutoff_us : 0);
#endif
#if OPENRT64_SOEM_RX_POLL_TRACE
			if (poll) {
				poll->outcome = PDO_POLL_EXPIRED;
			}
#endif
			break;
		}
		const int wkc = match_frame(port, idx, received);
#if OPENRT64_SOEM_RX_PATH_TRACE
		wire_socket_result(wkc >= 0 ? OPENRT64_RX_MATCHED : OPENRT64_RX_MISMATCH,
				   rx_read, timing ? timing->slot_cutoff_us : 0);
#endif
		if (wkc >= 0) {
			if (timing) {
				timing->receive_cycles = received_cycles;
#if OPENRT64_SOEM_RX_TRACE
				if (rx_read) {
					timing->rx_stamps = socket_rx_stamps;
					timing->rx_read = rx_read;
				}
#endif
			}
#if OPENRT64_SOEM_RX_POLL_TRACE
			if (poll) {
				poll->rejected = rejected;
				poll->outcome = PDO_POLL_MATCHED;
				poll->leave = openrt64_tx_tsc();
			}
#endif
			return wkc;
		}
		++port->rejected_frames;
		if (limit_pdo_rx && ++rejected == PDO_RX_FRAME_BUDGET) {
			++port->pdo_rx_budget_exhaustions;
#if OPENRT64_SOEM_RX_POLL_TRACE
			if (poll) {
				poll->outcome = PDO_POLL_FRAME_BUDGET;
			}
#endif
			break;
		}
	}
#if OPENRT64_SOEM_RX_POLL_TRACE
	if (poll) {
		poll->rejected = rejected;
		poll->leave = openrt64_tx_tsc();
	}
#endif
	return EC_NOFRAME;
}

int ecx_waitinframe(ecx_portt *port, uint8 idx, int timeout)
{
	if (port->rxbufstat[idx] != EC_BUF_TX) {
		return EC_NOFRAME;
	}
	int64_t deadline = uptime_us() + timeout;
	const struct pdo_nic_timing *timing = OPENRT64_SOEM_TIMING ? port->pdo_timing : NULL;
	if (timing && timing->slot_cutoff_us > 0) {
		/* Preparation and transmission spend time from the same slot budget. */
		deadline = MIN(deadline, timing->slot_cutoff_us);
	}
	return wait_until(port, idx, deadline, true, timeout <= EC_TIMEOUTRET3);
}

int ecx_srconfirm(ecx_portt *port, uint8 idx, int timeout)
{
	const int64_t deadline = uptime_us() + timeout;
	const bool poll_until_deadline = timeout <= EC_TIMEOUTRET3;
	for (int64_t now = uptime_us(); now < deadline; now = uptime_us()) {
		if (ecx_outframe_red(port, idx) < 0) {
			break;
		}
		const int wkc = wait_until(port, idx, MIN(deadline, uptime_us() + EC_TIMEOUTRET),
					   false, poll_until_deadline);
		if (wkc >= 0) {
			return wkc;
		}
	}
	return EC_NOFRAME;
}
