/* SPDX-License-Identifier: MIT */
#include "ivshmem_peer.h"
#include <windows.h>
#include <cfgmgr32.h>
#include <winioctl.h>
#include <inttypes.h>
#include <stddef.h>
#include <stdio.h>
#include <stdlib.h>
#include <wchar.h>

/* Public AMD64 userspace ABI of the virtio-win IVSHMEM driver. */
static GUID ivshmem_interface = {
	0xdf576976, 0x569d, 0x4672, {0x95, 0xa0, 0xf5, 0x7e, 0x4e, 0xa0, 0xb2, 0x10},
};
#define IVSHMEM_MAP CTL_CODE(FILE_DEVICE_UNKNOWN, 0x802, METHOD_BUFFERED, FILE_ANY_ACCESS)
#define IVSHMEM_UNMAP CTL_CODE(FILE_DEVICE_UNKNOWN, 0x803, METHOD_BUFFERED, FILE_ANY_ACCESS)
enum { IVSHMEM_CACHED = 1 };

struct ivshmem_mapping {
	uint16_t peer;
	uint64_t bytes;
	void *address;
	uint16_t vectors;
};

_Static_assert(sizeof(struct ivshmem_mapping) == 32 &&
	       offsetof(struct ivshmem_mapping, bytes) == 8 &&
	       offsetof(struct ivshmem_mapping, address) == 16 &&
	       offsetof(struct ivshmem_mapping, vectors) == 24, "IVSHMEM AMD64 ABI mismatch");

static void windows_error(const char *operation, DWORD error)
{
	fprintf(stderr, "IVSHMEM FAIL: %s (Windows error %lu)\n", operation, (unsigned long)error);
}

static HANDLE open_device(void)
{
	ULONG length = 0;
	CONFIGRET status = CM_Get_Device_Interface_List_SizeW(
		&length, &ivshmem_interface, NULL, CM_GET_DEVICE_INTERFACE_LIST_PRESENT);
	if (status != CR_SUCCESS || length == 0) {
		fprintf(stderr, "IVSHMEM FAIL: could not size the interface list (CONFIGRET 0x%lx)\n",
			(unsigned long)status);
		return INVALID_HANDLE_VALUE;
	}

	wchar_t *paths = calloc(length, sizeof(*paths));
	if (paths == NULL) {
		fprintf(stderr, "IVSHMEM FAIL: could not allocate the interface list\n");
		return INVALID_HANDLE_VALUE;
	}
	status = CM_Get_Device_Interface_ListW(
		&ivshmem_interface, NULL, paths, length, CM_GET_DEVICE_INTERFACE_LIST_PRESENT);
	HANDLE device = INVALID_HANDLE_VALUE;
	if (status != CR_SUCCESS) {
		fprintf(stderr, "IVSHMEM FAIL: could not list device interfaces (CONFIGRET 0x%lx)\n",
			(unsigned long)status);
	} else if (paths[0] == L'\0') {
		fprintf(stderr, "IVSHMEM FAIL: no present Windows IVSHMEM device interface\n");
	} else if (paths[wcslen(paths) + 1U] != L'\0') {
		fprintf(stderr, "IVSHMEM FAIL: more than one IVSHMEM interface is present\n");
	} else {
		device = CreateFileW(paths, 0, 0, NULL, OPEN_EXISTING, 0, NULL);
		if (device == INVALID_HANDLE_VALUE) {
			windows_error("could not open the Windows IVSHMEM interface", GetLastError());
		}
	}
	free(paths);
	return device;
}

static bool validate_view(void *address, uint64_t bytes, DWORD *protection)
{
	if (address == NULL || bytes < OPENRT64_CHANNEL_BYTES ||
	    (uintptr_t)address % OPENRT64_CHANNEL_ALIGNMENT != 0) {
		fprintf(stderr, "IVSHMEM FAIL: shared mapping is missing, too small or misaligned\n");
		return false;
	}

	MEMORY_BASIC_INFORMATION region;
	if (VirtualQuery(address, &region, sizeof(region)) == 0) {
		windows_error("could not inspect the shared mapping", GetLastError());
		return false;
	}

	const uintptr_t offset = (uintptr_t)address - (uintptr_t)region.BaseAddress;
	if (region.State != MEM_COMMIT || region.Protect != PAGE_READWRITE ||
	    offset > region.RegionSize || region.RegionSize - offset < OPENRT64_CHANNEL_BYTES) {
		fprintf(stderr, "IVSHMEM FAIL: unsuitable mapping protection or range (0x%lx)\n",
			(unsigned long)region.Protect);
		return false;
	}
	*protection = region.Protect;
	return true;
}

