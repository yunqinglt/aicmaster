"""AIC Master command-line interface and shared flash operations."""
import argparse
from dataclasses import asdict, dataclass
import hashlib
import json
from pathlib import Path
import struct
import sys
import time
import zlib

from aicmaster_card import export_card
from aicmaster_image import ImageError, inspect_image, load_layout, nor_layout_from_env, parse_image
from aicmaster_backup import Cancelled, DeviceSession, ROM_BUILD
from aicmaster_usb import (HandoffUnconfirmed, ProtocolError, TransferError, UpgradeClient,
                           UsbTransport, find_devices, get_backend, identity)


@dataclass(frozen=True)
class Profile:
    soc: str
    rom: str
    controller: int
    interface: str
    entry: int
    mailbox: int
    jedec: str
    capacity: int
    erase: int
    service_sha256: str

    @property
    def service(self):
        return Path(__file__).resolve().parent / "agents" / f"aicmaster_{self.soc.lower()}_nor.bin"


PROFILES = (
    Profile("D125", ROM_BUILD, 0, "SPI0 / PB", 0x30043100, 0x30043D00, "c22017", 8 << 20, 4096,
            "d7fbbd55439bf0bab8e43428694f1bf985917f546e406efaa352b1f1526164ac"),
    Profile("D211", "2023-02-27 21:26:44", 1, "SPI1 / PD", 0x112000, 0x114000, "ef4019", 32 << 20, 65536,
            "a0f2ceb01437febe7ff151c0a379c0eb5ec21b368e665ec3dd50b63d3e3535b3"),
)
PROFILE_BY_ROM = {profile.rom: profile for profile in PROFILES}
MAILBOX = struct.Struct("<6Ii2I")
MAGIC, DONE, ARM = 0x4149434E, 0x454E4F44, 0x57524954
RESET_ARM = 0x52535421
WINDOW = 1024
PAGE = 256
PROBE, READ, PROGRAM, ERASE, RESET = range(1, 6)
RESET_USB_TIMEOUT_MS = 500
RESET_WATCH_SECONDS = 4


