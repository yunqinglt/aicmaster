"""Read ArtInChip AIC.FW packages without running their updater components."""
from dataclasses import dataclass
import json
from pathlib import Path
import os
import re
import struct
import zlib


HEADER = struct.Struct("<8s64s64s64s64s4s64sIIII")
META = struct.Struct("<8s64s64sIIII64s64s")
META_STRIDE = 512
HEADER_SIZE = 2048
COPY_CHUNK = 1024 * 1024
PLATFORMS = {"d125": "D125", "d211": "D211"}
FAMILIES = {"d12p": "D125", "d21x": "D211"}


class ImageError(ValueError):
    pass


def field(raw):
    value = raw.split(b"\0", 1)[0].decode("utf-8", errors="strict")
    if any(not char.isprintable() for char in value):
        raise ImageError("镜像元数据含有无效字符")
    return value


@dataclass(frozen=True)
class Component:
    name: str
    partitions: str
    offset: int
    size: int
    crc32: int
    ram: int
    attributes: str
    filename: str


@dataclass(frozen=True)
class Image:
    platform: str
    product: str
    version: str
    media: str
    device_ids: tuple
    components: tuple

    @property
    def soc_family(self):
        platform = self.platform.lower()
        if platform in PLATFORMS:
            return PLATFORMS[platform]
        family = FAMILIES.get(platform)
        if family and re.search(rf"(?<![a-z0-9]){family.lower()}(?![0-9])", self.product.lower()):
            return family
        return None


def parse_image(source):
    size = source.seek(0, os.SEEK_END)
    source.seek(0)
    header = source.read(HEADER.size)
    if len(header) != HEADER.size:
        raise ImageError("AIC.FW 镜像头不完整")
    magic, platform, product, version, media, ids, _, meta, meta_size, data, data_size = HEADER.unpack(header)
    if magic != b"AIC.FW\0\0":
        raise ImageError("文件不是 AIC.FW 升级镜像")
    if (meta < HEADER_SIZE or meta % META_STRIDE or not meta_size
            or meta_size % META_STRIDE or meta_size // META_STRIDE > 4096
            or not meta + meta_size <= data <= size):
        raise ImageError("镜像元数据区域越界或未对齐")
    # SDK writers may omit the final alignment padding from the physical file.
    if data + data_size - size >= HEADER_SIZE:
        raise ImageError("镜像数据区域不完整")

    components = []
    names = set()
    ranges = []
    for position in range(meta, meta + meta_size, META_STRIDE):
        source.seek(position)
        record = source.read(META_STRIDE)
        if not any(record):
            continue
        marker, name, part, offset, length, crc, ram, attrs, filename = META.unpack_from(record)
        if marker != b"META\0\0\0\0":
            raise ImageError(f"镜像组件记录无效，偏移 {position:#x}")
        name = field(name)
        if not name or name in names or not length:
            raise ImageError(f"组件名称重复或大小无效：{name}")
        if name == "image.info":
            valid_range = offset == 0 and length == HEADER_SIZE
        else:
            valid_range = data <= offset < offset + length <= min(size, data + data_size)
            ranges.append((offset, offset + length))
        if not valid_range:
            raise ImageError(f"组件数据越界：{name}")
        names.add(name)
        components.append(Component(name, field(part), offset, length, crc, ram, field(attrs), field(filename)))

    ranges.sort()
    if not components or any(left[1] > right[0] for left, right in zip(ranges, ranges[1:])):
        raise ImageError("镜像组件为空或数据区域重叠")
    return Image(field(platform), field(product), field(version), field(media), tuple(ids), tuple(components))


def consume_component(source, component, output=None, check_cancel=lambda: None, progress=lambda size: None):
    """Copy or verify one component from the already-open package."""
    source.seek(component.offset)
    remaining = component.size
    crc = 0
    while remaining:
        check_cancel()
        chunk = source.read(min(remaining, COPY_CHUNK))
        if not chunk:
            raise ImageError(f"组件数据不完整：{component.name}")
        crc = zlib.crc32(chunk, crc)
        if output is not None:
            output.write(chunk)
        remaining -= len(chunk)
        progress(len(chunk))
    if crc != component.crc32:
        raise ImageError(f"组件 CRC32 不符：{component.name}（{crc:08x} != {component.crc32:08x}）")


