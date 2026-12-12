import subprocess
import sys
import threading

import pytest

CHILD = (
    "import subprocess, sys, time\n"
    "grandchild = subprocess.Popen(\n"
    "    [sys.executable, '-c', 'import time; time.sleep(120)'], stdout=subprocess.DEVNULL\n"
    ")\n"
    "print(grandchild.pid, flush=True)\n"
    "time.sleep(120)\n"
)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows job objects only")
def test_closing_the_tree_ends_the_child_and_every_descendant() -> None:
    import ctypes
    from ctypes import wintypes

    from app.reason.process_tree import WindowsProcessTree

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    child = subprocess.Popen(
        [sys.executable, "-c", CHILD],
        stdout=subprocess.PIPE,
        text=True,
        creationflags=0x00000004,  # CREATE_SUSPENDED, so nothing runs before the job owns it
    )
    tree = None
    watchdog = None
    grandchild = None
    try:
        tree = WindowsProcessTree(child.pid)
        # A child that never reports its grandchild has its whole job ended, so the read below
        # sees the pipe close instead of hanging the suite. The grandchild writes nowhere, so
        # it cannot hold that pipe open after the child is gone.
        watchdog = threading.Timer(30, tree.close)
        watchdog.start()
        tree.resume(child.pid)
        assert child.stdout is not None
        grandchild_pid = int(child.stdout.readline())
        # SYNCHRONIZE to wait on it, PROCESS_TERMINATE to end it if the test fails first.
        grandchild = kernel.OpenProcess(0x00100001, False, grandchild_pid)
        alive = child.poll() is None and kernel.WaitForSingleObject(grandchild, 0) != 0

        tree.close()

        child.wait(timeout=10)
        assert alive
        assert kernel.WaitForSingleObject(grandchild, 10_000) == 0
    finally:
        if watchdog is not None:
            watchdog.cancel()
        if tree is not None:
            tree.close()
        if child.poll() is None:
            child.kill()
            child.wait()
        if child.stdout is not None:
            child.stdout.close()
        if grandchild:
            if kernel.WaitForSingleObject(grandchild, 0) != 0:
                kernel.TerminateProcess(grandchild, 1)
            kernel.CloseHandle(grandchild)