static int run_mode(struct openrt64_channel *channel, enum ivshmem_peer_mode mode, uint32_t value)
{
	switch (mode) {
	case IVSHMEM_PEER_INIT:
		openrt64_channel_init(channel);
		break;
	case IVSHMEM_PEER_PROBE:
		break;
	case IVSHMEM_PEER_GET_PERIOD:
		return run_ivshmem_telemetry_command(channel, OPENRT64_TELEMETRY_PERIOD, 0U);
	case IVSHMEM_PEER_GET_COUNT:
		return run_ivshmem_telemetry_command(channel, OPENRT64_TELEMETRY_COUNT, 0U);
	case IVSHMEM_PEER_SET_PERIOD:
		return run_ivshmem_telemetry_command(channel, OPENRT64_SET_TELEMETRY_PERIOD, value);
	default:
		exercise_ivshmem_peer(channel, mode);
		break;
	}
	return EXIT_SUCCESS;
}

static int run_device(enum ivshmem_peer_mode mode, uint32_t value)
{
	HANDLE device = open_device();
	if (device == INVALID_HANDLE_VALUE) {
		return EXIT_FAILURE;
	}

	uint8_t cache_mode = IVSHMEM_CACHED;
	struct ivshmem_mapping map = {0};
	DWORD returned = 0;
	if (!DeviceIoControl(device, IVSHMEM_MAP, &cache_mode, sizeof(cache_mode),
			     &map, sizeof(map), &returned, NULL)) {
		windows_error("cached IVSHMEM mapping request failed", GetLastError());
		CloseHandle(device);
		return EXIT_FAILURE;
	}

	DWORD protection;
	bool valid = returned == sizeof(map);
	if (valid) {
		valid = validate_view(map.address, map.bytes, &protection);
	} else {
		fprintf(stderr, "IVSHMEM FAIL: unexpected length for the driver mapping response\n");
	}
	int result = EXIT_FAILURE;
	if (valid) {
		printf("OPENRT64 WINDOWS IVSHMEM MAP peer=%u bytes=%" PRIu64 " protection=0x%lx cache=cached\n",
		       (unsigned int)map.peer, map.bytes, (unsigned long)protection);
		result = run_mode(map.address, mode, value);
	}
	if (!DeviceIoControl(device, IVSHMEM_UNMAP, NULL, 0, NULL, 0, &returned, NULL)) {
		windows_error("IVSHMEM unmap request failed", GetLastError());
		if (result == EXIT_SUCCESS) {
			result = EXIT_FAILURE;
		}
	}
	CloseHandle(device);
	return result;
}

static int run_backing_file(const wchar_t *path, enum ivshmem_peer_mode mode, uint32_t value)
{
	HANDLE file = CreateFileW(path, GENERIC_READ | GENERIC_WRITE, FILE_SHARE_READ | FILE_SHARE_WRITE,
				  NULL, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, NULL);
	if (file == INVALID_HANDLE_VALUE) {
		windows_error("could not open the backing file", GetLastError());
		return EXIT_FAILURE;
	}
	LARGE_INTEGER size;
	if (!GetFileSizeEx(file, &size)) {
		windows_error("could not determine the backing file size", GetLastError());
		CloseHandle(file);
		return EXIT_FAILURE;
	}
	if (size.QuadPart < OPENRT64_CHANNEL_BYTES) {
		fprintf(stderr, "IVSHMEM FAIL: backing file too small\n");
		CloseHandle(file);
		return EXIT_FAILURE;
	}
	HANDLE mapping = CreateFileMappingW(file, NULL, PAGE_READWRITE, 0, 0, NULL);
	if (mapping == NULL) {
		windows_error("could not create the backing file mapping", GetLastError());
		CloseHandle(file);
		return EXIT_FAILURE;
	}
	void *view = MapViewOfFile(mapping, FILE_MAP_WRITE, 0, 0, OPENRT64_CHANNEL_BYTES);
	if (view == NULL) {
		windows_error("could not map the backing file", GetLastError());
	}
	CloseHandle(mapping);
	CloseHandle(file);
	if (view == NULL) {
		return EXIT_FAILURE;
	}

	DWORD protection;
	const bool valid = validate_view(view, (uint64_t)size.QuadPart, &protection);
	const int result = valid ? run_mode(view, mode, value) : EXIT_FAILURE;
	if (!UnmapViewOfFile(view)) {
		windows_error("could not unmap the backing file", GetLastError());
		return result == EXIT_SUCCESS ? EXIT_FAILURE : result;
	}
	return result;
}

