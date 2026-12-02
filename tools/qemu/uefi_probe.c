/* SPDX-License-Identifier: MIT */
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

/* x86-64 UEFI uses the Microsoft x64 calling convention. */
#define EFIAPI __attribute__((ms_abi))

struct efi_guid {
	uint32_t low;
	uint16_t mid, high;
	uint8_t tail[8];
};

struct efi_header {
	uint64_t signature;
	uint32_t revision, size, crc, reserved;
};

struct efi_boot_services {
	struct efi_header header;
	void *services_before_locate_protocol[37];
	uint64_t (EFIAPI *locate_protocol)(const struct efi_guid *, void *, void **);
};

struct efi_config_table {
	struct efi_guid guid;
	const void *table;
};

struct efi_system_table {
	struct efi_header header;
	const uint16_t *vendor;
	uint32_t firmware_revision;
	void *console_and_runtime_services[7];
	struct efi_boot_services *boot;
	size_t table_count;
	const struct efi_config_table *tables;
};

struct tcg2_protocol {
	void *services_before_submit_command[3];
	uint64_t (EFIAPI *submit_command)(void *, uint32_t, uint8_t *, uint32_t, uint8_t *);
};

_Static_assert(offsetof(struct efi_system_table, boot) == 96, "UEFI system table layout");
_Static_assert(offsetof(struct efi_boot_services, locate_protocol) == 320, "UEFI boot services layout");

static const struct efi_guid acpi20_guid = {
	0x8868e871, 0xe4f1, 0x11d3, {0xbc, 0x22, 0x00, 0x80, 0xc7, 0x3c, 0x88, 0x81},
};
static const struct efi_guid tcg2_guid = {
	0x607f766c, 0x7455, 0x42be, {0x93, 0x0b, 0xe4, 0xd7, 0x6d, 0xb2, 0x72, 0x0f},
};

static void out8(uint16_t port, uint8_t value)
{
	__asm__ volatile("outb %0, %1" : : "a"(value), "Nd"(port));
}

static uint8_t in8(uint16_t port)
{
	uint8_t value;
	__asm__ volatile("inb %1, %0" : "=a"(value) : "Nd"(port));
	return value;
}

static void serial(const char *message)
{
	while (*message) {
		for (unsigned int attempt = 0; attempt < 100000; ++attempt) {
			if (in8(0x3fd) & 0x20) {
				out8(0x3f8, *message);
				break;
			}
		}
		++message;
	}
}

static bool same_bytes(const void *left, const void *right, size_t bytes)
{
	const uint8_t *first = left, *second = right;
	for (size_t index = 0; index < bytes; ++index) {
		if (first[index] != second[index]) {
			return false;
		}
	}
	return true;
}

static uint64_t little_endian(const uint8_t *data, size_t bytes)
{
	uint64_t value = 0;
	while (bytes > 0) {
		value = (value << 8) | data[--bytes];
	}
	return value;
}

static uint32_t big_endian32(const uint8_t *data)
{
	return (uint32_t)data[0] << 24 | (uint32_t)data[1] << 16 | (uint32_t)data[2] << 8 | data[3];
}

static bool checksum_valid(const uint8_t *table, size_t bytes)
{
	uint8_t sum = 0;
	for (size_t index = 0; index < bytes; ++index) {
		sum += table[index];
	}
	return sum == 0;
}

static bool has_tpm2_table(const struct efi_system_table *system)
{
	enum { ACPI_HEADER_BYTES = 36, MAX_TABLE_BYTES = 65536 };
	const uint8_t *xsdt = NULL;
	for (size_t index = 0; index < system->table_count; ++index) {
		const struct efi_config_table *entry = &system->tables[index];
		if (same_bytes(&entry->guid, &acpi20_guid, sizeof(acpi20_guid))) {
			const uint8_t *rsdp = entry->table;
			if (!rsdp || !same_bytes(rsdp, "RSD PTR ", 8) || rsdp[15] < 2 ||
			    little_endian(rsdp + 20, 4) != 36 || !checksum_valid(rsdp, 36)) {
				return false;
			}
			xsdt = (const uint8_t *)(uintptr_t)little_endian(rsdp + 24, 8);
			break;
		}
	}
	if (!xsdt || !same_bytes(xsdt, "XSDT", 4)) {
		return false;
	}
	const size_t length = little_endian(xsdt + 4, 4);
	if (length < ACPI_HEADER_BYTES || length > MAX_TABLE_BYTES ||
	    (length - ACPI_HEADER_BYTES) % 8 || !checksum_valid(xsdt, length)) {
		return false;
	}
	for (size_t offset = ACPI_HEADER_BYTES; offset < length; offset += 8) {
		const uint8_t *table = (const uint8_t *)(uintptr_t)little_endian(xsdt + offset, 8);
		if (table && same_bytes(table, "TPM2", 4)) {
			const size_t size = little_endian(table + 4, 4);
			return size >= 52 && size <= MAX_TABLE_BYTES && checksum_valid(table, size);
		}
	}
	return false;
}

static bool read_tpm2_family(struct tcg2_protocol *tcg2)
{
	/* TPM2_GetCapability: TPM_CAP_TPM_PROPERTIES, TPM_PT_FAMILY_INDICATOR, count 1. */
	uint8_t request[] = {
		0x80, 0x01, 0, 0, 0, 22, 0, 0, 1, 0x7a,
		0, 0, 0, 6, 0, 0, 1, 0, 0, 0, 0, 1,
	};
	uint8_t response[64] = {0};
	return tcg2->submit_command(tcg2, sizeof(request), request, sizeof(response), response) == 0 &&
	       response[0] == 0x80 && response[1] == 0x01 && big_endian32(response + 2) == 27 &&
	       big_endian32(response + 6) == 0 && big_endian32(response + 11) == 6 &&
	       big_endian32(response + 15) == 1 && big_endian32(response + 19) == 0x100 &&
	       big_endian32(response + 23) == 0x322e3000; /* ASCII "2.0\0" */
}

uint64_t EFIAPI efi_main(void *image, const struct efi_system_table *system)
{
	(void)image;
	out8(0x3f9, 0);
	out8(0x3fb, 0x80);
	out8(0x3f8, 1);
	out8(0x3f9, 0);
	out8(0x3fb, 3);
	out8(0x3fc, 3);
	if (!system || system->header.signature != UINT64_C(0x5453595320494249) ||
	    system->header.size < sizeof(*system) || !system->boot) {
		serial("\r\nOPENRT64_UEFI_FAIL\r\n");
	} else {
		serial("\r\nOPENRT64_UEFI_PASS\r\n");
		bool acpi = has_tpm2_table(system);
		serial(acpi ? "OPENRT64_TPM2_ACPI_PRESENT\r\n" : "OPENRT64_TPM2_ACPI_ABSENT\r\n");
		void *protocol = NULL;
		if (system->boot->locate_protocol(&tcg2_guid, NULL, &protocol) != 0 || !protocol) {
			serial("OPENRT64_TPM2_UNAVAILABLE\r\n");
		} else if (read_tpm2_family(protocol)) {
			serial("OPENRT64_TPM2_COMMAND_PASS\r\n");
		} else {
			serial("OPENRT64_TPM2_COMMAND_FAIL\r\n");
		}
	}
	/* Standalone QEMU exits here. Xen's runner collects serial and destroys its guest. */
	__asm__ volatile("outl %0, %1" : : "a"(UINT32_C(0x20)), "Nd"((uint16_t)0xf4));
	for (;;) {
		__asm__ volatile("hlt");
	}
}
