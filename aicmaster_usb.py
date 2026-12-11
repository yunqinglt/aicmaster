"""USB transport for the AIC Master BootROM workflow."""

import hashlib
import struct

VID, PID = 0x33C3, 0x6677
HEADER = struct.Struct("<4sBBBBII")
CBW = struct.Struct("<4sIIBBB16s")
CSW = struct.Struct("<4sI4sB")
CHUNK = 512
MEMORY_CHUNK = 4096
MAX_RESPONSE = 65536
COMMANDS = {0x00: "GET_HWINFO", 0x02: "WRITE", 0x03: "READ", 0x04: "EXEC"}


class ProtocolError(RuntimeError):
    pass


class HandoffUnconfirmed(ProtocolError):
    """EXEC may have reached the target, but its completion is unconfirmed."""

    def __init__(self, message, *, payload_accepted=False):
        super().__init__(message)
        self.payload_accepted = payload_accepted


class TransferError(ProtocolError):
    def __init__(self, phase, cause):
        super().__init__(f"{phase}: {cause}")
        self.phase = phase
        self.errno = getattr(cause, "errno", None)
        self.backend_error_code = getattr(cause, "backend_error_code", None)


def header_bytes(magic, command, length=0, status=0):
    if not 0 <= length <= 0xFFFFFFFF:
        raise ProtocolError("command length is outside uint32")
    checksum = (int.from_bytes(magic, "little") + 0x101 + (command << 16)
                + (status << 24) + length) & 0xFFFFFFFF
    return HEADER.pack(magic, 1, 1, command, status, length, checksum)


def parse_response(data, command):
    if len(data) != HEADER.size:
        raise ProtocolError(f"UPGR header: expected 16 bytes, got {len(data)}")
    magic, protocol, version, reply, status, length, checksum = HEADER.unpack(data)
    if magic != b"UPGR" or protocol != 1 or version != 1 or reply != command:
        raise ProtocolError(f"unexpected UPGR header for command 0x{command:02x}: {data.hex()}")
    if data != header_bytes(magic, command, length, status):
        raise ProtocolError(f"UPGR checksum mismatch: {data.hex()}")
    if status:
        raise ProtocolError(f"{COMMANDS.get(command, hex(command))}: device status {status}")
    if length > MAX_RESPONSE:
        raise ProtocolError(f"device response exceeds {MAX_RESPONSE} bytes: {length}")
    return length


def get_backend():
    try:
        import usb.backend.libusb1
    except ImportError as exc:
        raise ProtocolError("install dependencies: python -m pip install -r requirements.txt") from exc
    try:
        import libusb_package
        backend = libusb_package.get_libusb1_backend()
    except ImportError:
        backend = usb.backend.libusb1.get_backend()
    if backend is None:
        raise ProtocolError("libusb-1.0 backend unavailable; install libusb-package for this Python architecture")
    return backend


def identity(dev):
    ports = tuple(dev.port_numbers or ())
    return {"bus": dev.bus, "address": dev.address, "ports": list(ports),
            "port_path": f"{dev.bus}:" + ".".join(map(str, ports)),
            "vid": f"{dev.idVendor:04x}", "pid": f"{dev.idProduct:04x}"}


def find_devices(backend):
    import usb.core
    return list(usb.core.find(find_all=True, idVendor=VID, idProduct=PID, backend=backend))


def select_device(backend, port_path=None):
    devices = find_devices(backend)
    if port_path is not None:
        devices = [d for d in devices if identity(d)["port_path"] == port_path]
    if not devices:
        raise ProtocolError(f"no {VID:04x}:{PID:04x} USB device" + (f" at {port_path}" if port_path else ""))
    if len(devices) != 1:
        raise ProtocolError("multiple matching devices; select --port BUS:PORT[.PORT]")
    return devices[0]