class NorSession(DeviceSession):
    def __init__(self, port=None, *, writable=False, notify=None, cancel=None):
        super().__init__(port, notify=notify, cancel=cancel)
        self.writable = writable
        self.profile = None

    def check_cancel(self):
        if self.cancel.is_set():
            raise Cancelled("操作已停止")

    def open(self):
        info = super().open()
        self.profile = PROFILE_BY_ROM.get(info.get("build_date")) if info["boot_stage"] == 0 else None
        return {**info, "soc": self.profile.soc if self.profile else None, "port": self.port}

    def require_profile(self):
        self.check_cancel()
        if not self.client:
            self.open()
        profile = self.profile
        if profile is None or self.info.get("security_flags") != 0:
            raise ProtocolError("需要受支持的 D125 / D211 BootROM，且设备处于普通升级模式")
        return profile

    def prepare(self):
        profile = self.require_profile()
        if profile.soc == "D125" and not self.writable:
            return {**super().prepare(), "soc": profile.soc}
        self.notify(f"正在加载 {profile.soc} NOR 服务")
        self.load_service()
        self.notify(f"正在识别 {profile.interface} NOR Flash")
        sfdp = self.request(PROBE, 0, 256)
        capacity_source = validate_sfdp(sfdp, profile)
        self.device = {"index": 0, "type": "spi-nor", "interface": profile.interface,
                       "jedec_id": profile.jedec, "size_bytes": profile.capacity,
                       "capacity_source": capacity_source, "sfdp_hex": sfdp.hex()}
        return {"port": self.port, "soc": profile.soc, "hwinfo": self.info,
                "devices": [self.device], "service_sha256": profile.service_sha256}

    def load_service(self):
        profile = self.profile
        code = profile.service.read_bytes()
        if hashlib.sha256(code).hexdigest() != profile.service_sha256:
            raise ProtocolError("SRAM 服务 SHA-256 不符")
        self.write_service_ram(profile.entry, code)
        self.notify("正在校验 SRAM 服务")
        if self.client.read_memory(profile.entry, len(code)) != code:
            raise ProtocolError("SRAM 服务回读不符")

    def write_service_ram(self, address, payload):
        profile = self.profile
        end = address + len(payload)
        if not payload or not (address == profile.entry and end <= profile.mailbox
                               or address == profile.mailbox and end <= profile.mailbox + 256 + WINDOW):
            raise ProtocolError("SRAM 服务数据越界")
        if profile.soc == "D125":
            super().write_ram(address, payload)
        else:
            self.client.write_memory(address, payload)

    def request(self, op, address, size, data=b"", poison=0xA5):
        self.check_cancel()
        profile = self.profile
        valid = {
            PROBE: address == 0 and size == 256 and not data,
            READ: size <= WINDOW and not data,
            PROGRAM: self.writable and size == len(data) and size <= WINDOW and (size | address) % PAGE == 0,
            ERASE: self.writable and size == profile.erase and address % profile.erase == 0 and not data,
        }
        if not 0 <= address < address + size <= profile.capacity or not valid.get(op):
            raise ProtocolError("NOR 操作、地址或长度无效")
        payload = data if op == PROGRAM else bytes([poison]) * size if op <= READ else b""
        self.write_request(op, address, size, payload, ARM if op >= PROGRAM else 0)
        try:
            reply_data = self.client.execute(profile.entry, d211_rom_echo=profile.soc == "D211")
        except HandoffUnconfirmed as exc:
            raise ProtocolError(f"{profile.soc} NOR 服务执行后未确认返回 BootROM。请重新进入 BOOT 再试。{exc}") from exc
        if reply_data:
            raise ProtocolError("SRAM 服务返回异常数据")
        reply = self.read_reply(op, address, size)
        if reply[6] or reply[7].to_bytes(4, "little")[:3].hex() != profile.jedec:
            raise ProtocolError(f"NOR 服务错误 {reply[6]}，JEDEC {reply[7].to_bytes(4, 'little')[:3].hex()}")
        return self.client.read_memory(profile.mailbox + 256, size) if op <= READ else b""

    def write_request(self, op, address, size, payload, arm):
        self.sequence = (self.sequence + 1) & 0xffffffff
        header = MAILBOX.pack(MAGIC, op, address, size, self.sequence, 0, 0, 0, arm)
        self.write_service_ram(self.profile.mailbox, header if op == RESET else header.ljust(256, b"\0") + payload)

    def read_reply(self, op, address, size):
        reply = MAILBOX.unpack(self.client.read_memory(self.profile.mailbox, MAILBOX.size))
        if reply[:6] != (MAGIC, op, address, size, self.sequence, self.sequence ^ DONE) or reply[8]:
            raise ProtocolError("SRAM 服务序列号或完成标志不符")
        return reply

    def reset(self, uid=None):
        profile = self.require_profile()
        target = self.info["chip_uid"]
        if uid is not None and target != uid.lower():
            raise ProtocolError("连接的设备与所选复位目标不一致")
        previous = identity(self.client.transport.dev)
        self.notify(f"正在加载 {profile.soc} 复位服务")
        self.load_service()
        self.check_cancel()
        self.write_request(RESET, 0, 0, b"", RESET_ARM)
        self.notify("正在请求复位并等待 USB 状态变化")

        self.client.transport.timeout = RESET_USB_TIMEOUT_MS
        acknowledged = False
        payload_accepted = True
        try:
            try:
                response = self.client.execute(profile.entry, d211_rom_echo=profile.soc == "D211")
            except HandoffUnconfirmed as exc:
                payload_accepted = exc.payload_accepted
            else:
                if response:
                    raise ProtocolError("复位服务返回异常数据")
                try:
                    reply = self.read_reply(RESET, 0, 0)
                except TransferError:
                    pass
                else:
                    if reply[6]:
                        raise ProtocolError(f"设备拒绝复位，服务错误 {reply[6]}")
                    acknowledged = True
        finally:
            self.close()
            self.device = None

        report = {"soc": profile.soc, "port": self.port, "uid": target, "acknowledged": acknowledged,
                  "exec_payload_accepted": payload_accepted,
                  "usb_address_before": previous["address"], "result": "reset_unconfirmed"}
        backend = get_backend()
        deadline = time.monotonic() + RESET_WATCH_SECONDS
        departed = False
        while time.monotonic() < deadline:
            devices = [dev for dev in find_devices(backend) if identity(dev)["port_path"] == self.port]
            if not devices:
                departed = True
            elif len(devices) == 1 and (departed or devices[0].address != previous["address"]):
                dev = devices[0]
                transport = None
                try:
                    transport = UsbTransport(dev, RESET_USB_TIMEOUT_MS, self.journal)
                    _, info = UpgradeClient(transport, self.journal).hwinfo()
                except (OSError, ProtocolError):
                    pass  # An enumerating bootloader may not be ready to answer yet.
                else:
                    if info.get("chip_uid") == target and info.get("build_date") == profile.rom and info["boot_stage"] == 0:
                        return {**report, "usb_address_after": dev.address, "result": "reset_confirmed"}
                finally:
                    if transport:
                        transport.close()
            time.sleep(0.10)
        return {**report, "left_bootrom_usb": departed}

    def read_block(self, index, offset, size, address=None, poison=0xA5):
        if self.profile.soc == "D125" and not self.writable:
            return super().read_block(index, offset, size, address, poison)
        if index != 0 or not self.device:
            raise ProtocolError("请先识别 NOR Flash")
        return self.request(READ, offset, size, poison=poison)


