/* SPDX-License-Identifier: MIT */
#include <stdio.h>
#include <soem/soem.h>

static ecx_contextt context;

int main(int argc, char **argv)
{
	if (argc != 2) {
		fprintf(stderr, "Usage: soem-probe interface\n");
		return 2;
	}
	if (!ecx_init(&context, argv[1])) {
		fprintf(stderr, "SOEM could not open %s\n", argv[1]);
		return 1;
	}

	uint16 status = 0;
	const int wkc = ecx_BRD(&context.port, 0, ECT_REG_ALSTAT, sizeof(status), &status, 250000);
	const uint16 observed = etohs(status);
	const int timeout = ecx_BRD(&context.port, 0, ECT_REG_ALSTAT, sizeof(status), &status, 30000);
	ecx_close(&context);
	printf("SOEM working_counter=%d status=0x%04x silent_result=%d\n",
	       wkc, (unsigned int)observed, timeout);
	return wkc == 1 && observed == 2U && timeout == EC_NOFRAME ? 0 : 1;
}
