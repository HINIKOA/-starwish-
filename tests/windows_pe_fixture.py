"""Non-executable PE header data for Windows package layout tests."""

import struct


def pe_header_fixture():
    stub = bytearray(512)
    stub[:2] = b"MZ"
    struct.pack_into("<I", stub, 60, 64)
    struct.pack_into("<4sHHIIIHH", stub, 64, b"PE\0\0", 0x8664, 1, 0, 0, 0, 240, 0)
    struct.pack_into("<H", stub, 88, 0x20B)
    struct.pack_into("<I", stub, 88 + 60, len(stub))
    struct.pack_into("<I", stub, 88 + 108, 16)
    return stub
