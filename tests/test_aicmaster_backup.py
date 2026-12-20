"""Read-only backup integrity and failure behavior; no physical USB access."""
import hashlib
import json
import os
from pathlib import Path
import struct
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import aicmaster_backup as b


def sfdp(capacity):
    data=bytearray(256)
    data[:8]=b'SFDP\x06\x01\x00\xff'
    data[8:16]=bytes.fromhex('00060102300000ff')
    struct.pack_into('<I',data,0x34,capacity*8-1)
    return bytes(data)


class FakeSession(b.DeviceSession):
    def __init__(self, corrupt=False, stop_at=None):
        super().__init__()
        self.image=bytes(range(251))*17
        self.device={'size_bytes':len(self.image),'jedec_id':'c22017'}
        self.reads=0
        self.corrupt,self.stop_at=corrupt,stop_at

    def prepare(self):
        return {'hwinfo':{'chip_uid':'test-board'},'devices':[self.device]}

    def read_block(self,index,offset,size,address=None,poison=0xA5):
        self.check_cancel()
        self.reads+=1
        if self.stop_at == self.reads:
            self.cancel.set()
            self.check_cancel()
        data=self.image[offset:offset+size]
        if self.corrupt and self.reads>2+(len(self.image)+1023)//1024:
            data=bytes([data[0]^1])+data[1:]
        return data


class IntegrityTests(unittest.TestCase):
    def test_two_pass_backup_exact_length_and_hash(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'backup.bin';session=FakeSession()
            report=session.backup(0,path,verify='full')
            self.assertEqual(path.read_bytes(),session.image)
            self.assertEqual(report['sha256'],hashlib.sha256(session.image).hexdigest())
            self.assertEqual(report['verified_bytes'],len(session.image))
            self.assertEqual(report['result'],'full_readback_verified')
            self.assertFalse(Path(str(path)+'.partial').exists())
            self.assertFalse(json.loads(Path(str(path)+'.json').read_text())['flash_modified'])

    def test_corrupt_second_pass_never_publishes_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'backup.bin'
            with self.assertRaisesRegex(b.ProtocolError,'复读不一致'):
                FakeSession(corrupt=True).backup(0,path,verify='full')
            self.assertFalse(path.exists())
            self.assertTrue(Path(str(path)+'.partial').exists())
            self.assertEqual(json.loads(Path(str(path)+'.json').read_text(encoding='utf-8'))['result'],'failed')

    def test_existing_image_partial_or_manifest_is_preserved(self):
        for suffix in ('','.partial','.json'):
            with self.subTest(suffix=suffix), tempfile.TemporaryDirectory() as tmp:
                path=Path(tmp)/'backup.bin';existing=Path(str(path)+suffix)
                existing.write_bytes(b'prior backup')
                session=FakeSession()
                with self.assertRaises(b.ProtocolError):session.backup(0,path)
                self.assertEqual(existing.read_bytes(),b'prior backup')
                self.assertEqual(session.reads,0)

    def test_cancel_retains_partial_and_never_creates_final(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'backup.bin'
            with self.assertRaises(b.Cancelled):FakeSession(stop_at=4).backup(0,path)
            self.assertFalse(path.exists())
            self.assertEqual(Path(str(path)+'.partial').stat().st_size,1024)
            self.assertEqual(json.loads(Path(str(path)+'.json').read_text(encoding='utf-8'))['result'],'cancelled')

    def test_invalid_ranges_do_not_read_flash(self):
        for offset,length in [(-1,10),(0,0),(4000,1000),(0,999999)]:
            with self.subTest(offset=offset,length=length), tempfile.TemporaryDirectory() as tmp:
                session=FakeSession()
                with self.assertRaises(b.ProtocolError):session.backup(0,Path(tmp)/'x.bin',offset,length)
                self.assertEqual(session.reads,0)

    def test_partial_range_can_be_unaligned(self):
        with tempfile.TemporaryDirectory() as tmp:
            session=FakeSession();path=Path(tmp)/'slice.bin'
            events=[]
            report=session.backup(0,path,offset=7,length=1555,verify='samples',
                                  progress=lambda done,total: events.append((done,total)))
            self.assertEqual(path.read_bytes(),session.image[7:1562])
            self.assertEqual(report['result'],'sample_readback_verified')
            total=1555+report['verified_bytes']
            self.assertEqual(events[0],(0,total))
            self.assertEqual(events[-1],(total,total))
            self.assertTrue(all(done<total for done,total in events[:-1]))


class ProtocolGuards(unittest.TestCase):
    def test_jedec_sfdp_must_agree(self):
        self.assertEqual(b.nor_geometry(bytes.fromhex('c22017'),sfdp(8*1024*1024)),8*1024*1024)
        for table in (b'\0'*256,sfdp(4*1024*1024)):
            with self.assertRaises(b.ProtocolError):b.nor_geometry(bytes.fromhex('c22017'),table)
        with self.assertRaises(b.ProtocolError):b.nor_geometry(bytes.fromhex('ef4019'),sfdp(32*1024*1024))

    def test_flash_address_cannot_be_used_for_ram_write(self):
        session=b.DeviceSession();session.client=Mock()
        for address in (0,0x60000000,0x19010000,b.ENTRY-4):
            with self.assertRaises(b.ProtocolError):session.write_ram(address,b'1234')
        session.client.begin.assert_not_called()

    def test_write_erase_operations_never_reach_transport(self):
        session=b.DeviceSession();session.client=Mock()
        for op in (0,3,4,6,0x20,0xD8):
            with self.assertRaises(b.ProtocolError):session.call(op)
        session.client.execute.assert_not_called()

    def test_stale_completion_is_rejected(self):
        session=b.DeviceSession();session.client=Mock();session.write_ram=Mock()
        session.client.execute.return_value=b''
        session.client.read_memory.return_value=struct.pack('<8I',b.MAGIC,2,0,256,0,b.DONE,0,0x1720c2)
        with self.assertRaisesRegex(b.ProtocolError,'序列号'):session.call(2)

    def test_changed_flash_id_is_rejected(self):
        session=b.DeviceSession();session.client=Mock();session.write_ram=Mock()
        session.device={'jedec_id':'c22017'};session.client.execute.return_value=b''
        session.client.read_memory.return_value=struct.pack('<8I',b.MAGIC,2,0,256,1,1^b.DONE,0,0x1740ef)
        with self.assertRaisesRegex(b.ProtocolError,'ID'):session.call(2)

    def test_unqualified_rom_does_not_download_or_execute(self):
        session=b.DeviceSession();session.client=Mock();session.info={'boot_stage':0,'build_date':'other'}
        with self.assertRaises(b.ProtocolError):session.prepare()
        session.client.execute.assert_not_called();session.client.begin.assert_not_called()

    def test_service_binary_hash_is_pinned(self):
        self.assertEqual(b.digest_file(b.SERVICE_FILE),b.SERVICE_SHA256)


if __name__=='__main__':unittest.main()
