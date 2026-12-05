"""One synthetic EtherCAT slave with fixed SII and process data."""
# SPDX-License-Identifier: MIT

from dataclasses import dataclass
import struct


APRD, APWR, FPRD, FPWR, BRD, BWR = 1, 2, 4, 5, 7, 8
LRW = 12
TYPE, PORTDES, ESCSUP, STADR, ALIAS = 0x0000, 0x0007, 0x0008, 0x0010, 0x0012
DLCTL, DLALIAS, DLSTAT = 0x0100, 0x0103, 0x0110
ALCTL, ALSTAT, PDICTL = 0x0120, 0x0130, 0x0140
EEPCFG, EEPCTL, EEPDAT = 0x0500, 0x0502, 0x0508
FMMU0, SM0 = 0x0600, 0x0800
INIT, PRE_OP, SAFE_OP, OP, ACK = 1, 2, 4, 8, 0x10
AL_ERROR = 0x10
AL_SM_WATCHDOG = 0x001B
SAFE_OUTPUT = 0
WATCHDOG_MISSED_OUTPUTS = 2
STATION = 0x1001
EEPROM_IDENTITY = {0x08: 0x00005264, 0x0A: 0x00000064, 0x0C: 0x00010002, 0x0E: 0x12345678}
OUTPUT_RAM, INPUT_RAM = 0x1000, 0x1100
PDO_CHANNEL = struct.Struct("<BQQ")
PDO_CHANNEL_BYTES = PDO_CHANNEL.size
PDO_BYTES = 2 * PDO_CHANNEL_BYTES
OUTPUT_SM = struct.pack("<HHBBBB", OUTPUT_RAM, PDO_CHANNEL_BYTES, 0x64, 0, 1, 0)
INPUT_SM = struct.pack("<HHBBBB", INPUT_RAM, PDO_CHANNEL_BYTES, 0x20, 0, 1, 0)


