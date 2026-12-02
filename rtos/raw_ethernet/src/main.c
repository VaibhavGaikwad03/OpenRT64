/* SPDX-License-Identifier: MIT */
#include <errno.h>
#include <string.h>
#include <zephyr/kernel.h>
/* Zephyr 4.4.1's IPv4-off inline fallback leaves its parameters unused. */
#pragma GCC diagnostic push
#pragma GCC diagnostic ignored "-Wunused-parameter"
#include <zephyr/net/ethernet.h>
#include <zephyr/net/socket.h>
#pragma GCC diagnostic pop
#include <zephyr/sys/printk.h>
#include <zephyr/sys/sys_io.h>

enum {
	FRAME_BYTES = 60,
	INDEX_OFFSET = 17,
	STATUS_OFFSET = 26,
	WKC_OFFSET = 28,
};

/* EtherCAT broadcast read of the 2-byte AL status register at 0x0130. */
static const uint8_t broadcast_read[FRAME_BYTES] = {
	0xff, 0xff, 0xff, 0xff, 0xff, 0xff,
	0, 0, 0, 0, 0, 0,
	0x88, 0xa4, 0x0e, 0x10, 0x07, 0, 0, 0, 0x30, 0x01, 2, 0, 0, 0, 0, 0, 0, 0,
};

static int exchange(int socket, const struct sockaddr_ll *link, const uint8_t *mac,
		    uint8_t index, int timeout_ms)
{
	uint8_t request[FRAME_BYTES];
	memcpy(request, broadcast_read, sizeof(request));
	memcpy(request + 6, mac, 6);
	request[INDEX_OFFSET] = index;
	ssize_t result = zsock_sendto(socket, request, sizeof(request), 0,
				     (const struct sockaddr *)link, sizeof(*link));
	if (result != sizeof(request)) {
		return result < 0 ? -errno : -EIO;
	}

	struct zsock_pollfd ready = { .fd = socket, .events = ZSOCK_POLLIN };
	const int64_t stop = k_uptime_get() + timeout_ms;
	for (int64_t remaining = timeout_ms; remaining > 0; remaining = stop - k_uptime_get()) {
		result = zsock_poll(&ready, 1, (int)remaining);
		if (result <= 0) {
			return result == 0 ? -ETIMEDOUT : -errno;
		}
		if (!(ready.revents & ZSOCK_POLLIN)) {
			return -EIO;
		}
		uint8_t frame[FRAME_BYTES];
		result = zsock_recv(socket, frame, sizeof(frame), ZSOCK_MSG_DONTWAIT);
		if (result < 0 && errno != EAGAIN) {
			return -errno;
		}
		if (result >= WKC_OFFSET + 2 &&
		    memcmp(frame + 6, request + 6, 12) == 0 &&
		    frame[WKC_OFFSET] == 1U && frame[WKC_OFFSET + 1] == 0U) {
			return frame[STATUS_OFFSET] | (frame[STATUS_OFFSET + 1] << 8);
		}
	}
	return -ETIMEDOUT;
}

static bool raw_ethernet_test(void)
{
	struct net_if *iface = net_if_get_default();
	if (!iface || !net_if_is_up(iface)) {
		printk("RAW Ethernet interface unavailable\n");
		return false;
	}
	const struct net_linkaddr *mac = net_if_get_link_addr(iface);
	const int socket = zsock_socket(AF_PACKET, SOCK_RAW, htons(ETH_P_ECAT));
	if (socket < 0) {
		printk("RAW socket errno=%d\n", errno);
		return false;
	}
	const struct sockaddr_ll link = {
		.sll_family = AF_PACKET,
		.sll_protocol = htons(ETH_P_ECAT),
		.sll_ifindex = net_if_get_by_iface(iface),
	};
	if (zsock_bind(socket, (const struct sockaddr *)&link, sizeof(link)) < 0) {
		printk("RAW bind errno=%d\n", errno);
		zsock_close(socket);
		return false;
	}

	const int readback = exchange(socket, &link, mac->addr, 0x41, 1000);
	const int64_t start = k_uptime_get();
	const int silent = exchange(socket, &link, mac->addr, 0x42, 80);
	const int64_t elapsed = k_uptime_get() - start;
	zsock_close(socket);
	printk("RAW al_status=%d silent_result=%d silent_elapsed_ms=%lld\n",
	       readback, silent, (long long)elapsed);
	return readback == 2 && silent == -ETIMEDOUT && elapsed >= 80;
}

int main(void)
{
	const bool passed = raw_ethernet_test();
	printk("OPENRT64 RAW ETHERNET %s\n", passed ? "PASS" : "FAIL");
	sys_out32(passed ? 0x20 : 0x21, 0xf4);
	return 0;
}
