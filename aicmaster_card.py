"""Export a GPT disk image from the target partitions of an AIC.FW MMC package."""
from dataclasses import replace
import os
from pathlib import Path
import struct
from tempfile import NamedTemporaryFile
from uuid import UUID, uuid4
import zlib

from aicmaster_image import ImageError, consume_component, load_layout, parse_image


SECTOR = 512
ENTRY_COUNT = 128
ENTRY_SIZE = 128
FIRST_LBA = 34
PARTITION_TYPE = UUID("0fc63daf-8483-4772-8e79-3d69d8477de4").bytes_le


def header(current, alternate, entries_lba, last, guid, entries_crc):
    record = bytearray(struct.pack("<8sIIIIQQQQ16sQIII", b"EFI PART", 0x10000, 92, 0, 0, current,
                                   alternate, FIRST_LBA, last - (FIRST_LBA - 1), guid,
                                   entries_lba, ENTRY_COUNT, ENTRY_SIZE, entries_crc))
    struct.pack_into("<I", record, 16, zlib.crc32(record))
    return record.ljust(SECTOR, b"\0")


def gpt_records(capacity, partitions):
    last = capacity // SECTOR - 1
    protective = bytearray(SECTOR)
    struct.pack_into("<B3sB3sII", protective, 446, 0, b"\0\x02\0", 0xEE, b"\xff" * 3, 1, min(last, 0xffffffff))
    protective[510:512] = b"\x55\xaa"
    entries = bytearray(ENTRY_COUNT * ENTRY_SIZE)
    for index, (name, (start, length)) in enumerate(partitions.items()):
        encoded = name.encode("utf-16-le")
        if not encoded or len(encoded) > 72 or not all(char.isprintable() for char in name):
            raise ImageError(f"无效的 GPT 分区名：{name}")
        struct.pack_into("<16s16sQQQ72s", entries, index * ENTRY_SIZE, PARTITION_TYPE, uuid4().bytes_le,
                         start // SECTOR, (start + length) // SECTOR - 1, 0, encoded)
    guid, crc = uuid4().bytes_le, zlib.crc32(entries)
    backup = last - len(entries) // SECTOR
    return ((0, protective), (SECTOR, header(1, last, 2, last, guid, crc)), (2 * SECTOR, entries),
            (backup * SECTOR, entries), (last * SECTOR, header(last, 1, backup, last, guid, crc)))


def export_card(image_path, layout_path, output, check_cancel=lambda: None, progress=lambda done, total: None):
    output = Path(output).resolve()
    if output.suffix.lower() != ".img" or output.exists():
        raise ImageError("请选择新的 .img 输出文件")
    with Path(image_path).open("rb") as source:
        image = parse_image(source)
        if not image.soc_family or image.media != "mmc":
            raise ImageError("请选择 D125 / D211 的 MMC 升级包")
        capacity, partitions = load_layout(layout_path, image)
        if (capacity % SECTOR or capacity < 1024 * SECTOR or len(partitions) > ENTRY_COUNT
                or any(start % SECTOR or length % SECTOR or start < FIRST_LBA * SECTOR
                       or start + length > capacity - 33 * SECTOR for start, length in partitions.values())):
            raise ImageError("GPT 容量或分区边界不符合 512 字节扇区布局")
        partitions = dict(sorted(partitions.items(), key=lambda item: item[1][0]))
        records = gpt_records(capacity, partitions)

        writes = {}
        for component in image.components:
            if not component.name.startswith("image.target."):
                continue
            if set(component.attributes.split(";")) - {"block", "required", "optional"}:
                raise ImageError(f"不支持该组件的 MMC 写入方式：{component.name}")
            for name in component.partitions.split(";"):
                if name not in partitions or name in writes or component.size > partitions[name][1]:
                    raise ImageError(f"MMC 目标分区缺失、重复或容量不足：{name}")
                writes[name] = component
        boot = next((component for name, component in writes.items() if partitions[name][0] == FIRST_LBA * SECTOR), None)
        if boot:
            source.seek(boot.offset)
        if not boot or source.read(4) != b"AIC ":
            raise ImageError("缺少从 LBA 34 开始的 AIC 启动组件")

        done = 0
        total = sum(component.size for component in writes.values()) * 2
        progress(0, total)

        def advance(size):
            nonlocal done
            done += size
            progress(done, total)

        partial = None
        try:
            with NamedTemporaryFile(mode="w+b", dir=output.parent, prefix=".aicmaster-", suffix=".partial", delete=False) as target:
                partial = Path(target.name)
                target.truncate(capacity)
                for offset, record in records:
                    target.seek(offset)
                    target.write(record)
                for name, component in writes.items():
                    target.seek(partitions[name][0])
                    consume_component(source, component, target, check_cancel, advance)
                target.flush()
                os.fsync(target.fileno())
                for offset, record in records:
                    target.seek(offset)
                    if target.read(len(record)) != record:
                        raise ImageError("GPT 文件复读不一致")
                for name, component in writes.items():
                    consume_component(target, replace(component, offset=partitions[name][0]),
                                      check_cancel=check_cancel, progress=advance)
            check_cancel()
            if os.name == "nt":
                os.rename(partial, output)
            else:
                os.link(partial, output)
            return {"file": str(output), "size_bytes": capacity, "soc": image.soc_family,
                    "partitions": list(partitions), "verified_components": len(writes)}
        finally:
            if partial:
                partial.unlink(missing_ok=True)
