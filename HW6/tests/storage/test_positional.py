import unittest
from unittest.mock import patch

from src.storage.positional import PositionalFile


class PositionalTests(unittest.TestCase):
    def handle(self):
        file = object.__new__(PositionalFile)
        file._fd, file._map, file.writable = 42, None, True
        return file

    def test_short_positional_reads_and_writes_are_completed(self):
        file = self.handle()
        data = b"abcdefgh"
        target = bytearray(len(data))
        def pread(fd, count, offset):
            return data[offset:offset + min(count, 2)]
        def pwrite(fd, block, offset):
            count = min(2, len(block))
            target[offset:offset + count] = block[:count]
            return count
        with patch("src.storage.positional.os.pread", pread, create=True):
            self.assertEqual(file.read(0, len(data)), data)
        with patch("src.storage.positional.os.pwrite", pwrite, create=True):
            file.write(0, data)
        self.assertEqual(target, data)

    def test_zero_length_write_progress_is_an_error(self):
        with patch("src.storage.positional.os.pwrite", return_value=0, create=True):
            with self.assertRaises(OSError):
                self.handle().write(0, b"abc")
