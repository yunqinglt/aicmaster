"""Regression coverage for package validation, sector writes and GPT export."""
import hashlib
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import struct
import sys
from tempfile import TemporaryDirectory
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import zlib

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from aicmaster_card import export_card
from aicmaster import (DONE, ERASE, MAGIC, MAILBOX, PROBE, PROGRAM, PROFILES,
                           RESET, RESET_ARM, ConsoleProgress, NorSession, apply_plan, main,
                           plan_flash, validate_sfdp)
from aicmaster_image import HEADER, META, ImageError, inspect_image
from aicmaster_backup import Cancelled
from aicmaster_usb import HandoffUnconfirmed, ProtocolError


D125 = PROFILES[0]
BOOT = b"AIC " + bytes(range(251)) * 5
APP = b"application" * 51


def fixture(path, media=b"spi-nor", mtd=None):
    slots, data = 4, 4096
    records = [
        (b"image.updater.boot", b"", b"updater", b"run;required"),
        (b"image.target.boot", b"boot;boot_r", BOOT, b"mtd;required" if media == b"spi-nor" else b"block;required"),
        (b"image.target.app", b"app", APP, b"mtd;required" if media == b"spi-nor" else b"block;required"),
    ]
    if mtd is not None:
        env = (b"MTD=" + mtd + b"\0\0").ljust(508, b"\0")
        payload = struct.pack("<I", zlib.crc32(env)) + env
        records.append((b"image.updater.env", b"", payload, b"required"))
    raw = bytearray(data + 2048 * len(records))
    HEADER.pack_into(raw, 0, b"AIC.FW", b"d125", b"board", b"1.0", media, b"", b"",
                     2048, 512 * slots, data, len(raw) - data)
    for index, (name, partitions, payload, attrs) in enumerate(records):
        offset = data + index * 2048
        META.pack_into(raw, 2048 + index * 512, b"META", name, partitions, offset,
                       len(payload), zlib.crc32(payload), 0xffffffff, attrs, b"payload.bin")
        raw[offset:offset + len(payload)] = payload
    path.write_bytes(raw)


def layout(path, partitions, capacity=8 << 20):
    path.write_text(json.dumps({"soc": "D125", "product": "board", "device_id": 0,
                                "capacity": capacity, "partitions": partitions}), encoding="utf-8")


