"""Unbuffered copy (CopyFileExW + COPY_FILE_NO_BUFFERING): the destination's pages are not left in the OS cache."""
import ctypes
import sys
k32 = ctypes.windll.kernel32
k32.CopyFileExW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32]
k32.CopyFileExW.restype = ctypes.c_int
if not k32.CopyFileExW(sys.argv[1], sys.argv[2], None, None, None, 0x1000):
    raise ctypes.WinError()
