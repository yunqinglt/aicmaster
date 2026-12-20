"""D125CCV SPI0/PB read-only Flash backup over PyUSB.

The tiny SRAM service returns to BROM after each operation. It contains only
JEDEC ID (9F), SFDP (5A), and three-byte READ (03) SPI commands.
"""
from __future__ import annotations
import hashlib
import json
import os
from pathlib import Path
import struct
import threading
import time
from datetime import datetime, timezone
from aicmaster_usb import ProtocolError, UpgradeClient, UsbTransport, get_backend, identity, select_device

SERVICE_SHA256 = "deb115e12240b9c9a5f66ef1f3bfd59b750127bba4ea2a698522424d7f0bdae7"
SERVICE_FILE = Path(__file__).resolve().parent / "agents/aicmaster_d125_read.bin"
ENTRY, MAILBOX, DATA, CHUNK = 0x30043100, 0x30043D00, 0x30043E00, 1024
MAGIC, DONE = 0x44313235, 0x454E4F44
ROM_BUILD = "25-11-10 10:01"

class Cancelled(RuntimeError):
    pass

def digest_file(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        for chunk in iter(lambda: f.read(1024*1024), b""):
            h.update(chunk)
    return h.hexdigest()

def nor_geometry(jedec, sfdp):
    if len(jedec) != 3 or jedec[0] in (0,255) or not 16 <= jedec[2] <= 24:
        raise ProtocolError("未知 NOR ID 或容量超出 16 MiB 三字节地址范围")
    capacity = 1 << jedec[2]
    if len(sfdp) < 16 or sfdp[:4] != b"SFDP":
        raise ProtocolError("SFDP 参数表无效，不能自动确定 Flash 容量")
    density = None
    for index in range(min(sfdp[6]+1, (len(sfdp)-8)//8)):
        header = sfdp[8+index*8:16+index*8]
        if header[0] == 0 and header[7] == 255:
            address = int.from_bytes(header[4:7], "little")
            if header[3] < 2 or address+8 > len(sfdp):
                raise ProtocolError("SFDP BFPT 超出已读取的参数窗口")
            raw = struct.unpack_from("<I", sfdp, address+4)[0]
            if raw & 0x80000000:
                exponent = raw & 0x7FFFFFFF
                if not 19 <= exponent <= 27:
                    raise ProtocolError("SFDP 容量指数不受支持")
                density = (1 << exponent)//8
            else:
                density = (raw+1)//8
            break
    if density != capacity:
        raise ProtocolError(f"JEDEC 容量 {capacity} 与 SFDP 容量 {density} 不一致")
    return capacity

class DeviceSession:
    def __init__(self, port=None, journal=None, notify=None, cancel=None):
        self.port = port
        self.journal = journal or (lambda *a, **kw: None)
        self.notify = notify or (lambda message: None)
        self.cancel = cancel or threading.Event()
        self.client, self.info, self.device = None, None, None
        self.sequence = 0

    def check_cancel(self):
        if self.cancel.is_set():
            raise Cancelled("已停止；已读取的数据保留为 .partial 文件")

    def open(self):
        dev = select_device(get_backend(), self.port)
        ident = identity(dev)
        if not ident["ports"]:
            raise ProtocolError("无法取得 USB 物理端口路径")
        self.port = ident["port_path"]
        self.client = UpgradeClient(UsbTransport(dev, 15000, self.journal), self.journal)
        _, self.info = self.client.hwinfo()
        return self.info

    def close(self):
        if self.client:
            self.client.transport.close()
            self.client = None

    def write_ram(self, address, data):
        # This method cannot write arbitrary addresses or Flash.
        if not data or not (ENTRY <= address < address+len(data) <= MAILBOX
                             or MAILBOX <= address < address+len(data) <= DATA+CHUNK):
            raise ProtocolError("SRAM 写入超出专用服务/邮箱范围")
        self.client.begin(2, 8+len(data))
        self.client.transport.write_packet(struct.pack("<II", address, len(data)))
        for offset in range(0, len(data), 512):
            self.client.transport.write_packet(data[offset:offset+512])
        if self.client.finish(2):
            raise ProtocolError("RAM WRITE 返回异常数据")

    def call(self, operation, address=0, size=256, poison=0xA5):
        self.check_cancel()
        if (operation not in (1,2) or (operation == 1 and size != 256)
                or not 0 < size <= CHUNK or not 0 <= address < address+size <= 0x1000000):
            raise ProtocolError("只允许受限的 SFDP/Flash 读取操作")
        self.sequence = (self.sequence+1) & 0xFFFFFFFF
        payload = struct.pack("<6I", MAGIC, operation, address, size, self.sequence, 0)
        # Poison both result and data to detect stale/no-op service execution.
        self.write_ram(MAILBOX, payload + bytes([poison])*(DATA-MAILBOX+size-len(payload)))
        if self.client.execute(ENTRY):
            raise ProtocolError("SRAM 服务返回异常响应")
        raw = self.client.read_memory(MAILBOX, 32)
        magic, op, addr, count, seq, done, result, jedec = struct.unpack("<8I", raw)
        if (magic,op,addr,count,seq,done) != (MAGIC,operation,address,size,self.sequence,self.sequence^DONE):
            raise ProtocolError("SRAM 服务完成标志/序列号不符")
        if result:
            raise ProtocolError(f"SPI 只读服务错误：{struct.unpack('<i', struct.pack('<I',result))[0]}")
        chip = jedec.to_bytes(4,"little")[:3]
        if self.device and chip.hex() != self.device["jedec_id"]:
            raise ProtocolError("Flash ID 在回读中发生变化")
        return chip, self.client.read_memory(DATA, 256 if operation == 1 else size)

    def prepare(self):
        self.check_cancel()
        if self.client is None:
            self.open()
        if self.info["boot_stage"] != 0 or self.info.get("build_date") != ROM_BUILD:
            raise ProtocolError("请进入 BOOT；当前适配 D125 BROM 25-11-10 10:01")
        if self.info.get("security_flags") != 0:
            raise ProtocolError("安全启动设备尚未适配")
        code = SERVICE_FILE.read_bytes()
        if hashlib.sha256(code).hexdigest() != SERVICE_SHA256:
            raise ProtocolError("SRAM 只读服务 SHA-256 不符")
        self.notify("正在加载 SRAM 只读服务")
        self.write_ram(ENTRY, code)
        if self.client.read_memory(ENTRY, len(code)) != code:
            raise ProtocolError("SRAM 服务回读不一致，未执行")
        jedec, sfdp = self.call(1)
        capacity = nor_geometry(jedec, sfdp)
        self.device = dict(index=0, type="spi-nor", interface="SPI0 / PB", jedec_id=jedec.hex(),
                           size_bytes=capacity, capacity_source="JEDEC + SFDP", sfdp_hex=sfdp.hex())
        self.notify(f"Flash {jedec.hex().upper()}，{capacity//1024//1024} MiB")
        return dict(port=self.port, hwinfo=self.info, devices=[self.device], service_sha256=SERVICE_SHA256)

    def read_block(self, index, offset, size, address=None, poison=0xA5):
        if index != 0 or not self.device or offset+size > self.device["size_bytes"]:
            raise ProtocolError("Flash 读取范围无效")
        return self.call(2, offset, size, poison)[1]

    def backup(self, device_index, destination, offset=0, length=None, verify="samples", progress=None):
        progress = progress or (lambda done,total: None)
        report = self.prepare()
        capacity = self.device["size_bytes"]
        length = capacity-offset if length is None else length
        if device_index != 0 or offset < 0 or length <= 0 or offset+length > capacity:
            raise ProtocolError("回读范围超出 Flash")
        if verify not in {"samples","full"}:
            raise ProtocolError("未知校验方式")
        dest = Path(destination).resolve()
        partial, metadata = Path(str(dest)+".partial"), Path(str(dest)+".json")
        if any(p.exists() for p in (dest,partial,metadata)):
            raise ProtocolError("备份文件已存在，请选择新文件名")
        dest.parent.mkdir(parents=True,exist_ok=True)
        report.update(device=self.device,offset=offset,length=length,file=str(dest),verify=verify,
                      bytes_read=0,result="in_progress",flash_modified=False,
                      started_at_utc=datetime.now(timezone.utc).isoformat())
        owned = False
        started = time.monotonic()
        positions = (range(0,length,CHUNK) if verify=="full" else
                     sorted({0,length//2,max(0,length-CHUNK)}))
        verify_size = length if verify=="full" else sum(min(CHUNK,length-position) for position in positions)
        total = length + verify_size
        progress(0,total)
        try:
            with partial.open("xb") as output:
                owned = True
                amount = min(CHUNK,length)
                a = self.read_block(0,offset,amount,poison=0xA5)
                b = self.read_block(0,offset,amount,poison=0x5A)
                if a != b:
                    raise ProtocolError("首次独立复读不一致")
                self.notify("正在回读 Flash")
                for position in range(0,length,CHUNK):
                    data = self.read_block(0,offset+position,min(CHUNK,length-position))
                    output.write(data)
                    report["bytes_read"] += len(data)
                    progress(report["bytes_read"],total)
                output.flush();os.fsync(output.fileno())
            self.notify("正在复读校验")
            verified = 0
            with partial.open("rb") as saved:
                for position in positions:
                    amount = min(CHUNK,length-position)
                    fresh = self.read_block(0,offset+position,amount,poison=0x5A)
                    saved.seek(position)
                    if saved.read(amount) != fresh:
                        raise ProtocolError(f"复读不一致：Flash {offset+position:#x}")
                    verified += amount
                    if length+verified < total:progress(length+verified,total)
            self.check_cancel()
            report.update(sha256=digest_file(partial),verified_bytes=verified,
                          result="full_readback_verified" if verify=="full" else "sample_readback_verified",
                          elapsed_seconds=round(time.monotonic()-started,3))
            # Commit the completed backup without replacing any existing file.
            # Windows rename is exclusive; POSIX link also refuses replacement.
            # Same-directory rename supports FAT/exFAT as well as NTFS.
            if os.name == "nt":
                os.rename(partial,dest)
            else:
                os.link(partial,dest)
            try:
                with metadata.open("x",encoding="utf-8") as f:
                    json.dump(report,f,ensure_ascii=False,indent=2)
            except Exception:
                # A complete image may exist; no existing output is removed.
                raise
            if partial.exists():
                partial.unlink()
            progress(total,total)
            return report
        except Exception as exc:
            report.update(result="cancelled" if isinstance(exc,Cancelled) else "failed",error=str(exc))
            if owned and not metadata.exists():
                with metadata.open("x",encoding="utf-8") as f:
                    json.dump(report,f,ensure_ascii=False,indent=2)
            raise
