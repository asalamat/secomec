"""Extract text with the file format's registered Windows Search filter."""
import ctypes as c
from pathlib import Path
import sys
from uuid import UUID
from winreg import HKEY_CLASSES_ROOT, QueryValue
from ctypes import wintypes as w


class PropertySpec(c.Structure):
    _fields_ = [("kind", w.ULONG), ("property_or_name", c.c_void_p)]


class FullPropertySpec(c.Structure):
    _fields_ = [("property_set", c.c_byte * 16), ("property", PropertySpec)]


class Chunk(c.Structure):
    _fields_ = [
        ("id", w.ULONG), ("break_type", w.DWORD), ("flags", w.DWORD), ("locale", w.DWORD),
        ("attribute", FullPropertySpec), ("source", w.ULONG), ("start", w.ULONG), ("length", w.ULONG),
    ]


def _check(status, action):
    if status < 0:
        raise OSError(f"{action} failed (0x{status & 0xffffffff:08x})")


def _method(instance, slot, result, *args):
    vtable = c.cast(instance, c.POINTER(c.POINTER(c.c_void_p)))[0]
    return c.WINFUNCTYPE(result, c.c_void_p, *args)(vtable[slot])


def _release(instance):
    if instance.value:
        _method(instance, 2, w.ULONG)(instance)


def _guid(value):
    return (c.c_byte * 16).from_buffer_copy(UUID(value.strip("{}")).bytes_le)


def _registered_filter(ole, path):
    extension = Path(path).suffix.lower()
    iid = "{89BCB740-6119-101A-BCB7-00DD010655AF}"
    handler = QueryValue(HKEY_CLASSES_ROOT, extension + r"\PersistentHandler")
    clsid = QueryValue(HKEY_CLASSES_ROOT, rf"CLSID\{handler}\PersistentAddinsRegistered\{iid}")
    instance, stream = c.c_void_p(), c.c_void_p()
    ole.CoCreateInstance(c.byref(_guid(clsid)), None, 1, c.byref(_guid(iid)), c.byref(instance))
    query = _method(instance, 0, w.LONG, c.c_void_p, c.POINTER(c.c_void_p))
    access = 0x20  # STGM_READ | STGM_SHARE_DENY_WRITE
    try:
        for interface_id, kind in (
            ("b824b49d-22ac-4161-ac8a-9916e8fa3f7f", "stream"),  # IInitializeWithStream
            ("b7d14566-0509-4cce-a71f-0a554233bd9b", "file"),    # IInitializeWithFile
            ("0000010b-0000-0000-c000-000000000046", "persist"), # IPersistFile
        ):
            interface = c.c_void_p()
            if query(instance, c.byref(_guid(interface_id)), c.byref(interface)) < 0:
                continue
            try:
                if kind == "stream":
                    open_stream = c.OleDLL("shlwapi").SHCreateStreamOnFileEx
                    open_stream.argtypes = (w.LPCWSTR, w.DWORD, w.DWORD, w.BOOL, c.c_void_p, c.POINTER(c.c_void_p))
                    open_stream(path, access, 0, False, None, c.byref(stream))
                    init = _method(interface, 3, w.LONG, c.c_void_p, w.DWORD)
                    status = init(interface, stream, access)
                else:
                    slot = 5 if kind == "persist" else 3
                    init = _method(interface, slot, w.LONG, w.LPCWSTR, w.DWORD)
                    status = init(interface, path, access)
                _check(status, "Opening the document")
                return instance, stream
            finally:
                _release(interface)
        raise OSError("Windows could not open the file with its registered filter")
    except BaseException:
        _release(instance)
        _release(stream)
        raise


def extract(path, limit):
    ole = c.OleDLL("ole32")
    ole.CoInitializeEx(None, 0)
    stream = c.c_void_p()
    try:
        load = c.WinDLL("query").LoadIFilter
        load.argtypes = (w.LPCWSTR, c.c_void_p, c.POINTER(c.c_void_p))
        load.restype = w.LONG
        instance = c.c_void_p()
        status = load(path, None, c.byref(instance))
        if status < 0:
            instance, stream = _registered_filter(ole, path)
        if not instance.value:
            raise OSError("Windows did not provide a document filter")
        try:
            init = _method(instance, 3, w.LONG, w.ULONG, w.ULONG, c.c_void_p, c.POINTER(w.ULONG))
            chunk = _method(instance, 4, w.LONG, c.POINTER(Chunk))
            text = _method(instance, 5, w.LONG, c.POINTER(w.ULONG), w.LPWSTR)
            flags = w.ULONG()
            _check(init(instance, 0x0B, 0, None, c.byref(flags)), "Initializing the Windows document filter")
            return _read(instance, chunk, text, limit)
        finally:
            _release(instance)
            _release(stream)
    finally:
        ole.CoUninitialize()


def _read(instance, get_chunk, get_text, limit):
    info = Chunk()
    buffer = c.create_unicode_buffer(4096)
    parts = []
    total = 0
    while True:
        status = get_chunk(instance, c.byref(info))
        code = status & 0xffffffff
        if code == 0x80041700:  # FILTER_E_END_OF_CHUNKS
            return "".join(parts)
        if code in (0x80041707, 0x80041708):  # Unavailable embedded or linked object.
            continue
        _check(status, "Reading the next document chunk")
        if not info.flags & 1:  # CHUNK_TEXT
            continue
        if parts and info.break_type:
            parts.append("\n")
            total += 1
        while True:
            count = w.ULONG(len(buffer))
            status = get_text(instance, c.byref(count), buffer)
            code = status & 0xffffffff
            if code in (0x80041701, 0x80041705):  # No more text or no text.
                break
            _check(status, "Reading document text")
            if count.value > len(buffer):
                raise OSError("Windows returned an invalid document text length")
            if not count.value:
                break
            part = c.wstring_at(buffer, count.value).rstrip("\x00")
            total += len(part)
            if total > limit:
                raise ValueError(f"The extracted text is longer than {limit:,} characters")
            parts.append(part)
            if code == 0x00041709:  # FILTER_S_LAST_TEXT
                break


if __name__ == "__main__":
    try:
        result = extract(sys.argv[1], int(sys.argv[2]))
    except (OSError, ValueError) as exc:
        print(exc, file=sys.stderr)
        raise SystemExit(1) from None
    sys.stdout.buffer.write(result.encode("utf-8", errors="replace"))
