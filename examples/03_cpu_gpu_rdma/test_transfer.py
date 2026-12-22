"""用两块主机内存模拟 TE，检查地址方向、内容和完成通知。"""
import ctypes
import unittest
from unittest.mock import Mock

from main import INITIAL, UPDATED, transfer


class TransferTest(unittest.TestCase):
    def setUp(self):
        self.cpu = ctypes.create_string_buffer(257)
        self.gpu = ctypes.create_string_buffer(len(self.cpu))
        self.addr = ctypes.addressof(self.gpu)
        ctypes.memset(self.addr, INITIAL, len(self.gpu))
        self.ch = Mock()
        self.ch.receive.return_value = dict(session="target", addr=self.addr, size=len(self.gpu))
        self.engine = Mock()

        def read(session, local, remote, size):
            self.assertEqual(session, "target")
            ctypes.memmove(local, remote, size)
            return 0

        def write(session, local, remote, size):
            self.assertEqual(session, "target")
            ctypes.memmove(remote, local, size)
            return 0

        self.engine.transfer_sync_read.side_effect = read
        self.engine.transfer_sync_write.side_effect = write

    def test_read_then_write(self):
        transfer(self.engine, self.ch, self.cpu)
        self.assertEqual(self.gpu.raw, bytes([UPDATED]) * len(self.gpu))
        self.ch.send.assert_called_once_with(state="written")
        self.ch.expect.assert_called_once_with("verified")

    def test_size_mismatch(self):
        self.ch.receive.return_value["size"] -= 1
        with self.assertRaisesRegex(ValueError, "size"):
            transfer(self.engine, self.ch, self.cpu)
        self.engine.transfer_sync_read.assert_not_called()
        self.engine.transfer_sync_write.assert_not_called()

    def test_bad_read_stops_write(self):
        self.gpu[-1] = 0
        with self.assertRaisesRegex(ValueError, "READ"):
            transfer(self.engine, self.ch, self.cpu)
        self.engine.transfer_sync_write.assert_not_called()

    def test_failed_write_is_not_announced(self):
        self.engine.transfer_sync_write.side_effect = lambda *args: -1
        with self.assertRaisesRegex(RuntimeError, "WRITE"):
            transfer(self.engine, self.ch, self.cpu)
        self.ch.send.assert_not_called()


if __name__ == "__main__":
    unittest.main()