class UsbTransport:
    def __init__(self, dev, timeout=3000, journal=None, interface=None):
        import usb.util
        self.dev, self.timeout = dev, timeout
        self.journal = journal or (lambda *args, **kwargs: None)
        self.tag = 0
        self.claimed = False
        self.interface = None
        # Keep the active configuration. SET_CONFIGURATION can reset endpoints.
        cfg = dev.get_active_configuration()
        candidates = []
        for intf in cfg:
            if intf.bAlternateSetting != 0 or intf.bInterfaceClass != 0xFF:
                continue
            if interface is not None and intf.bInterfaceNumber != interface:
                continue
            ins, outs = [], []
            for ep in intf:
                if usb.util.endpoint_type(ep.bmAttributes) != usb.util.ENDPOINT_TYPE_BULK:
                    continue
                (ins if usb.util.endpoint_direction(ep.bEndpointAddress) == usb.util.ENDPOINT_IN else outs).append(ep)
            if len(ins) == len(outs) == 1:
                candidates.append((intf.bInterfaceNumber, ins[0], outs[0]))
        if len(candidates) != 1:
            raise ProtocolError(f"expected one vendor bulk interface, found {len(candidates)}")
        self.interface, ep_in, ep_out = candidates[0]
        self.ep_in, self.ep_out = ep_in.bEndpointAddress, ep_out.bEndpointAddress
        usb.util.claim_interface(dev, self.interface)
        self.claimed = True
        self.journal("usb_open", **identity(dev), interface=self.interface,
                     endpoint_in=self.ep_in, endpoint_out=self.ep_out)

    def _write(self, data, phase):
        try:
            actual = self.dev.write(self.ep_out, data, timeout=self.timeout)
        except Exception as exc:
            self.journal("usb_error", phase=phase, error=str(exc), errno=getattr(exc, "errno", None))
            raise TransferError(phase, exc) from exc
        self.journal("usb_write", phase=phase, length=len(data), actual=actual,
                     hex=data[:64].hex(), sha256=hashlib.sha256(data).hexdigest())
        if actual != len(data):
            raise ProtocolError(f"{phase}: short USB write {actual}/{len(data)}")

    def _read(self, length, phase):
        try:
            data = bytes(self.dev.read(self.ep_in, length, timeout=self.timeout))
        except Exception as exc:
            self.journal("usb_error", phase=phase, error=str(exc), errno=getattr(exc, "errno", None))
            raise TransferError(phase, exc) from exc
        self.journal("usb_read", phase=phase, length=length, actual=len(data),
                     hex=data[:64].hex(), sha256=hashlib.sha256(data).hexdigest())
        if len(data) != length:
            if len(data) == CSW.size and data[:4] == b"USBS":
                _, tag, residue, status = CSW.unpack(data)
                raise ProtocolError(f"{phase}: device returned CSW before data "
                                    f"(tag={tag}, status={status}, residue={residue.hex()})")
            raise ProtocolError(f"{phase}: short USB read {len(data)}/{length}")
        return data

    def _cbw(self, length, incoming):
        if not 0 < length <= MAX_RESPONSE:
            raise ProtocolError(f"invalid transport packet size {length}")
        self.tag = (self.tag + 1) & 0xFFFFFFFF or 1
        cdb = bytes([2 if incoming else 1]) + bytes(15)
        self._write(CBW.pack(b"USBC", self.tag, length, 0x80 if incoming else 0,
                             0, 1, cdb), "CBW")

    def _csw(self):
        data = self._read(CSW.size, "CSW")
        magic, tag, residue, status = CSW.unpack(data)
        # SDK writes residue as big endian despite its declaration. Zero is
        # unambiguous on both implementations; nonzero is always an error here.
        if magic != b"USBS" or tag != self.tag or residue != bytes(4) or status != 0:
            raise ProtocolError(f"invalid CSW for tag {self.tag}: {data.hex()}")

    def write_packet(self, data):
        self._cbw(len(data), False)
        self._write(data, "OUT data")
        self._csw()

    def read_packet(self, length):
        self._cbw(length, True)
        data = self._read(length, "IN data")
        self._csw()
        return data

    def close(self):
        import usb.util
        try:
            if self.claimed:
                usb.util.release_interface(self.dev, self.interface)
        except Exception as exc:
            self.journal("usb_release_error", error=str(exc))
        finally:
            try:
                usb.util.dispose_resources(self.dev)
            except Exception as exc:
                self.journal("usb_dispose_error", error=str(exc))
            self.claimed = False


