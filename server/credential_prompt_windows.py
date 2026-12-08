"""Collect a credential in Windows UI and return only a DPAPI-protected blob."""
import ctypes as c
import json
import os
import sys
import threading
import time
from contextlib import contextmanager
from ctypes import wintypes as w


class Dialog(c.Structure):
    _fields_ = [("size", w.DWORD), ("parent", w.HWND), ("message", w.LPCWSTR),
                ("caption", w.LPCWSTR), ("banner", w.HBITMAP)]


class Blob(c.Structure):
    _fields_ = [("size", w.DWORD), ("data", c.c_void_p)]


def show_vault_window(user, done):
    callback_type = c.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
    user.EnumWindows.argtypes = (callback_type, w.LPARAM)
    user.GetWindowThreadProcessId.argtypes = (w.HWND, c.POINTER(w.DWORD))
    user.IsWindowVisible.argtypes = (w.HWND,)
    user.SetWindowPos.argtypes = (w.HWND, w.HWND, c.c_int, c.c_int, c.c_int, c.c_int, w.UINT)
    user.SetForegroundWindow.argtypes = (w.HWND,)
    process = os.getpid()
    window = None

    @callback_type
    def locate(hwnd, _):
        nonlocal window
        owner = w.DWORD()
        user.GetWindowThreadProcessId(hwnd, c.byref(owner))
        if owner.value == process and user.IsWindowVisible(hwnd):
            # This helper owns only the credential UI. Windows can supply
            # its own localized caption instead of the requested title.
            window = hwnd
            return False
        return True

    deadline = time.monotonic() + 5
    while not done.wait(0.1) and time.monotonic() < deadline:
        user.EnumWindows(locate, 0)
        if window:
            flags = 0x0001 | 0x0002  # Keep the native dialog's size and position.
            user.SetWindowPos(window, w.HWND(-1), 0, 0, 0, 0, flags)
            user.SetForegroundWindow(window)
            return


def encrypt(payload):
    crypt = c.WinDLL("crypt32", use_last_error=True).CryptProtectData
    crypt.argtypes = (c.POINTER(Blob), w.LPCWSTR, c.c_void_p, c.c_void_p, c.c_void_p,
                      w.DWORD, c.POINTER(Blob))
    crypt.restype = w.BOOL
    source = Blob(c.sizeof(payload), c.addressof(payload))
    output = Blob()
    if not crypt(c.byref(source), "SOCOMEC Vault", None, None, None, 1, c.byref(output)):
        raise c.WinError(c.get_last_error())
    try:
        return c.string_at(output.data, output.size)
    finally:
        free = c.WinDLL("kernel32").LocalFree
        free.argtypes = (c.c_void_p,)
        free.restype = c.c_void_p
        free(output.data)


def seal_credentials(username, password):
    payload = c.create_string_buffer(c.sizeof(username) + c.sizeof(password))
    c.memmove(payload, username, c.sizeof(username))
    c.memmove(c.addressof(payload) + c.sizeof(username), password, c.sizeof(password))
    try:
        return encrypt(payload)
    finally:
        c.memset(payload, 0, c.sizeof(payload))


@contextmanager
def open_credentials(encrypted):
    """Unseal the fixed-size Vault buffers for an approved local operation."""
    crypt = c.WinDLL("crypt32", use_last_error=True).CryptUnprotectData
    crypt.argtypes = (c.POINTER(Blob), c.c_void_p, c.c_void_p, c.c_void_p, c.c_void_p,
                      w.DWORD, c.POINTER(Blob))
    crypt.restype = w.BOOL
    free = c.WinDLL("kernel32").LocalFree
    free.argtypes = (c.c_void_p,)
    free.restype = c.c_void_p
    buffer = (c.c_char * len(encrypted)).from_buffer(encrypted)
    source = Blob(len(encrypted), c.addressof(buffer))
    output = Blob()
    if not crypt(c.byref(source), None, None, None, None, 1, c.byref(output)):
        raise c.WinError(c.get_last_error())
    try:
        user_type, password_type = c.c_wchar * 514, c.c_wchar * 257
        if output.size != c.sizeof(user_type) + c.sizeof(password_type):
            raise OSError("Invalid credential buffer size")
        username = user_type.from_address(output.data).value
        password = password_type.from_address(output.data + c.sizeof(user_type)).value
        if not username or not password:
            raise OSError("Incomplete credential")
    finally:
        c.memset(output.data, 0, output.size)
        free(output.data)
    yield username, password


def prompt(request):
    user = c.WinDLL("user32")
    user.GetForegroundWindow.restype = w.HWND
    parent = user.GetForegroundWindow()
    show = c.WinDLL("credui", use_last_error=True).CredUIPromptForCredentialsW
    show.argtypes = (c.POINTER(Dialog), w.LPCWSTR, c.c_void_p, w.DWORD,
                     w.LPWSTR, w.ULONG, w.LPWSTR, w.ULONG, c.POINTER(w.BOOL), w.DWORD)
    show.restype = w.DWORD
    message = f'Enter the credentials for {request["target"]}.\nActivity: {request["purpose"]}'
    dialog = Dialog(c.sizeof(Dialog), parent, message, "SOCOMEC Vault", None)
    username, password = c.create_unicode_buffer(514), c.create_unicode_buffer(257)
    save = w.BOOL(False)
    done = threading.Event()
    threading.Thread(target=show_vault_window, args=(user, done), daemon=True, name="show-vault-dialog").start()
    try:
        generic_prompt_without_saving = 0x00040000 | 0x00000080 | 0x00000002
        result = show(c.byref(dialog), "SOCOMEC Vault " + request["id"], None, 0,
                      username, len(username), password, len(password), c.byref(save), generic_prompt_without_saving)
        if result == 1223:  # ERROR_CANCELLED
            return None
        if result:
            raise c.WinError(result)
        # Copy fixed-size, mutable UTF-16 buffers so the password never becomes
        # a Python string or crosses into the web server process.
        return seal_credentials(username, password)
    finally:
        done.set()
        c.memset(username, 0, c.sizeof(username))
        c.memset(password, 0, c.sizeof(password))


if __name__ == "__main__":
    result = prompt(json.load(sys.stdin))
    if result is None:
        raise SystemExit(2)
    sys.stdout.buffer.write(result)