static enum ivshmem_peer_mode parse_mode(const wchar_t *name)
{
	static const wchar_t *const names[] = {
		[IVSHMEM_PEER_INVALID] = L"",
		[IVSHMEM_PEER_INIT] = L"init",
		[IVSHMEM_PEER_PROBE] = L"probe",
		[IVSHMEM_PEER_ORIGINAL] = L"original",
		[IVSHMEM_PEER_REPLACEMENT] = L"replacement",
		[IVSHMEM_PEER_SERVER_RESTART] = L"server-restart",
		[IVSHMEM_PEER_TELEMETRY] = L"telemetry",
		[IVSHMEM_PEER_GET_PERIOD] = L"get-period",
		[IVSHMEM_PEER_GET_COUNT] = L"get-count",
		[IVSHMEM_PEER_SET_PERIOD] = L"set-period",
	};
	for (size_t mode = 1; mode < sizeof(names) / sizeof(names[0]); ++mode) {
		if (wcscmp(name, names[mode]) == 0) {
			return (enum ivshmem_peer_mode)mode;
		}
	}
	return IVSHMEM_PEER_INVALID;
}

static bool parse_period(const wchar_t *argument, uint32_t *period)
{
	uint32_t value = 0;
	for (; *argument != L'\0'; ++argument) {
		if (*argument < L'0' || *argument > L'9') {
			return false;
		}
		value = 10U * value + (uint32_t)(*argument - L'0');
		if (value > OPENRT64_TELEMETRY_MAX_MS) {
			return false;
		}
	}
	*period = value;
	return value >= OPENRT64_TELEMETRY_MIN_MS;
}

int wmain(int argc, wchar_t **argv)
{
	if (argc < 3 || argc > 4) {
		fprintf(stderr, "Usage: ivshmem-peer.exe --device probe|original|replacement|server-restart|telemetry\n"
				"       ivshmem-peer.exe BACKING_FILE init|original|replacement|server-restart|telemetry\n"
				"       ivshmem-peer.exe {--device|BACKING_FILE} get-period|get-count|set-period MS\n");
		return EXIT_FAILURE;
	}
	const bool device = wcscmp(argv[1], L"--device") == 0;
	const enum ivshmem_peer_mode mode = parse_mode(argv[2]);
	if (mode == IVSHMEM_PEER_INVALID || mode == (device ? IVSHMEM_PEER_INIT : IVSHMEM_PEER_PROBE)) {
		fprintf(stderr, "IVSHMEM FAIL: unsupported mode for the selected mapping\n");
		return EXIT_FAILURE;
	}
	uint32_t value = 0;
	if (mode == IVSHMEM_PEER_SET_PERIOD) {
		if (argc != 4 || !parse_period(argv[3], &value)) {
			fprintf(stderr, "IVSHMEM FAIL: set-period expects a whole number of milliseconds from %d to %d\n",
				OPENRT64_TELEMETRY_MIN_MS, OPENRT64_TELEMETRY_MAX_MS);
			return EXIT_FAILURE;
		}
	} else if (argc != 3) {
		fprintf(stderr, "IVSHMEM FAIL: unexpected command argument\n");
		return EXIT_FAILURE;
	}
	return device ? run_device(mode, value) : run_backing_file(argv[1], mode, value);
}
