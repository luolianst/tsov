"""P163: a low-integrity Release image can pass SF2 tests but crash Kontakt."""

import ctypes
import subprocess
import sys
from ctypes import wintypes
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
HOST = ROOT / "native/tsov-host/build/bin/Release/tsov-host.exe"
MEDIUM = 0x2000


def _integrity(process):
    """Read TokenIntegrityLevel from a process handle owned by this test."""
    api = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    token = wintypes.HANDLE()
    if not api.OpenProcessToken(wintypes.HANDLE(process), 0x0008, ctypes.byref(token)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        info = ctypes.create_string_buffer(256)
        size = wintypes.DWORD()
        if not api.GetTokenInformation(token, 25, info, len(info), ctypes.byref(size)):
            raise ctypes.WinError(ctypes.get_last_error())
        # TOKEN_MANDATORY_LABEL starts with SID_AND_ATTRIBUTES.Sid.
        sid = ctypes.c_void_p.from_buffer(info)
        api.GetSidSubAuthority.restype = ctypes.POINTER(wintypes.DWORD)
        return api.GetSidSubAuthority(sid, 0).contents.value
    finally:
        kernel.CloseHandle(token)


@pytest.mark.skipif(sys.platform != "win32" or not HOST.is_file(), reason="Windows Release only")
def test_desktop_release_host_runs_at_least_medium():
    if _integrity(-1) < MEDIUM:  # GetCurrentProcess pseudo-handle
        pytest.skip("Parent is already running at low integrity")
    with subprocess.Popen(
        [str(HOST), "--selftest", "--device", "null"], cwd=ROOT,
        creationflags=subprocess.CREATE_NO_WINDOW,
    ) as child:
        try:
            level = _integrity(int(child._handle))
            assert child.wait(timeout=30) == 0
        finally:
            if child.poll() is None:
                child.kill()
    assert level >= MEDIUM, "Rebuild directly in Release and check the image integrity label"