def sii_category(kind, data):
    return struct.pack("<HH", kind, len(data) // 2) + data


def sii_pdo(index, sync_manager, entry):
    header = struct.pack("<HBBBBH", index, 3, sync_manager, 0, 0, 0)
    value = struct.pack("<HBBBBH", entry, 1, 0, 0x05, 8, 0)  # UNSIGNED8
    session = struct.pack("<HBBBBH", entry, 2, 0, 0x1B, 64, 0)  # UNSIGNED64
    sequence = struct.pack("<HBBBBH", entry, 3, 0, 0x1B, 64, 0)
    return header + value + session + sequence


# SII words 0x40 onward. The SM records also supply the physical addresses.
SII_START = 0x40
SII_CATEGORIES = (sii_category(41, OUTPUT_SM + INPUT_SM) +
                  sii_category(50, sii_pdo(0x1A00, 1, 0x6000)) +
                  sii_category(51, sii_pdo(0x1600, 0, 0x7000)) +
                  b"\xff" * 4)


def fmmu(logical, physical, access):
    return struct.pack("<IHBBHBBBBH", logical, PDO_CHANNEL_BYTES, 0, 7, physical, 0, access, 1, 0, 0)


PDO_REGISTERS = {
    SM0: OUTPUT_SM,
    SM0 + 8: INPUT_SM,
    FMMU0: fmmu(0, OUTPUT_RAM, 2),
    FMMU0 + 16: fmmu(PDO_CHANNEL_BYTES, INPUT_RAM, 1),
}

BROADCAST_WRITES = {
    0x0101: b"\0",          # DL port loop control
    DLALIAS: b"\0",
    0x0200: b"\x04\0",      # IRQ mask
    0x0300: bytes(8),       # RX error counters
    0x0600: bytes(48),      # FMMUs
    0x0800: bytes(32),      # SyncManagers
    0x0981: b"\0",          # DC activation
    0x0910: bytes(4),       # DC system time
    0x0930: b"\0\x10",      # DC speed counter
    0x0934: b"\0\x0c",      # DC time filter
}


@dataclass(frozen=True)
class Datagram:
    frame: bytes
    command: int
    index: int
    position: int
    register: int
    data: bytes

    @classmethod
    def parse(cls, frame):
        header, command, index, position, register, length, irq = struct.unpack_from("<HBBHHHH", frame, 14)
        end = 26 + length
        # The fixture handles one datagram per frame.
        if (frame[:6] != b"\xff" * 6 or frame[12:14] != b"\x88\xa4" or
                length > 0x7ff or header != 0x1000 + 12 + length or irq != 0 or
                len(frame) != max(60, end + 2) or any(frame[end:])):
            raise RuntimeError(f"Invalid single-datagram EtherCAT request {frame.hex()}.")
        return cls(frame, command, index, position, register, frame[26:end])

    def reply(self, data, wkc=1):
        position = self.position
        if self.command in (APRD, APWR, BRD, BWR):
            position = (position + 1) & 0xffff
        # The Zephyr e1000 driver receives the fixture reply at its unicast MAC.
        return (self.frame[6:12] + self.frame[6:18] + struct.pack("<H", position) +
                self.frame[20:26] + data + struct.pack("<H", wkc) + self.frame[28 + len(data):])


class SyntheticSlave:
    def __init__(self):
        self.state = INIT
        self.al_status_code = 0
        self.station = 0
        self.eeprom_pdi = False
        self.eeprom_address = None
        self.eeprom_busy = False
        self.identity_reads = set()
        self.init_observed = False
        self.preop_observed = False
        self.safe_op_observed = False
        self.op_observed = False
        self.pdo_registers = set()
        self.primed = False
        self.output = SAFE_OUTPUT
        self.missed_outputs = 0
        self.pdo_session = None
        self.pdo_sequence = 0
        self.pdo_input = None
        self.safe_pdo_input = None

    def enter_safe_op(self, status_code=0):
        self.state = SAFE_OP
        self.al_status_code = status_code
        self.safe_op_observed = False
        self.op_observed = False
        self.primed = False
        self.output = SAFE_OUTPUT

    def miss_output(self):
        # Advance the synthetic watchdog once per blocked output PDO opportunity.
        if self.state == OP:
            self.missed_outputs += 1
            if self.missed_outputs == WATCHDOG_MISSED_OUTPUTS:
                self.enter_safe_op(AL_SM_WATCHDOG)

    def exchange(self, request):
        cmd, pos, reg, data = request.command, request.position, request.register, request.data
        if cmd in (BRD, BWR, APRD, APWR):
            addressed = pos == 0
        else:
            addressed = self.station != 0 and pos == self.station
        if addressed:
            if cmd in (BRD, APRD, FPRD) and not any(data):
                result = self.read(cmd, reg, len(data))
                if result is not None:
                    return request.reply(result)
            if cmd in (BWR, APWR, FPWR) and self.write(cmd, reg, data):
                return request.reply(data)
        raise RuntimeError(f"Unexpected slave datagram cmd={cmd} position=0x{pos:04x} "
                           f"register=0x{reg:04x} data={data.hex()}.")

    def process_data(self, request):
        ready = ((self.state == SAFE_OP and self.safe_op_observed) or
                 (self.state == OP and self.op_observed)) and not self.al_status_code
        if ((request.command, request.position, request.register, len(request.data)) != (LRW, 0, 0, PDO_BYTES) or
                not ready):
            raise RuntimeError(f"Unexpected PDO datagram in state {self.state}: {request.frame.hex()}.")
        output, session, sequence = PDO_CHANNEL.unpack_from(request.data)
        if self.pdo_session is None and session != 0:
            self.pdo_session = session
        if session != self.pdo_session:
            raise RuntimeError("The PDO boot session changed or was missing.")
        if sequence <= self.pdo_sequence:
            raise RuntimeError(f"PDO sequence did not advance from {self.pdo_sequence} to {sequence}.")
        self.pdo_sequence = sequence
        if self.state == SAFE_OP:
            if output != SAFE_OUTPUT:
                raise RuntimeError("SAFE-OP must be primed with the safe output.")
            self.primed = True
        else:
            self.output = output
            self.missed_outputs = 0
        self.pdo_input = PDO_CHANNEL.pack(self.output ^ 0xa5, session, sequence)
        if self.output == SAFE_OUTPUT:
            self.safe_pdo_input = self.pdo_input
        return request.data[:PDO_CHANNEL_BYTES] + self.pdo_input

    def read(self, cmd, reg, length):
        if (cmd, reg, length) == (BRD, TYPE, 2):
            return b"\x11\x01"
        if (cmd, reg, length) == (APRD, PDICTL, 2):
            return b"\x05\0"
        if (cmd, reg, length) == (APRD, STADR, 2):
            return struct.pack("<H", self.station)
        if cmd != FPRD:
            return None
        if length == 2:
            if reg == EEPCTL:
                status = 0x8000 if self.eeprom_busy else 0
                self.eeprom_busy = False
                return struct.pack("<H", status)
            return {ALIAS: bytes(2), ESCSUP: bytes(2), DLSTAT: b"\0\x02", PORTDES: b"\x01\0"}.get(reg)
        if (reg == EEPDAT and length == 4 and self.eeprom_address is not None and
                not self.eeprom_pdi and not self.eeprom_busy):
            if self.eeprom_address in EEPROM_IDENTITY:
                self.identity_reads.add(self.eeprom_address)
                return struct.pack("<I", EEPROM_IDENTITY[self.eeprom_address])
            if self.eeprom_address == 0x18:
                return bytes(4)  # No mailbox.
            offset = (self.eeprom_address - SII_START) * 2
            if 0 <= offset < len(SII_CATEGORIES):
                return SII_CATEGORIES[offset:offset + 4].ljust(4, b"\xff")
        if reg == ALSTAT and length == 6:
            self.init_observed |= self.state == INIT
            self.preop_observed |= self.state == PRE_OP
            self.safe_op_observed |= self.state == SAFE_OP and self.al_status_code == 0
            self.op_observed |= self.state == OP
            status = self.state | (AL_ERROR if self.al_status_code else 0)
            return struct.pack("<HHH", status, 0, self.al_status_code)
        return None

    def write(self, cmd, reg, data):
        if cmd == BWR and BROADCAST_WRITES.get(reg) == data:
            return True
        if cmd == APWR and reg == STADR and data == struct.pack("<H", STATION):
            self.station = STATION
            return True
        if cmd == APWR and reg == DLCTL and data == b"\x01\0":
            return True
        if cmd in (BWR, FPWR) and reg == EEPCFG and data in (b"\0", b"\x01", b"\x02"):
            self.eeprom_pdi = data == b"\x01"
            return True
        if cmd == FPWR and reg == EEPCTL and len(data) == 6 and not self.eeprom_pdi:
            operation, address, high = struct.unpack("<HHH", data)
            if operation == 0x0100 and high == 0:
                self.eeprom_address = address
                self.eeprom_busy = True
                return True
        if cmd == BWR and reg == ALCTL and data == struct.pack("<H", ACK | INIT):
            self.state = INIT
            self.al_status_code = 0
            return True
        if cmd == FPWR and reg == ALCTL and data == struct.pack("<H", ACK | PRE_OP):
            if not (self.state == INIT and self.init_observed and
                    self.identity_reads == EEPROM_IDENTITY.keys() and self.eeprom_pdi):
                raise RuntimeError("PRE-OP was requested before INIT, EEPROM identity and PDI handoff.")
            self.state = PRE_OP
            return True
        if cmd == FPWR and self.state == PRE_OP and PDO_REGISTERS.get(reg) == data:
            self.pdo_registers.add(reg)
            return True
        if cmd == FPWR and reg == ALCTL and data == struct.pack("<H", SAFE_OP):
            configured = self.pdo_registers == PDO_REGISTERS.keys() and self.eeprom_pdi
            if not ((self.state == PRE_OP and configured) or
                    (self.state in (OP, SAFE_OP) and self.al_status_code == 0)):
                raise RuntimeError("Unexpected SAFE-OP request.")
            self.enter_safe_op()
            return True
        if cmd == FPWR and reg == ALCTL and data == struct.pack("<H", ACK | SAFE_OP):
            if self.state != SAFE_OP or self.al_status_code != AL_SM_WATCHDOG:
                raise RuntimeError("SAFE-OP acknowledgement requires a latched watchdog error.")
            self.enter_safe_op()
            return True
        if cmd == FPWR and reg == ALCTL and data == struct.pack("<H", OP):
            if self.state != SAFE_OP or self.al_status_code or not self.primed:
                raise RuntimeError("OP was requested before a safe output PDO.")
            self.state = OP
            self.missed_outputs = 0
            return True
        return False