def inspect_image(path, check_cancel=lambda: None, progress=lambda done, total: None):
    with Path(path).open("rb") as source:
        image = parse_image(source)
        if not image.soc_family:
            raise ImageError(f"当前只支持 D125 / D211 镜像：{image.platform}")
        done = 0
        total = sum(component.size for component in image.components)
        progress(0, total)

        def advance(size):
            nonlocal done
            done += size
            progress(done, total)

        for component in image.components:
            consume_component(source, component, check_cancel=check_cancel, progress=advance)
        return image


def load_layout(path, image, capacity=None):
    with Path(path).open("r", encoding="utf-8-sig") as stream:
        contents = stream.read(256 * 1024 + 1)
    if len(contents) > 256 * 1024:
        raise ImageError("分区表文件过大")
    table = json.loads(contents)
    if not isinstance(table, dict) or any(table.get(key) != expected for key, expected in (
        ("soc", image.soc_family), ("product", image.product), ("device_id", image.device_ids[0]),
    )) or not isinstance(table.get("partitions"), dict):
        raise ImageError("分区表的平台、产品或控制器与镜像不一致")
    size = table.get("capacity")
    if type(size) is not int or not 0 < size <= 2 ** 41 or (capacity is not None and size != capacity):
        raise ImageError("分区表容量无效或与目标不一致")
    partitions = table["partitions"]
    validate_regions(partitions, size)
    return size, partitions


def validate_regions(partitions, capacity):
    ranges = []
    for name, region in partitions.items():
        if not isinstance(region, list) or len(region) != 2 or any(type(value) is not int for value in region):
            raise ImageError(f"分区定义无效：{name}")
        start, length = region
        if not 0 <= start < start + length <= capacity:
            raise ImageError(f"分区超出介质范围：{name}")
        ranges.append((start, start + length))
    ranges.sort()
    if not ranges or any(left[1] > right[0] for left, right in zip(ranges, ranges[1:])):
        raise ImageError("分区表为空或存在重叠")


def parse_mtd_regions(spec, capacity):
    def size_bytes(token):
        match = re.fullmatch(r"(0x[0-9a-f]+|[0-9]+)\s*([kmg]?)", token.strip().lower())
        if not match:
            raise ImageError(f"MTD 数值无效：{token}")
        number, unit = match.groups()
        return int(number, 16 if number.startswith("0x") else 10) << {"": 0, "k": 10, "m": 20, "g": 30}[unit]

    regions = {}
    position = 0
    entries = spec.split(",")
    for index, entry in enumerate(entries):
        match = re.fullmatch(r"\s*([^@()]+?)(?:@([^()]+))?\(([^(),;]+)\)\s*", entry)
        if not match:
            raise ImageError(f"无法解析 MTD 分区：{entry}")
        length, offset, name = match.groups()
        if name in regions or (length.strip() == "-" and index != len(entries) - 1):
            raise ImageError(f"MTD 分区名重复或剩余容量分区位置无效：{name}")
        start = size_bytes(offset) if offset else position
        size = capacity - start if length.strip() == "-" else size_bytes(length)
        regions[name] = [start, size]
        position = start + size
    validate_regions(regions, capacity)
    return regions


def nor_layout_from_env(source, image, capacity):
    candidates = {"image.target.env", "image.target.env_r", "image.updater.env"}
    controller = f"spi{image.device_ids[0]}.0:"
    specs = set()
    for component in image.components:
        if component.name not in candidates or not 8 <= component.size <= COPY_CHUNK:
            continue
        source.seek(component.offset)
        payload = source.read(component.size)
        if len(payload) != component.size or zlib.crc32(payload) != component.crc32:
            raise ImageError(f"环境组件 CRC32 不符：{component.name}")
        crc = struct.unpack_from("<I", payload)[0]
        for env_start in (4, 5):
            if zlib.crc32(payload[env_start:]) != crc:
                continue
            env, separator, _ = payload[env_start:].partition(b"\0\0")
            if not separator:
                continue
            for item in env.split(b"\0"):
                if item.startswith(b"MTD="):
                    for device in item[4:].decode("ascii").split(";"):
                        if device.startswith(controller):
                            specs.add(device[len(controller):])
    if len(specs) != 1:
        raise ImageError("镜像没有唯一且有效的 MTD 布局，请选择板级分区表 JSON")
    return parse_mtd_regions(specs.pop(), capacity)