class PackageTests(unittest.TestCase):
    def test_cli_inspect_reports_progress_on_stderr_only(self):
        with TemporaryDirectory() as directory:
            image = Path(directory) / "firmware.img"
            fixture(image)
            stdout, stderr = StringIO(), StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr):
                self.assertEqual(main(["inspect", str(image)]), 0)
            self.assertEqual(json.loads(stdout.getvalue())["product"], "board")
            self.assertIn("0%", stderr.getvalue())
            self.assertIn("100%", stderr.getvalue())
            self.assertIn("bytes", stderr.getvalue())

    def test_terminal_progress_closes_after_partial_operation(self):
        class Terminal(StringIO):
            def isatty(self):
                return True

        stream = Terminal()
        progress = ConsoleProgress("sectors", stream)
        progress(0, 3)
        progress(1, 3)
        progress.close()
        self.assertIn("33%  1/3 sectors", stream.getvalue())
        self.assertNotIn("100%", stream.getvalue())
        self.assertTrue(stream.getvalue().endswith("\n"))

    def test_uses_only_matching_embedded_mtd_layout(self):
        with TemporaryDirectory() as directory:
            image = Path(directory) / "firmware.img"
            fixture(image, mtd=b"spi1.0:32k(app);spi0.0:4k(boot),0x1000@0x2000(boot_r),-(app)")
            plan = plan_flash(D125, image)
            self.assertEqual([(item.label, item.offset) for item in plan.segments],
                             [("boot", 0), ("boot_r", 8192), ("app", 12288)])
            fixture(image, mtd=b"spi0.0:16m(boot),-(app)")
            with self.assertRaisesRegex(ImageError, "超出介质"):
                plan_flash(D125, image)

    def test_selects_targets_and_redundant_partition(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            image, config = root / "firmware.img", root / "layout.json"
            fixture(image)
            layout(config, {"boot": [0, 4096], "boot_r": [4096, 4096], "app": [8192, 4096]})
            self.assertEqual(len(inspect_image(image).components), 3)
            plan = plan_flash(D125, image, layout=config, partitions=["boot", "boot_r"])
            self.assertEqual([(item.offset, item.data) for item in plan.segments], [(0, BOOT), (4096, BOOT)])
            with self.assertRaisesRegex(ImageError, "不存在"):
                plan_flash(D125, image, layout=config, partitions=["missing"])

    def test_corrupt_target_and_misplaced_metadata_are_rejected(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            image, config = root / "firmware.img", root / "layout.json"
            fixture(image)
            layout(config, {"boot": [0, 4096], "boot_r": [4096, 4096], "app": [8192, 4096]})
            raw = bytearray(image.read_bytes())
            raw[6144] ^= 1
            image.write_bytes(raw)
            with self.assertRaisesRegex(ImageError, "CRC32"):
                inspect_image(image)
            with self.assertRaisesRegex(ImageError, "CRC32"):
                plan_flash(D125, image, layout=config)
            struct.pack_into("<I", raw, 2560 + 136, 1)
            image.write_bytes(raw)
            with self.assertRaisesRegex(ImageError, "越界"):
                inspect_image(image)

    def test_gpt_records_crc_and_target_contents(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            image, config, output = root / "firmware.img", root / "layout.json", root / "sd.img"
            fixture(image, b"mmc")
            layout(config, {"app": [0x44400, 8192], "boot": [0x4400, 0x20000], "boot_r": [0x24400, 0x20000]})
            self.assertEqual(export_card(image, config, output)["verified_components"], 3)
            raw = output.read_bytes()
            self.assertEqual(raw[510:512], b"\x55\xaa")
            last = len(raw) // 512 - 1
            for lba, entries_lba in ((1, 2), (last, last - 32)):
                header = bytearray(raw[lba * 512:lba * 512 + 92])
                self.assertEqual(header[:8], b"EFI PART")
                crc = struct.unpack_from("<I", header, 16)[0]
                struct.pack_into("<I", header, 16, 0)
                self.assertEqual(zlib.crc32(header), crc)
                entries = raw[entries_lba * 512:(entries_lba + 32) * 512]
                self.assertEqual(zlib.crc32(entries), struct.unpack_from("<I", header, 88)[0])
                self.assertEqual(struct.unpack_from("<Q", entries, 32)[0], 34)
            self.assertEqual(raw[0x4400:0x4400 + len(BOOT)], BOOT)
            self.assertEqual(raw[0x24400:0x24400 + len(BOOT)], BOOT)
            self.assertEqual(raw[0x44400:0x44400 + len(APP)], APP)
            with self.assertRaisesRegex(ImageError, "新的"):
                export_card(image, config, output)


class SimulatedNor:
    def __init__(self):
        self.client = True
        self.cancel = threading.Event()
        self.profile = D125
        self.writable = True
        self.info = {"chip_uid": "test"}
        self.port = "test"
        self.storage = bytearray(b"\x5a" * (2 * D125.erase))
        self.commands = []
        self.after_erase = lambda: None

    def prepare(self):
        return {"hwinfo": self.info}

    def check_cancel(self):
        if self.cancel.is_set():
            raise Cancelled("stopped")

    def read_block(self, index, offset, size):
        self.check_cancel()
        return bytes(self.storage[offset:offset + size])

    def request(self, op, offset, size, data=b""):
        self.check_cancel()
        self.commands.append((op, offset, size))
        if op == ERASE:
            assert offset % size == 0 and size == D125.erase
            self.storage[offset:offset + size] = b"\xff" * size
            self.after_erase()
        elif op == PROGRAM:
            assert offset % 256 == 0 and size % 256 == 0
            self.storage[offset:offset + size] = bytes(old & new for old, new in
                                                       zip(self.storage[offset:offset + size], data))


class FlashTests(unittest.TestCase):
    def test_d211_sfdp_fallback_matches_only_qualified_response(self):
        legacy = b"\xff" * 128 + b"\0" * 128
        self.assertIn("EF4019", validate_sfdp(legacy, PROFILES[1]))
        for response, profile in ((legacy, D125), (legacy[::-1], PROFILES[1]), (b"\xff" * 256, PROFILES[1])):
            with self.assertRaises(ProtocolError):
                validate_sfdp(response, profile)

    def test_d211_execute_echo_alone_does_not_confirm_completion(self):
        session = NorSession()
        session.profile = PROFILES[1]
        session.write_service_ram = Mock()
        session.client = Mock()
        session.client.execute.return_value = b""
        session.client.read_memory.return_value = MAILBOX.pack(MAGIC, PROBE, 0, 256, 0, DONE, 0, 0x1940ef, 0)
        with self.assertRaises(ProtocolError):
            session.request(PROBE, 0, 256)
        session.client.execute.assert_called_once_with(session.profile.entry, d211_rom_echo=True)
        session.client.read_memory.assert_called_once_with(session.profile.mailbox, MAILBOX.size)

    def test_unaligned_range_preserves_neighbors_and_repeat_skips_writes(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "raw.bin"
            path.write_bytes(b"\xff\x19")
            session = SimulatedNor()
            plan = plan_flash(D125, path, offset=4095)
            events = []
            report = apply_plan(session, plan, uid="test", progress=lambda done, total: events.append((done, total)))
            self.assertEqual(events, [(0, 2), (1, 2), (2, 2)])
            self.assertEqual(report["changed_sectors"], 2)
            self.assertEqual(session.storage[4094:4098], b"\x5a\xff\x19\x5a")
            session.commands.clear()
            self.assertEqual(apply_plan(session, plan, uid="test")["changed_sectors"], 0)
            self.assertEqual(session.commands, [])
            with self.assertRaisesRegex(ProtocolError, "设备"):
                apply_plan(session, plan, uid="different")

    def test_cancel_during_erase_finishes_sector_before_stopping(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "raw.bin"
            path.write_bytes(b"\xff\x19")
            session = SimulatedNor()
            session.after_erase = session.cancel.set
            events = []
            with self.assertRaises(Cancelled):
                apply_plan(session, plan_flash(D125, path, offset=4095),
                           progress=lambda done, total: events.append((done, total)))
            self.assertEqual(events, [(0, 2), (1, 2)])
            self.assertEqual(session.storage[4094:4098], b"\x5a\xff\x5a\x5a")

    def test_firmware_hashes_match_profiles(self):
        for profile in PROFILES:
            self.assertEqual(hashlib.sha256(profile.service.read_bytes()).hexdigest(), profile.service_sha256)


class ResetTests(unittest.TestCase):
    def device(self, address):
        return SimpleNamespace(bus=2, port_numbers=(6,), address=address, idVendor=0x33c3, idProduct=0x6677)

    def session(self):
        session = NorSession("2:6")
        session.profile = PROFILES[1]
        session.info = {"chip_uid": "known", "security_flags": 0}
        session.client = Mock()
        session.client.transport.dev = self.device(10)
        session.load_service = Mock()
        session.write_service_ram = Mock()
        return session

    def test_reset_validates_this_device_before_loading_service(self):
        session = self.session()
        with self.assertRaisesRegex(ProtocolError, "所选复位目标"):
            session.reset(uid="other")
        session.load_service.assert_not_called()
        session.client.execute.assert_not_called()

    def test_reset_confirms_reenumerated_device_after_exec_disconnect(self):
        session = self.session()
        client = session.client
        client.execute.side_effect = HandoffUnconfirmed("disconnected")
        with (patch("aicmaster.get_backend"),
              patch("aicmaster.find_devices", return_value=[self.device(11)]),
              patch("aicmaster.UsbTransport"),
              patch("aicmaster.UpgradeClient") as open_client):
            open_client.return_value.hwinfo.return_value = (b"", {"chip_uid": "known", "boot_stage": 0,
                                                                  "build_date": session.profile.rom})
            result = session.reset(uid="known")
        self.assertEqual(result["result"], "reset_confirmed")
        self.assertEqual(result["usb_address_after"], 11)
        self.assertFalse(result["acknowledged"])
        client.transport.close.assert_called_once()
        session.write_service_ram.assert_called_once_with(
            session.profile.mailbox, MAILBOX.pack(MAGIC, RESET, 0, 0, 1, 0, 0, 0, RESET_ARM))

    def test_usb_disappearance_alone_does_not_confirm_reset(self):
        session = self.session()
        session.client.execute.side_effect = HandoffUnconfirmed("timed out", payload_accepted=True)
        with (patch("aicmaster.get_backend"),
              patch("aicmaster.find_devices", return_value=[]),
              patch("aicmaster.time.monotonic", side_effect=[0, 1, 5]),
              patch("aicmaster.time.sleep")):
            result = session.reset()
        self.assertEqual(result["result"], "reset_unconfirmed")
        self.assertTrue(result["exec_payload_accepted"])
        self.assertTrue(result["left_bootrom_usb"])


if __name__ == "__main__":
    unittest.main()