def validate_sfdp(sfdp, profile):
    # The qualified D211/EF4019 board has historically returned this exact
    # pattern for SFDP. Its 32 MiB geometry was qualified by full-chip readback.
    if profile.soc == "D211" and sfdp == b"\xff" * 128 + b"\0" * 128:
        return "JEDEC EF4019 / qualified D211 NOR profile"
    if len(sfdp) != 256 or sfdp[:4] != b"SFDP":
        raise ProtocolError("NOR SFDP 参数无效")
    for index in range(min(sfdp[6] + 1, 31)):
        start = 8 + 8 * index
        param = sfdp[start:start + 8]
        if param[0] != 0 or param[7] != 255:
            continue
        offset = int.from_bytes(param[4:7], "little")
        if param[3] < 9 or offset + 36 > len(sfdp):
            break
        density = struct.unpack_from("<I", sfdp, offset + 4)[0]
        if density not in (profile.capacity * 8 - 1, 0x80000000 | ((profile.capacity * 8).bit_length() - 1)):
            raise ProtocolError("JEDEC 与 SFDP 容量不一致")
        erase = (profile.erase.bit_length() - 1, 0x20 if profile.soc == "D125" else 0xD8)
        if erase not in tuple(zip(sfdp[offset + 28:offset + 36:2], sfdp[offset + 29:offset + 36:2])):
            raise ProtocolError("SFDP 擦除几何与代理不一致")
        return "JEDEC + SFDP"
    raise ProtocolError("SFDP 基本参数表不完整")


@dataclass(frozen=True)
class Segment:
    offset: int
    data: bytes
    label: str


@dataclass(frozen=True)
class FlashPlan:
    profile: Profile
    segments: tuple

    def describe(self):
        return {"soc": self.profile.soc, "jedec": self.profile.jedec,
                "segments": [{"partition": item.label, "offset": item.offset, "length": len(item.data),
                              "sha256": hashlib.sha256(item.data).hexdigest()} for item in self.segments]}


