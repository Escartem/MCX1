from __future__ import annotations

import gzip
import struct

TAG_END, TAG_BYTE, TAG_SHORT, TAG_INT, TAG_LONG, TAG_FLOAT, TAG_DOUBLE = 0, 1, 2, 3, 4, 5, 6
TAG_BYTE_ARRAY, TAG_STRING, TAG_LIST, TAG_COMPOUND, TAG_INT_ARRAY, TAG_LONG_ARRAY = 7, 8, 9, 10, 11, 12
_SCALAR = {TAG_BYTE: ">b", TAG_SHORT: ">h", TAG_INT: ">i", TAG_LONG: ">q", TAG_FLOAT: ">f", TAG_DOUBLE: ">d"}


class NbtReader:
    def __init__(self, data, pos=0):
        self.d, self.p = data, pos

    def _take(self, n):
        if self.p + n > len(self.d):
            raise ValueError("NBT truncated")
        b = self.d[self.p:self.p + n]
        self.p += n
        return b

    def _str(self):
        (n,) = struct.unpack(">H", self._take(2))
        return self._take(n).decode("utf-8", "surrogateescape")

    def payload(self, t):
        if t in _SCALAR:
            fmt = _SCALAR[t]
            return struct.unpack(fmt, self._take(struct.calcsize(fmt)))[0]
        if t == TAG_BYTE_ARRAY:
            (n,) = struct.unpack(">i", self._take(4))
            return bytes(self._take(n))
        if t == TAG_STRING:
            return self._str()
        if t == TAG_LIST:
            et = self._take(1)[0]
            (n,) = struct.unpack(">i", self._take(4))
            return (et, [self.payload(et) for _ in range(max(n, 0))])
        if t == TAG_COMPOUND:
            out = {}
            while True:
                tt = self._take(1)[0]
                if tt == TAG_END:
                    return out
                name = self._str()
                out[name] = (tt, self.payload(tt))
        if t == TAG_INT_ARRAY:
            (n,) = struct.unpack(">i", self._take(4))
            return list(struct.unpack(f">{n}i", self._take(4 * n)))
        if t == TAG_LONG_ARRAY:
            (n,) = struct.unpack(">i", self._take(4))
            return list(struct.unpack(f">{n}q", self._take(8 * n)))
        raise ValueError(f"bad NBT tag type {t}")

    def named(self):
        t = self._take(1)[0]
        if t != TAG_COMPOUND:
            raise ValueError(f"root tag is type {t}, expected compound")
        name = self._str()
        return name, self.payload(t)


def nbt_read(data, pos=0):
    r = NbtReader(data, pos)
    _, root = r.named()
    return root, r.p


def _w_str(out, s):
    b = s.encode("utf-8", "surrogateescape")
    out += struct.pack(">H", len(b)) + b


def _w_payload(out, t, v):
    if t in _SCALAR:
        out += struct.pack(_SCALAR[t], v)
    elif t == TAG_BYTE_ARRAY:
        out += struct.pack(">i", len(v)) + bytes(v)
    elif t == TAG_STRING:
        _w_str(out, v)
    elif t == TAG_LIST:
        et, items = v
        if not items:
            et = TAG_END if et is None else et
        out += bytes([et]) + struct.pack(">i", len(items))
        for it in items:
            _w_payload(out, et, it)
    elif t == TAG_COMPOUND:
        for name, (tt, vv) in v.items():
            out.append(tt)
            _w_str(out, name)
            _w_payload(out, tt, vv)
        out.append(TAG_END)
    elif t == TAG_INT_ARRAY:
        out += struct.pack(f">i{len(v)}i", len(v), *v)
    elif t == TAG_LONG_ARRAY:
        out += struct.pack(f">i{len(v)}q", len(v), *v)
    else:
        raise ValueError(f"bad NBT tag type {t}")


def nbt_write(root, name=""):
    out = bytearray([TAG_COMPOUND])
    _w_str(out, name)
    _w_payload(out, TAG_COMPOUND, root)
    return bytes(out)


def tget(c, key, default=None):
    v = c.get(key)
    return default if v is None else v[1]


def gunzip_if_needed(data):
    return gzip.decompress(data) if data[:2] == b"\x1f\x8b" else data
