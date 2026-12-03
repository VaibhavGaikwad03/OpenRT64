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

enum { MIN_FRAME_BYTES = 60 };

static struct sockaddr_ll packet_address(int ifindex)
{
	return (struct sockaddr_ll) {
		.sll_family = AF_PACKET,
		.sll_protocol = htons(ETH_P_ECAT),
		.sll_ifindex = ifindex,
	};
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
	const struct sockaddr_ll link = packet_address(port->ifindex);
	const int socket = zsock_socket(AF_PACKET, SOCK_RAW, link.sll_protocol);
	if (socket < 0) {
		return 0;
	}
	if (zsock_bind(socket, (const struct sockaddr *)&link, sizeof(link)) < 0) {
		zsock_close(socket);
		return 0;
	}
	port->socket = socket;
	port->lastidx = 0;
	port->rejected_frames = 0;
	port->wrong_register_frames = 0;
	port->pdo_timing = NULL;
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
	uint8_t *frame = port->txbuf[idx];
	const size_t length = port->txbuflength[idx];
	const size_t wire_bytes = MAX(length, MIN_FRAME_BYTES);
	memset(frame + length, 0, wire_bytes - length);
	const struct sockaddr_ll link = packet_address(port->ifindex);
	struct pdo_nic_timing *timing = OPENRT64_SOEM_TIMING ? port->pdo_timing : NULL;
	if (timing) {
		timing->send_start_cycles = k_cycle_get_64();
		if (timing->send_attempts++ == 0) {
			timing->first_send_cycles = timing->send_start_cycles;
		}
	}
	const ssize_t sent = zsock_sendto(port->socket, frame, wire_bytes, ZSOCK_MSG_DONTWAIT,
					 (const struct sockaddr *)&link, sizeof(link));
	if (timing) {
		timing->send_end_cycles = k_cycle_get_64();
	}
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
	    payload[offsetof(ec_comt, index)] != idx || payload[cmd_offset] != command ||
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

static int wait_until(ecx_portt *port, uint8 idx, int64_t deadline)
{
	struct pdo_nic_timing *timing = OPENRT64_SOEM_TIMING ? port->pdo_timing : NULL;
	for (int64_t remaining = deadline - uptime_us(); remaining > 0;
	     remaining = deadline - uptime_us()) {
		/* Avoid a tick-aligned sleep inside the scheduled PDO receive budget. */
		const bool short_wait = OPENRT64_SOEM_TIMING && remaining < USEC_PER_MSEC;
		if (!short_wait) {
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
				break;
			}
		}
		const ssize_t received = zsock_recv(port->socket, port->incoming,
						   sizeof(port->incoming), ZSOCK_MSG_DONTWAIT);
		if (received < 0 && errno != EAGAIN) {
			break;
		}
		if (received < 0) {
			if (short_wait) {
				k_busy_wait(10);
			}
			continue;
		}
		const int64_t received_cycles = k_cycle_get_64();
		if ((int64_t)k_cyc_to_us_floor64(received_cycles) >= deadline) {
			break;
		}
		const int wkc = match_frame(port, idx, received);
		if (wkc >= 0) {
			if (timing) {
				timing->receive_cycles = received_cycles;
			}
			return wkc;
		}
		++port->rejected_frames;
	}
	return EC_NOFRAME;
}

int ecx_waitinframe(ecx_portt *port, uint8 idx, int timeout)
{
	if (port->rxbufstat[idx] != EC_BUF_TX) {
		return EC_NOFRAME;
	}
	return wait_until(port, idx, uptime_us() + timeout);
}

int ecx_srconfirm(ecx_portt *port, uint8 idx, int timeout)
{
	const int64_t deadline = uptime_us() + timeout;
	for (int64_t now = uptime_us(); now < deadline; now = uptime_us()) {
		if (ecx_outframe_red(port, idx) < 0) {
			break;
		}
		const int wkc = wait_until(port, idx, MIN(deadline, uptime_us() + EC_TIMEOUTRET));
		if (wkc >= 0) {
			return wkc;
		}
	}
	return EC_NOFRAME;
}