def plan_flash(profile, path, *, offset=0, layout=None, partitions=()):
    with Path(path).open("rb") as source:
        is_package = source.read(8) == b"AIC.FW\0\0"
        source.seek(0)
        if not is_package:
            if Path(path).suffix.lower() != ".bin" or offset < 0 or layout or partitions:
                raise ImageError("请选择 AIC.FW 镜像或带有效偏移的原始 .bin")
            data = source.read(profile.capacity + 1)
            if not data or offset + len(data) > profile.capacity:
                raise ImageError("原始镜像为空或超出 Flash 容量")
            return FlashPlan(profile, (Segment(offset, data, "raw"),))

        image = parse_image(source)
        if image.soc_family != profile.soc or image.media != "spi-nor" or image.device_ids[0] != profile.controller:
            raise ImageError("镜像平台或介质与设备不匹配")
        if offset:
            raise ImageError("原始偏移仅适用于 .bin")
        if layout:
            _, regions = load_layout(layout, image, profile.capacity)
        else:
            regions = nor_layout_from_env(source, image, profile.capacity)

        requested = set(partitions)
        found = set()
        segments = []
        for component in image.components:
            if not component.name.startswith("image.target."):
                continue
            names = [name for name in component.partitions.split(";") if name and (not requested or name in requested)]
            if not names:
                continue
            attrs = set(component.attributes.split(";"))
            if "mtd" not in attrs or attrs - {"mtd", "required", "optional"}:
                raise ImageError(f"不支持该组件的写入方式：{component.name}")
            for name in names:
                region = regions.get(name)
                if region is None or name in found:
                    raise ImageError(f"分区缺失或重复：{name}")
                if component.size > region[1]:
                    raise ImageError(f"组件超出板级分区范围：{name}")
                found.add(name)
            source.seek(component.offset)
            data = source.read(component.size)
            if len(data) != component.size or zlib.crc32(data) != component.crc32:
                raise ImageError(f"组件 CRC32 不符：{component.name}")
            segments.extend(Segment(regions[name][0], data, name) for name in names)
        if not segments or requested - found:
            raise ImageError("没有可写入的目标分区或选择的分区不存在")
        segments.sort(key=lambda segment: segment.offset)
        return FlashPlan(profile, tuple(segments))