class UpgradeClient:
    def __init__(self, transport, journal=None):
        self.transport = transport
        self.journal = journal or (lambda *args, **kwargs: None)

    def begin(self, command, length=0):
        self.journal("command", command=command, name=COMMANDS.get(command), length=length)
        self.transport.write_packet(header_bytes(b"UPGC", command, length))

    def finish(self, command, *, expected_echo=None):
        response = self.transport.read_packet(16)
        if expected_echo is not None and response == expected_echo:
            return b""
        length = parse_response(response, command)
        return b"".join(self.transport.read_packet(min(CHUNK, length - offset))
                        for offset in range(0, length, CHUNK))

    def command(self, command, payload=b""):
        self.begin(command, len(payload))
        if payload:
            self.transport.write_packet(payload)
        return self.finish(command)

    def hwinfo(self):
        data = self.command(0x00)
        return data, decode_hwinfo(data)

    def read_memory(self, address, size):
        check_u32_range(address, size)
        result = bytearray()
        while len(result) < size:
            amount = min(MEMORY_CHUNK, size - len(result))
            part = self.command(0x03, struct.pack("<II", address + len(result), amount))
            if len(part) != amount:
                raise ProtocolError(f"READ returned {len(part)} bytes, expected {amount}")
            result.extend(part)
        return bytes(result)

    def write_memory(self, address, data):
        check_sram_range(address, len(data))
        self.begin(0x02, 8 + len(data))
        self.transport.write_packet(struct.pack("<II", address, len(data)))
        for offset in range(0, len(data), CHUNK):
            self.transport.write_packet(data[offset:offset + CHUNK])
        if self.finish(0x02):
            raise ProtocolError("WRITE unexpectedly returned data")

    def execute(self, address, *, d211_rom_echo=False):
        # In this ROM, EXEC calls the entry inside the OUT-data handler. A
        # non-returning program may disconnect before CSW/UPGR are available.
        self.begin(0x04, 4)
        entry = struct.pack("<I", address)
        try:
            self.transport.write_packet(entry)
        except TransferError as exc:
            if exc.phase not in ("OUT data", "CSW"):
                raise
            raise HandoffUnconfirmed(str(exc)) from exc
        try:
            if d211_rom_echo:
                # This ROM can return the EXEC request with its first word
                # replaced by the entry. The caller must verify completion.
                echo = entry + header_bytes(b"UPGC", 0x04, 4)[4:]
                return self.finish(0x04, expected_echo=echo)
            return self.finish(0x04)
        except TransferError as exc:
            raise HandoffUnconfirmed(str(exc), payload_accepted=True) from exc


def check_u32_range(address, size):
    if size <= 0 or address < 0 or address + size > 0x100000000:
        raise ProtocolError("invalid 32-bit memory range")


def check_sram_range(address, size):
    check_u32_range(address, size)
    if address < 0x103000 or address + size > 0x118000:
        raise ProtocolError("RAM bootstrap must fit in D21x SRAM [0x103000, 0x118000)")


def decode_hwinfo(data):
    if len(data) != 108 or data[:6] != b"HWINFO":
        raise ProtocolError(f"invalid HWINFO: length={len(data)}, magic={data[:8]!r}")
    stage = data[40]
    result = {"boot_stage": stage, "stage_name": {0: "BROM", 1: "U-Boot", 2: "Vendor SRAM agent"}.get(stage, "unknown"),
              "raw_hex": data.hex()}
    if stage in (0, 2):
        result.update(build_date="".join(chr(b) for b in data[8:40].split(b"\0", 1)[0] if 32 <= b < 127),
                      security_flags=data[41], primary_boot_device=data[42],
                      secondary_boot_device=data[43], chip_uid=data[44:60].hex(),
                      chip_id=data[60:68].hex())
    elif stage == 1:
        result.update(init_mode_bits=data[38], current_mode=data[39])
    return result
