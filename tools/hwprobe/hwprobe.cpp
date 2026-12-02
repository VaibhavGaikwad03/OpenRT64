// SPDX-License-Identifier: MIT
#define WIN32_LEAN_AND_MEAN
#define NOMINMAX
#define _WIN32_WINNT 0x0A00
#include <windows.h>
#include <setupapi.h>
#include <cpuid.h>

#include <algorithm>
#include <array>
#include <cstddef>
#include <cstdint>
#include <cstring>
#include <cwchar>
#include <iomanip>
#include <iostream>
#include <numeric>
#include <optional>
#include <string>
#include <string_view>
#include <system_error>
#include <thread>
#include <utility>
#include <vector>

namespace {

using Flag = std::optional<bool>;
using Bytes = std::vector<unsigned char>;
using Registers = std::array<unsigned int, 4>;

Registers cpuid(unsigned int leaf, unsigned int subleaf = 0) {
    Registers r{};
    __cpuid_count(leaf, subleaf, r[0], r[1], r[2], r[3]);
    return r;
}

bool bit(unsigned int value, unsigned int index) {
    return (value & (1U << index)) != 0;
}

const char* flag_text(Flag value) {
    if (!value) return "unknown";
    return *value ? "yes" : "no";
}

std::string cpu_vendor(const Registers& r) {
    const std::array vendor_words{r[1], r[3], r[2]};
    return {reinterpret_cast<const char*>(vendor_words.data()), 12};
}

std::string cpu_brand(unsigned int last_extended_leaf) {
    if (last_extended_leaf < 0x80000004U) return "unknown";
    std::array<char, 49> brand{};
    for (unsigned int i = 0; i < 3; ++i) {
        const auto words = cpuid(0x80000002U + i);
        std::memcpy(brand.data() + 16 * i, words.data(), 16);
    }
    std::string name(brand.data());
    const auto start = name.find_first_not_of(' ');
    if (start == std::string::npos) return "unknown";
    return name.substr(start, name.find_last_not_of(' ') - start + 1);
}

enum Feature { vmx, hypervisor, apic, x2apic, tsc, deadline, invariant_tsc, arat, hybrid, feature_count };
constexpr std::array<const char*, feature_count> feature_names{
    "Intel VT-x VMX bit", "Hypervisor present bit", "Local APIC", "x2APIC",
    "TSC instruction", "TSC-deadline local APIC timer", "Invariant TSC",
    "Always-running APIC timer (Intel ARAT)", "Intel hybrid bit"
};

enum class CoreType { performance, efficient, unknown };

struct Processor {
    WORD group;
    BYTE number;
    bool sampled = false;
    CoreType type = CoreType::unknown;
    std::optional<unsigned int> apic_id;
    std::array<Flag, feature_count> features{};
};

struct Core {
    BYTE efficiency_class;
    std::vector<Processor> processors;
};

struct Topology {
    std::vector<Core> cores;
    unsigned int packages = 0;
    unsigned int groups = 0;
    unsigned int active_logicals = 0;
};

template<typename T>
T topology_value(const Bytes& buffer, std::size_t offset) {
    T value{};
    std::memcpy(&value, buffer.data() + offset, sizeof(value));
    return value;
}

std::optional<Topology> read_topology() {
    DWORD size = 0;
    if (GetLogicalProcessorInformationEx(RelationAll, nullptr, &size) ||
        GetLastError() != ERROR_INSUFFICIENT_BUFFER || size == 0) return {};

    Bytes buffer(size);
    if (!GetLogicalProcessorInformationEx(RelationAll,
            reinterpret_cast<PSYSTEM_LOGICAL_PROCESSOR_INFORMATION_EX>(buffer.data()), &size)) return {};

    using Record = SYSTEM_LOGICAL_PROCESSOR_INFORMATION_EX;
    constexpr auto header_size = offsetof(Record, Processor);
    constexpr auto core_prefix = header_size + offsetof(PROCESSOR_RELATIONSHIP, GroupMask);
    constexpr auto group_prefix = header_size + offsetof(GROUP_RELATIONSHIP, GroupInfo);
    Topology topology;
    for (std::size_t offset = 0; offset < size;) {
        if (size - offset < header_size) return {};
        const auto start = offset;
        const auto relationship = topology_value<LOGICAL_PROCESSOR_RELATIONSHIP>(
            buffer, start + offsetof(Record, Relationship));
        const auto record_size = topology_value<DWORD>(buffer, start + offsetof(Record, Size));
        if (record_size < header_size || record_size > size - offset) return {};
        offset += record_size;

        if (relationship == RelationProcessorPackage) ++topology.packages;
        if (relationship == RelationGroup) {
            if (record_size < group_prefix) return {};
            const auto group_count = topology_value<WORD>(
                buffer, start + header_size + offsetof(GROUP_RELATIONSHIP, ActiveGroupCount));
            if (group_count > (record_size - group_prefix) / sizeof(PROCESSOR_GROUP_INFO)) return {};
            topology.groups = group_count;
            for (WORD i = 0; i < group_count; ++i) {
                const auto group = topology_value<PROCESSOR_GROUP_INFO>(
                    buffer, start + group_prefix + i * sizeof(PROCESSOR_GROUP_INFO));
                topology.active_logicals += group.ActiveProcessorCount;
            }
        }
        if (relationship != RelationProcessorCore) continue;
        if (record_size < core_prefix) return {};
        const auto group_count = topology_value<WORD>(
            buffer, start + header_size + offsetof(PROCESSOR_RELATIONSHIP, GroupCount));
        if (group_count > (record_size - core_prefix) / sizeof(GROUP_AFFINITY)) return {};
        const auto efficiency = topology_value<BYTE>(
            buffer, start + header_size + offsetof(PROCESSOR_RELATIONSHIP, EfficiencyClass));
        Core core{efficiency, {}};
        for (WORD i = 0; i < group_count; ++i) {
            const auto affinity = topology_value<GROUP_AFFINITY>(
                buffer, start + core_prefix + i * sizeof(GROUP_AFFINITY));
            for (BYTE logical = 0; logical < sizeof(KAFFINITY) * 8; ++logical) {
                if (affinity.Mask & (KAFFINITY{1} << logical)) {
                    Processor processor{};
                    processor.group = affinity.Group;
                    processor.number = logical;
                    core.processors.push_back(processor);
                }
            }
        }
        if (core.processors.empty()) return {};
        topology.cores.push_back(std::move(core));
    }
    if (topology.cores.empty() || topology.packages == 0 || topology.groups == 0) return {};
    const auto logicals = std::accumulate(topology.cores.begin(), topology.cores.end(), std::size_t{},
        [](std::size_t total, const Core& core) { return total + core.processors.size(); });
    if (logicals != topology.active_logicals) return {};
    return topology;
}

void sample_processor(Processor& processor, bool intel) {
    GROUP_AFFINITY affinity{};
    affinity.Group = processor.group;
    affinity.Mask = KAFFINITY{1} << processor.number;
    if (!SetThreadGroupAffinity(GetCurrentThread(), &affinity, nullptr)) return;

    PROCESSOR_NUMBER current{};
    GetCurrentProcessorNumberEx(&current);
    if (current.Group != processor.group || current.Number != processor.number) return;

    processor.sampled = true;
    const auto last_leaf = cpuid(0)[0];
    if (last_leaf >= 1) {
        const auto r = cpuid(1);
        processor.features[vmx] = intel && bit(r[2], 5);
        processor.features[hypervisor] = bit(r[2], 31);
        processor.features[apic] = bit(r[3], 9);
        processor.features[x2apic] = bit(r[2], 21);
        processor.features[tsc] = bit(r[3], 4);
        processor.features[deadline] = bit(r[2], 24);
    }
    if (intel && last_leaf >= 6) processor.features[arat] = bit(cpuid(6)[0], 2);
    if (intel && last_leaf >= 7) processor.features[hybrid] = bit(cpuid(7)[3], 15);
    if (intel && last_leaf >= 0x1a) {
        const auto type = cpuid(0x1a)[0] >> 24;
        if (type == 0x40) processor.type = CoreType::performance;
        if (type == 0x20) processor.type = CoreType::efficient;
    }
    if (cpuid(0x80000000U)[0] >= 0x80000007U) {
        processor.features[invariant_tsc] = bit(cpuid(0x80000007U)[3], 8);
    }
    for (unsigned int leaf : {0x1fU, 0x0bU}) {
        if (last_leaf < leaf) continue;
        const auto r = cpuid(leaf);
        if ((r[1] & 0xffffU) != 0 && (r[2] & 0xff00U) != 0) {
            processor.apic_id = r[3];
            break;
        }
    }
}

CoreType core_type(const Core& core) {
    const auto type = core.processors.front().type;
    for (const auto& processor : core.processors) {
        if (processor.type != type) return CoreType::unknown;
    }
    return type;
}

void show_topology(const Topology& topology) {
    std::cout << "  Windows-visible topology: " << topology.packages << " package(s), "
              << topology.groups << " processor group(s), " << topology.cores.size()
              << " physical core(s), " << topology.active_logicals << " logical processor(s)\n";
    std::array<unsigned int, 3> cores{};
    std::array<unsigned int, 3> threads{};
    constexpr std::array types{"P-core", "E-core", "unknown"};
    for (std::size_t index = 0; index < topology.cores.size(); ++index) {
        const auto& core = topology.cores[index];
        const auto type = static_cast<std::size_t>(core_type(core));
        ++cores[type];
        threads[type] += static_cast<unsigned int>(core.processors.size());
        std::cout << "    Core " << index << " [" << types[type] << ", Windows efficiency class "
                  << static_cast<int>(core.efficiency_class) << "]:";
        for (const auto& processor : core.processors) {
            std::cout << " G" << processor.group << ':' << static_cast<int>(processor.number);
            if (processor.apic_id) {
                std::cout << " (CPUID APIC 0x" << std::hex << *processor.apic_id << std::dec << ')';
            } else {
                std::cout << (processor.sampled ? " (APIC ID unknown)" : " (CPUID unavailable)");
            }
        }
        std::cout << '\n';
    }
    std::cout << "  Intel CPUID core classification (physical/logical, unknown = unclassified): ";
    for (std::size_t i = 0; i < types.size(); ++i) {
        if (i != 0) std::cout << ", ";
        std::cout << types[i] << ' ' << cores[i] << '/' << threads[i];
    }
    std::cout << '\n';
}

void show_features(const std::optional<Topology>& topology, const Processor& current) {
    std::cout << "\nCPUID capabilities visible to this Windows session\n";
    for (std::size_t i = 0; i < feature_count; ++i) {
        std::cout << "  " << feature_names[i] << ": ";
        if (!topology) {
            std::cout << flag_text(current.features[i]) << " (single processor sample)\n";
            continue;
        }
        unsigned int yes = 0;
        unsigned int no = 0;
        for (const auto& core : topology->cores) {
            for (const auto& processor : core.processors) {
                const auto value = processor.features[i];
                if (!value) continue;
                if (*value) ++yes;
                else ++no;
            }
        }
        const auto unknown = topology->active_logicals - yes - no;
        if (unknown == 0 && no == 0) std::cout << "yes";
        else if (unknown == 0 && yes == 0) std::cout << "no";
        else if (yes == 0 && no == 0) std::cout << "unknown";
        else std::cout << yes << " yes, " << no << " no, " << unknown << " unknown";
        std::cout << '\n';
    }
    if (current.features[hypervisor] == true) {
        const auto r = cpuid(0x40000000U);
        const std::array signature{r[1], r[2], r[3]};
        const std::string vendor(reinterpret_cast<const char*>(signature.data()), 12);
        const bool valid = r[0] >= 0x40000000U && r[0] <= 0x4fffffffU &&
            std::all_of(vendor.begin(), vendor.end(), [](char c) { return c >= 32 && c <= 126; });
        std::cout << "  Hypervisor CPUID signature: " << (valid ? vendor : "unknown") << '\n';
    }
}

void show_cpu() {
    USHORT process_machine = 0;
    USHORT native_machine = 0;
    const char* architecture = "unknown";
    if (IsWow64Process2(GetCurrentProcess(), &process_machine, &native_machine)) {
        if (native_machine == IMAGE_FILE_MACHINE_AMD64) architecture = "x86-64";
        if (native_machine == IMAGE_FILE_MACHINE_ARM64) architecture = "ARM64 (CPUID view is emulated)";
        if (native_machine == IMAGE_FILE_MACHINE_I386) architecture = "x86";
    }
    const auto r = cpuid(0);
    const auto vendor = cpu_vendor(r);
    const bool intel = vendor == "GenuineIntel";
    const auto brand = cpu_brand(cpuid(0x80000000U)[0]);
    std::cout << "OpenRT64 Windows hardware capability report\n\nCPU\n"
              << "  Native architecture: " << architecture
              << "\n  CPUID vendor: " << vendor << "\n  CPU model: " << brand << '\n';
    if (r[0] >= 1) {
        const auto signature = cpuid(1)[0];
        const auto base_family = (signature >> 8) & 0xfU;
        const auto family = base_family + (base_family == 0xfU ? (signature >> 20) & 0xffU : 0);
        auto model = (signature >> 4) & 0xfU;
        if (base_family == 6 || base_family == 0xfU) model |= ((signature >> 16) & 0xfU) << 4;
        std::cout << "  CPUID family/model/stepping: " << family << "/0x"
                  << std::hex << model << std::dec << '/' << (signature & 0xfU) << '\n';
    }

    auto topology = read_topology();
    PROCESSOR_NUMBER location{};
    GetCurrentProcessorNumberEx(&location);
    Processor current{};
    current.group = location.Group;
    current.number = location.Number;
    // Use a temporary thread so sampling never overrides the calling thread's group affinity.
    try {
        std::thread worker([&] {
            sample_processor(current, intel);
            if (!topology) return;
            for (auto& core : topology->cores) {
                for (auto& processor : core.processors) sample_processor(processor, intel);
            }
        });
        worker.join();
    } catch (const std::system_error&) {
        // The topology is useful even if the process could not start the sampling thread.
    }
    if (topology) show_topology(*topology);
    else std::cout << "  Physical/logical topology and P/E allocation: unknown\n";
    show_features(topology, current);

    std::cout << "\nVirtualization and interrupt access\n"
              << "  Firmware virtualization enabled (Windows indication): "
              << (IsProcessorFeaturePresent(PF_VIRT_FIRMWARE_ENABLED) ? "yes" : "unknown (Windows did not assert it)")
              << "\n  SLAT (Windows indication): "
              << (IsProcessorFeaturePresent(PF_SECOND_LEVEL_ADDRESS_TRANSLATION) ? "yes" : "unknown (Windows did not assert it)")
              << "\n  Effective VMX permission, EPT and APIC virtualization controls: unknown (privileged MSRs)"
              << "\n  Active local APIC mode and interrupt routing: unknown (privileged state)\n";
    if (current.features[hypervisor] == true) {
        std::cout << "  The active hypervisor can mask CPUID and Windows virtualization indicators.\n";
    }

    std::cout << "\nTimers\n";
    LARGE_INTEGER qpc{};
    if (QueryPerformanceFrequency(&qpc) && qpc.QuadPart > 0) {
        std::cout << "  Windows QPC frequency: " << qpc.QuadPart << " Hz\n";
    } else {
        std::cout << "  Windows QPC frequency: unknown\n";
    }
    if (intel && r[0] >= 0x15) {
        const auto clock = cpuid(0x15);
        if (clock[0] != 0 && clock[1] != 0) {
            std::cout << "  CPUID TSC/crystal ratio: " << clock[1] << '/' << clock[0] << '\n';
            if (clock[2] != 0) {
                const auto hz = static_cast<std::uint64_t>(clock[2]) * clock[1] / clock[0];
                std::cout << "  CPUID-derived TSC frequency: " << hz << " Hz\n";
            } else {
                std::cout << "  CPUID-derived TSC frequency: unknown (crystal rate not exposed)\n";
            }
        } else {
            std::cout << "  CPUID-derived TSC frequency: unknown (ratio not exposed)\n";
        }
    } else {
        std::cout << "  CPUID-derived TSC frequency: unknown (Intel leaf 0x15 unavailable)\n";
    }
    std::cout << "  QPC clock source, TSC skew and timer delivery latency: unknown\n";
}

std::uint64_t little_endian(const Bytes& bytes, std::size_t offset, std::size_t length) {
    std::uint64_t value = 0;
    for (std::size_t i = 0; i < length; ++i) {
        value |= static_cast<std::uint64_t>(bytes[offset + i]) << (8 * i);
    }
    return value;
}

constexpr DWORD acpi_provider = 0x41435049; // Win32 provider value 'ACPI'.

Bytes read_acpi(const char (&signature)[5], std::size_t minimum_size) {
    DWORD id = 0;
    std::memcpy(&id, signature, sizeof(id)); // ACPI table ID uses little-endian bytes.
    const UINT length = GetSystemFirmwareTable(acpi_provider, id, nullptr, 0);
    if (length < minimum_size || length > 16 * 1024 * 1024) return {};
    Bytes bytes(length);
    if (GetSystemFirmwareTable(acpi_provider, id, bytes.data(), length) != length ||
        std::memcmp(bytes.data(), signature, sizeof(id)) != 0 ||
        little_endian(bytes, 4, 4) != length ||
        (std::accumulate(bytes.begin(), bytes.end(), 0U) & 0xffU) != 0) return {};
    return bytes;
}

struct DmarInventory {
    unsigned int remapping_units = 0;
    unsigned int reserved_memory_regions = 0;
};

std::optional<DmarInventory> dmar_inventory(const Bytes& bytes) {
    if (bytes.size() < 48) return {};
    DmarInventory inventory;
    for (std::size_t offset = 48; offset < bytes.size();) {
        if (bytes.size() - offset < 4) return {};
        const auto type = little_endian(bytes, offset, 2);
        const auto length = little_endian(bytes, offset + 2, 2);
        if (length < 4 || length > bytes.size() - offset) return {};
        if (type == 0) {
            if (length < 16) return {};
            ++inventory.remapping_units;
        }
        if (type == 1) {
            if (length < 24) return {};
            ++inventory.reserved_memory_regions;
        }
        offset += static_cast<std::size_t>(length);
    }
    return inventory;
}

void show_firmware() {
    FIRMWARE_TYPE type{};
    const char* boot = "unknown";
    if (GetFirmwareType(&type)) {
        if (type == FirmwareTypeUefi) boot = "UEFI";
        if (type == FirmwareTypeBios) boot = "legacy BIOS";
    }
    std::cout << "\nFirmware and ACPI\n  Windows boot firmware: " << boot << '\n';
    constexpr const char* unavailable = "unknown (table unavailable or invalid)";
    std::cout << "  APIC topology (MADT): " << (read_acpi("APIC", 44).empty() ? unavailable : "advertised")
              << "\n  HPET: " << (read_acpi("HPET", 56).empty() ? unavailable : "advertised by ACPI") << '\n';
    const auto fadt = read_acpi("FACP", 116);
    constexpr auto pm_timer_legacy_offset = 76;
    constexpr auto pm_timer_length_offset = 91;
    constexpr auto pm_timer_extended_offset = 208;
    constexpr auto gas_address_offset = 4;
    const bool pm_timer = !fadt.empty() && fadt[pm_timer_length_offset] == 4 &&
        (little_endian(fadt, pm_timer_legacy_offset, 4) != 0 ||
         (fadt.size() >= pm_timer_extended_offset + 12 &&
          little_endian(fadt, pm_timer_extended_offset + gas_address_offset, 8) != 0));
    std::cout << "  ACPI PM timer: " << (pm_timer ? "advertised by FADT" :
        fadt.empty() ? unavailable : "not advertised by FADT") << '\n';

    const auto dmar = read_acpi("DMAR", 48);
    const auto inventory = dmar_inventory(dmar);
    if (inventory) {
        std::cout << "  Intel VT-d DMAR: advertised (" << inventory->remapping_units << " remapping unit(s), "
                  << inventory->reserved_memory_regions << " reserved-memory region(s))"
                  << "\n  DMA address width (DMAR): " << static_cast<int>(dmar[36]) + 1 << " bits"
                  << "\n  Interrupt remapping support flag (DMAR): " << flag_text(bit(dmar[37], 0)) << '\n';
    } else {
        std::cout << "  Intel VT-d DMAR and interrupt remapping support flag: " << unavailable << '\n';
    }
    std::cout << "  AMD IOMMU IVRS: " << (read_acpi("IVRS", 48).empty() ? unavailable : "advertised")
              << "\n  Active IOMMU mappings, remapping state and NIC isolation: unknown\n";
}

std::vector<wchar_t> pnp_property(HDEVINFO list, SP_DEVINFO_DATA& node, DWORD property, DWORD expected_type) {
    DWORD bytes = 0;
    if (SetupDiGetDeviceRegistryPropertyW(list, &node, property, nullptr, nullptr, 0, &bytes) ||
        GetLastError() != ERROR_INSUFFICIENT_BUFFER || bytes == 0) return {};
    std::vector<wchar_t> value((bytes + sizeof(wchar_t) - 1) / sizeof(wchar_t) + 2);
    DWORD type = 0;
    if (!SetupDiGetDeviceRegistryPropertyW(list, &node, property, &type,
            reinterpret_cast<PBYTE>(value.data()), bytes, nullptr) || type != expected_type) return {};
    return value;
}

bool ethernet_pci_class(const std::vector<wchar_t>& ids) {
    if (ids.empty()) return false;
    constexpr std::wstring_view prefix = L"PCI\\CC_0200";
    for (const wchar_t* id = ids.data(); *id != L'\0'; id += std::wcslen(id) + 1) {
        const std::wstring_view value(id);
        if (value.substr(0, prefix.size()) != prefix) continue;
        const auto suffix = value.substr(prefix.size());
        // PCI compatible IDs may add a two-digit programming interface and a device-type suffix.
        if (suffix.empty() || suffix.front() == L'&' ||
            suffix.size() == 2 || (suffix.size() > 2 && suffix[2] == L'&')) return true;
    }
    return false;
}

std::wstring pnp_string(HDEVINFO list, SP_DEVINFO_DATA& node, DWORD property, DWORD type = REG_SZ) {
    const auto value = pnp_property(list, node, property, type);
    return value.empty() ? L"" : std::wstring(value.data());
}

std::string to_utf8(const std::wstring& value) {
    if (value.empty()) return "unknown";
    const int length = WideCharToMultiByte(CP_UTF8, WC_ERR_INVALID_CHARS, value.data(),
        static_cast<int>(value.size()), nullptr, 0, nullptr, nullptr);
    if (length <= 0) return "unknown";
    std::string utf8(static_cast<std::size_t>(length), '\0');
    if (!WideCharToMultiByte(CP_UTF8, WC_ERR_INVALID_CHARS, value.data(),
            static_cast<int>(value.size()), utf8.data(), length, nullptr, nullptr)) return "unknown";
    return utf8;
}

void show_pci_ethernet() {
    std::cout << "\nPresent PCI Ethernet controllers (SetupAPI class 0200)\n";
    const auto list = SetupDiGetClassDevsW(nullptr, L"PCI", nullptr, DIGCF_PRESENT | DIGCF_ALLCLASSES);
    if (list == INVALID_HANDLE_VALUE) {
        std::cout << "  unknown (SetupAPI could not enumerate PCI devices)\n";
        return;
    }
    unsigned int count = 0;
    unsigned int unreadable = 0;
    DWORD enumeration_error = ERROR_SUCCESS;
    for (DWORD index = 0;; ++index) {
        SP_DEVINFO_DATA node{};
        node.cbSize = sizeof(node);
        if (!SetupDiEnumDeviceInfo(list, index, &node)) {
            enumeration_error = GetLastError();
            break;
        }
        auto ids = pnp_property(list, node, SPDRP_COMPATIBLEIDS, REG_MULTI_SZ);
        if (ids.empty()) ++unreadable;
        if (!ethernet_pci_class(ids)) continue;
        ++count;
        auto name = pnp_string(list, node, SPDRP_FRIENDLYNAME);
        if (name.empty()) name = pnp_string(list, node, SPDRP_DEVICEDESC);
        std::cout << "  " << to_utf8(name) << " ["
                  << to_utf8(pnp_string(list, node, SPDRP_HARDWAREID, REG_MULTI_SZ)) << "]\n";
    }
    SetupDiDestroyDeviceInfoList(list);
    if (enumeration_error != ERROR_NO_MORE_ITEMS || unreadable != 0) {
        std::cout << "  Additional PCI Ethernet controllers: unknown (PCI enumeration or class IDs incomplete)\n";
    } else if (count == 0) {
        std::cout << "  None reported by SetupAPI.\n";
    }
}

} // namespace

int main() {
    show_cpu();
    show_firmware();
    show_pci_ethernet();
    return 0;
}