def apply_plan(session, plan, *, uid=None, progress=lambda done, total: None):
    if not session.client:
        session.open()
    if session.profile != plan.profile or not session.writable or (uid and session.info["chip_uid"] != uid):
        raise ProtocolError("连接的设备与烧录计划不一致")
    block = plan.profile.erase
    regions = {}
    for item in plan.segments:
        for base in range(item.offset // block * block, item.offset + len(item.data), block):
            regions.setdefault(base, []).append(item)
    progress(0, len(regions))
    report = session.prepare()

    def read_sector(base):
        return b"".join(session.read_block(0, base + position, min(WINDOW, block - position))
                        for position in range(0, block, WINDOW))

    changed = 0
    for index, (base, items) in enumerate(sorted(regions.items()), 1):
        before = read_sector(base)
        desired = bytearray(before)
        for item in items:
            start = max(base, item.offset)
            end = min(base + block, item.offset + len(item.data))
            desired[start - base:end - base] = item.data[start - item.offset:end - item.offset]
        if before != desired:
            # Complete the current sector on cooperative cancellation after erase.
            session.check_cancel()
            cancel = session.cancel
            session.cancel = type(cancel)()
            try:
                session.request(ERASE, base, block)
                if read_sector(base) != b"\xff" * block:
                    raise ProtocolError("擦除后扇区仍有数据")
                for position in range(0, block, WINDOW):
                    payload = bytes(desired[position:position + WINDOW])
                    if payload != b"\xff" * len(payload):
                        session.request(PROGRAM, base + position, len(payload), payload)
                if read_sector(base) != desired:
                    raise ProtocolError(f"写后复读不一致，Flash 偏移 {base:#x}")
            except Exception as exc:
                raise ProtocolError(f"扇区 {base:#x} 写入未确认，已完成 {changed} 个变更扇区：{exc}") from exc
            finally:
                session.cancel = cancel
            changed += 1
        progress(index, len(regions))
    return {**plan.describe(), "port": session.port, "uid": report["hwinfo"]["chip_uid"],
            "changed_sectors": changed, "verified_sectors": len(regions), "result": "readback_verified"}


def erase_plan(profile, offset, length):
    if not 0 <= offset < offset + length <= profile.capacity or (offset | length) % profile.erase:
        raise ProtocolError(f"擦除范围必须按 {profile.erase} 字节对齐且位于 Flash 内")
    return FlashPlan(profile, (Segment(offset, b"\xff" * length, "erase"),))


class ConsoleProgress:
    """Keep progress on stderr so callers can parse the JSON result on stdout."""

    def __init__(self, unit, stream=None):
        self.unit = unit
        self.stream = sys.stderr if stream is None else stream
        self.interactive = self.stream.isatty()
        self.last = None
        self.last_percent = None
        self.last_update = 0.0
        self.line_open = False

    def __call__(self, done, total):
        if total <= 0 or self.last == (done, total):
            return
        percent = done * 100 // total
        now = time.monotonic()
        if percent == self.last_percent and done < total and now - self.last_update < 1:
            return
        width = 24
        filled = done * width // total
        bar = "#" * filled + "-" * (width - filled)
        line = f"[{bar}] {percent:3d}%  {done:,}/{total:,} {self.unit}"
        print(("\r" if self.interactive else "") + line,
              end="" if self.interactive else "\n", file=self.stream, flush=True)
        self.last = (done, total)
        self.last_percent = percent
        self.last_update = now
        self.line_open = self.interactive
        if done == total:
            self.close()

    def close(self):
        if self.line_open:
            print(file=self.stream, flush=True)
            self.line_open = False


def main(argv=None):
    parser = argparse.ArgumentParser(prog="AICMaster-cli", description=__doc__)
    parser.add_argument("--port", help="USB physical port, for example 2:2.4")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("devices", "info", "probe"):
        sub.add_parser(name)
    reset = sub.add_parser("reset", help="immediately restart the selected BootROM device")
    reset.add_argument("--uid", help="verify the UID of the selected device before reset")
    sub.add_parser("inspect").add_argument("image", type=Path)
    card = sub.add_parser("card-image")
    card.add_argument("image", type=Path)
    card.add_argument("layout", type=Path)
    card.add_argument("output", type=Path)
    backup = sub.add_parser("backup")
    backup.add_argument("output", type=Path)
    backup.add_argument("--offset", type=lambda value: int(value, 0), default=0)
    backup.add_argument("--length", type=lambda value: int(value, 0))
    backup.add_argument("--verify", choices=("full", "samples"), default="full")
    for name in ("flash", "erase"):
        operation = sub.add_parser(name)
        operation.add_argument("--soc", choices=[p.soc for p in PROFILES], required=True)
        operation.add_argument("--offset", type=lambda value: int(value, 0), default=0)
        operation.add_argument("--execute", action="store_true")
        operation.add_argument("--uid", help="Device UID from info; required with --execute")
        if name == "flash":
            operation.add_argument("image", type=Path)
            operation.add_argument("--layout", type=Path)
            operation.add_argument("--partition", action="append", default=[])
        else:
            operation.add_argument("length", type=lambda value: int(value, 0))
    args = parser.parse_args(argv)

    session = None
    progress = ConsoleProgress("sectors" if args.command in {"flash", "erase"} else "bytes")
    try:
        if args.command == "inspect":
            result = asdict(inspect_image(args.image, progress=progress))
        elif args.command == "card-image":
            result = export_card(args.image, args.layout, args.output, progress=progress)
        elif args.command == "devices":
            result = [identity(dev) for dev in find_devices(get_backend())]
        elif args.command in {"flash", "erase"}:
            profile = next(p for p in PROFILES if p.soc == args.soc)
            if args.command == "flash":
                plan = plan_flash(profile, args.image, offset=args.offset, layout=args.layout, partitions=args.partition)
            else:
                plan = erase_plan(profile, args.offset, args.length)
            result = plan.describe()
            if args.execute:
                if not args.uid:
                    raise ProtocolError("执行时需要 --uid，使用 info 查看当前设备 UID")
                session = NorSession(args.port, writable=True)
                info = session.open()
                if session.profile != profile or info.get("chip_uid") != args.uid.lower():
                    raise ProtocolError("连接的设备与烧录计划不一致")
                result = apply_plan(session, plan, uid=args.uid.lower(), progress=progress)
            else:
                result["result"] = "planned"
        else:
            session = NorSession(args.port)
            if args.command == "backup":
                result = session.backup(0, args.output, args.offset, args.length, args.verify, progress)
            elif args.command == "probe":
                result = session.prepare()
            elif args.command == "reset":
                result = session.reset(uid=args.uid)
            else:
                result = session.open()
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 2 if args.command == "reset" and result["result"] == "reset_unconfirmed" else 0
    except (OSError, ValueError, ProtocolError, Cancelled) as exc:
        progress.close()
        print(str(exc), file=sys.stderr)
        return 1
    finally:
        progress.close()
        if session:
            session.close()


if __name__ == "__main__":
    raise SystemExit(main())
