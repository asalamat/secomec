"""Windows pseudoconsole support for the dashboard terminal."""
import ctypes as c
import msvcrt
import os
import subprocess
import threading
from ctypes import wintypes as w


class Coord(c.Structure):
    _fields_ = [("x", c.c_short), ("y", c.c_short)]


class StartupInfo(c.Structure):
    _fields_ = (
        [("cb", w.DWORD)]
        + [(name, w.LPWSTR) for name in ("reserved", "desktop", "title")]
        + [(name, w.DWORD) for name in ("x", "y", "width", "height", "cols", "rows", "fill", "flags")]
        + [("show", w.WORD), ("reserved_size", w.WORD), ("reserved_data", c.c_void_p)]
        + [(name, w.HANDLE) for name in ("stdin", "stdout", "stderr")]
    )


class StartupInfoEx(c.Structure):
    _fields_ = [("info", StartupInfo), ("attributes", c.c_void_p)]


class ProcessInfo(c.Structure):
    _fields_ = [("process", w.HANDLE), ("thread", w.HANDLE), ("pid", w.DWORD), ("tid", w.DWORD)]


kernel = c.WinDLL("kernel32", use_last_error=True)
kernel.CreatePseudoConsole.argtypes = (Coord, w.HANDLE, w.HANDLE, w.DWORD, c.POINTER(w.HANDLE))
kernel.ResizePseudoConsole.argtypes = (w.HANDLE, Coord)
kernel.ClosePseudoConsole.argtypes = (w.HANDLE,)
kernel.ClosePseudoConsole.restype = None
kernel.InitializeProcThreadAttributeList.argtypes = (c.c_void_p, w.DWORD, w.DWORD, c.POINTER(c.c_size_t))
kernel.UpdateProcThreadAttribute.argtypes = (
    c.c_void_p, w.DWORD, c.c_size_t, c.c_void_p, c.c_size_t, c.c_void_p, c.c_void_p,
)
kernel.DeleteProcThreadAttributeList.argtypes = (c.c_void_p,)
kernel.DeleteProcThreadAttributeList.restype = None
kernel.CreateProcessW.argtypes = (
    w.LPCWSTR, w.LPWSTR, c.c_void_p, c.c_void_p, w.BOOL, w.DWORD, c.c_void_p,
    w.LPCWSTR, c.POINTER(StartupInfoEx), c.POINTER(ProcessInfo),
)
kernel.WaitForSingleObject.argtypes = (w.HANDLE, w.DWORD)
kernel.GetExitCodeProcess.argtypes = (w.HANDLE, c.POINTER(w.DWORD))
kernel.CloseHandle.argtypes = (w.HANDLE,)


def _spawn(console, argv, cwd, env):
    size = c.c_size_t()
    kernel.InitializeProcThreadAttributeList(None, 1, 0, c.byref(size))
    attributes = c.create_string_buffer(size.value)
    if not kernel.InitializeProcThreadAttributeList(attributes, 1, 0, c.byref(size)):
        raise c.WinError(c.get_last_error())
    try:
        pseudoconsole_attribute = 0x00020016
        if not kernel.UpdateProcThreadAttribute(attributes, 0, pseudoconsole_attribute,
                                                console, c.sizeof(console), None, None):
            raise c.WinError(c.get_last_error())
        startup = StartupInfoEx()
        startup.info.cb = c.sizeof(startup)
        # Null standard handles let the child use ConPTY even when the server's
        # own standard streams are redirected to log files.
        startup.info.flags = 0x00000100  # STARTF_USESTDHANDLES
        startup.attributes = c.cast(attributes, c.c_void_p)
        process = ProcessInfo()
        command = c.create_unicode_buffer(subprocess.list2cmdline(argv))
        block = c.create_unicode_buffer("\0".join(f"{k}={env[k]}" for k in sorted(env, key=str.upper)) + "\0")
        extended_startup_unicode_env = 0x00080000 | 0x00000400
        if not kernel.CreateProcessW(argv[0], command, None, None, False, extended_startup_unicode_env,
                                     block, str(cwd), c.byref(startup), c.byref(process)):
            raise c.WinError(c.get_last_error())
        kernel.CloseHandle(process.thread)
        return process
    finally:
        kernel.DeleteProcThreadAttributeList(attributes)


class WindowsTerminal:
    def __init__(self, argv, cwd, env, cols, rows):
        self._lock = threading.Lock()
        self._finished = threading.Event()
        self.exit_code = None
        input_read, self.input_fd = os.pipe()
        try:
            self.output_fd, output_write = os.pipe()
        except OSError:
            os.close(input_read)
            os.close(self.input_fd)
            raise
        self._console = w.HANDLE()
        try:
            result = kernel.CreatePseudoConsole(
                Coord(cols, rows), msvcrt.get_osfhandle(input_read),
                msvcrt.get_osfhandle(output_write), 0, c.byref(self._console),
            )
            if result < 0:
                raise OSError(f"CreatePseudoConsole failed (0x{result & 0xffffffff:08x})")
            self._process = _spawn(self._console, argv, cwd, env)
        except OSError:
            os.close(self.output_fd)
            os.close(self.input_fd)
            self.close()
            raise
        finally:
            os.close(input_read)
            os.close(output_write)
        self.pid = self._process.pid

    def start_waiter(self):
        threading.Thread(target=self._wait, daemon=True, name=f"conpty-wait-{self.pid}").start()

    def _wait(self):
        handle = self._process.process
        try:
            if kernel.WaitForSingleObject(handle, 0xffffffff) == 0:
                status = w.DWORD()
                if kernel.GetExitCodeProcess(handle, c.byref(status)):
                    self.exit_code = status.value
        finally:
            kernel.CloseHandle(handle)
            self.close()
            with self._lock:
                os.close(self.input_fd)
                self.input_fd = None
            self._finished.set()

    def finish_reading(self):
        os.close(self.output_fd)
        self._finished.wait()
        return self.exit_code

    def write(self, data):
        with self._lock:
            if self.input_fd is None or not self._console:
                raise BrokenPipeError("The Windows terminal has closed")
            fd = os.dup(self.input_fd)
        try:
            return os.write(fd, data)
        finally:
            os.close(fd)

    def resize(self, cols, rows):
        with self._lock:
            if self._console:
                kernel.ResizePseudoConsole(self._console, Coord(cols, rows))

    def close(self):
        with self._lock:
            console, self._console = self._console, None
        # The stream reader stays active while Windows emits its last frame.
        if console:
            kernel.ClosePseudoConsole(console)
