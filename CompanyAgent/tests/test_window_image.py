"""内存中验证单窗口 PNG 的像素方向、64 位句柄和资源释放，不接触本机桌面。"""
import ctypes
import io
import struct
import unittest
from types import SimpleNamespace as NS
from unittest.mock import patch, Mock

from PIL import Image


class WindowImages(unittest.TestCase):
    def setUp(self):
        from agent.native.win32 import Windows
        self.win = Windows.__new__(Windows)
        self.dc = (1 << 36) + 456
        self.canvas = ctypes.create_string_buffer(bytes.fromhex("0000ff00 00ff0000 ff000000 00000000"))
        self.win.gui = NS(GetWindowRect=lambda h: (-100, 40, -98, 42),
                          GetWindowDC=Mock(return_value=self.dc), ReleaseDC=Mock())
        self.win.user = NS(PrintWindow=Mock(return_value=1))
        self.api = NS(CreateCompatibleDC=Mock(return_value=self.dc + 1),
                      CreateDIBSection=Mock(side_effect=self.bitmap), DeleteDC=Mock(),
                      SelectObject=Mock(return_value=333), DeleteObject=Mock(), GdiFlush=Mock(return_value=1))
        p = patch.object(ctypes, "WinDLL", return_value=self.api, create=True)
        p.start()
        self.addCleanup(p.stop)

    def bitmap(self, source, header, usage, address, section, offset):
        self.assertEqual(source, self.dc)
        self.assertEqual(struct.unpack("<IiiHH", ctypes.string_at(header, 16)), (40, 2, -2, 1, 32))
        ctypes.cast(address, ctypes.POINTER(ctypes.c_void_p))[0] = ctypes.addressof(self.canvas)
        return 444

    def test_prints_a_single_window_top_down_without_screen_copy(self):
        img = Image.open(io.BytesIO(self.win.image(17)))
        self.assertEqual(img.size, (2, 2))
        self.assertEqual(img.getpixel((0, 0)), (255, 0, 0))
        self.assertEqual(img.getpixel((0, 1)), (0, 0, 255))
        self.win.gui.GetWindowDC.assert_called_once_with(17)
        self.assertEqual(self.win.user.PrintWindow.call_count, 1)
        self.released()

    def released(self):
        self.assertEqual([c.args[-1] for c in self.api.SelectObject.call_args_list], [444, 333])
        self.api.DeleteObject.assert_called_once_with(444)
        self.api.DeleteDC.assert_called_once_with(self.dc + 1)
        self.win.gui.ReleaseDC.assert_called_once_with(17, self.dc)

    def test_unsupported_window_frees_resources_and_returns_no_image(self):
        self.win.user.PrintWindow.return_value = 0
        self.assertIsNone(self.win.image(17))
        self.released()

    def test_oversized_window_does_not_allocate_or_capture(self):
        self.win.gui.GetWindowRect = lambda h: (0, 0, 8000, 8000)
        self.assertIsNone(self.win.image(17))
        self.assertFalse(self.win.gui.GetWindowDC.called)
