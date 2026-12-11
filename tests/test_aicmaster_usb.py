"""USB wire protocol fixtures for AIC Master."""
import struct
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import aicmaster_usb as host


def hwinfo(stage):
    data = bytearray(108)
    data[:6] = b"HWINFO"
    data[8:22] = b"25-08-28 17:11"
    data[40] = stage
    return bytes(data)


def csw(tag, status=0):
    return host.CSW.pack(b"USBS", tag, bytes(4), status)


class FakeUsb:
    def __init__(self, replies):
        self.replies = list(replies)
        self.writes = []

    def write(self, endpoint, data, timeout):
        self.writes.append(bytes(data))
        return len(data)

    def read(self, endpoint, length, timeout):
        if not self.replies:
            raise AssertionError("unexpected USB read")
        return self.replies.pop(0)


def transport(replies):
    result = host.UsbTransport.__new__(host.UsbTransport)
    result.dev = FakeUsb(replies)
    result.ep_in, result.ep_out, result.timeout, result.tag = 0x81, 2, 100, 0
    result.journal = lambda *args, **kwargs: None
    return result


class WireTests(unittest.TestCase):
    def test_get_hwinfo_golden_capture(self):
        t = transport([csw(1), bytes.fromhex("55504752010100006c000000c2514752"),
                       csw(2), hwinfo(2), csw(3)])
        raw, result = host.UpgradeClient(t).hwinfo()
        self.assertEqual(result["boot_stage"], 2)
        self.assertEqual(result["build_date"], "25-08-28 17:11")
        self.assertEqual(t.dev.writes[0].hex(),
                         "55534243010000001000000000000101000000000000000000000000000000")
        self.assertEqual(t.dev.writes[1].hex(), "55504743010100000000000056514743")
        self.assertEqual(host.CBW.unpack(t.dev.writes[2])[3:5], (0x80, 0))
        self.assertEqual(raw, hwinfo(2))
        self.assertFalse(t.dev.replies)

    def test_csw_wrong_tag_is_rejected(self):
        with self.assertRaisesRegex(host.ProtocolError, "invalid CSW"):
            transport([csw(9)]).write_packet(bytes(16))

    def test_csw_failed_status_is_rejected(self):
        with self.assertRaisesRegex(host.ProtocolError, "invalid CSW"):
            transport([csw(1, 1)]).write_packet(bytes(16))

    def test_early_csw_is_reported_as_device_failure(self):
        with self.assertRaisesRegex(host.ProtocolError, "CSW before data.*status=1"):
            transport([csw(1, 1)]).read_packet(4096)

    def test_response_checksum_mismatch(self):
        packet = bytearray(host.header_bytes(b"UPGR", 0, 108))
        packet[-1] ^= 1
        with self.assertRaisesRegex(host.ProtocolError, "checksum"):
            host.parse_response(packet, 0)

    def test_response_wrong_command(self):
        with self.assertRaisesRegex(host.ProtocolError, "unexpected UPGR"):
            host.parse_response(host.header_bytes(b"UPGR", 1, 512), 0)

    def test_response_error_status_and_oversize(self):
        for response in [host.header_bytes(b"UPGR", 0, 0, 1),
                         host.header_bytes(b"UPGR", 0, host.MAX_RESPONSE + 1)]:
            with self.assertRaises(host.ProtocolError):
                host.parse_response(response, 0)

    def test_large_reply_is_split_into_512_byte_usb_packets(self):
        t = Mock()
        t.read_packet.side_effect = [host.header_bytes(b"UPGR", 3, 1100),
                                    b"a" * 512, b"b" * 512, b"c" * 76]
        result = host.UpgradeClient(t).finish(3)
        self.assertEqual(result, b"a" * 512 + b"b" * 512 + b"c" * 76)
        self.assertEqual([c.args[0] for c in t.read_packet.call_args_list], [16, 512, 512, 76])

    def test_d211_execute_echo_requires_exact_match_and_valid_csw(self):
        echo = bytes.fromhex("0020110001010400040000005a514b43")
        client = host.UpgradeClient(transport([csw(1), csw(2), echo, csw(3)]))
        self.assertEqual(client.execute(0x112000, d211_rom_echo=True), b"")

        for candidate, enabled, status, error in (
            (echo, False, csw(3), "unexpected UPGR"),
            (echo[:-1] + b"\x00", True, csw(3), "unexpected UPGR"),
            (echo, True, csw(4), "invalid CSW"),
        ):
            with self.subTest(enabled=enabled, status=status, candidate=candidate):
                client = host.UpgradeClient(transport([csw(1), csw(2), candidate, status]))
                with self.assertRaisesRegex(host.ProtocolError, error):
                    client.execute(0x112000, d211_rom_echo=enabled)

    def test_memory_commands_use_4k_windows(self):
        client = host.UpgradeClient(Mock())
        requests = []
        def command(cmd, payload):
            address, size = struct.unpack("<II", payload)
            requests.append((cmd, address, size))
            return bytes([0x5A]) * size
        client.command = command
        self.assertEqual(client.read_memory(0x103100, 8300), bytes([0x5A]) * 8300)
        self.assertEqual(requests, [(3, 0x103100, 4096), (3, 0x104100, 4096), (3, 0x105100, 108)])


class ExecuteTests(unittest.TestCase):
    def test_exec_header_failure_is_not_a_handoff(self):
        t = Mock()
        t.write_packet.side_effect = host.TransferError("CSW", OSError("pipe"))
        with self.assertRaises(host.TransferError):
            host.UpgradeClient(t).execute(0x103100)

    def test_exec_disconnect_after_address_is_unconfirmed(self):
        t = Mock()
        t.write_packet.side_effect = [None, host.TransferError("CSW", OSError("pipe"))]
        with self.assertRaises(host.HandoffUnconfirmed):
            host.UpgradeClient(t).execute(0x103100)

    def test_exec_address_cbw_failure_is_an_error(self):
        t = Mock()
        t.write_packet.side_effect = [None, host.TransferError("CBW", OSError("pipe"))]
        with self.assertRaises(host.TransferError):
            host.UpgradeClient(t).execute(0x103100)
