from __future__ import annotations

import struct
import zlib

import numpy as np

from .nbt import TAG_COMPOUND, nbt_read, tget

DIM_PREFIX = {0: "", 1: "DIM-1", 2: "DIM1/"}  # LCE's own names, the nether really has no slash (probably a typo from the devs)
DIM_ENTITIES = {0: "entities.dat", 1: "DIM-1entities.dat", 2: "DIM1/entities.dat"}


def read_master(blob):
    if len(blob) < 8 or struct.unpack_from("<I", blob, 0)[0] != 0:
        raise ValueError("GAMEDATA is not in the compressed format (first u32 must be 0)")
    size = struct.unpack_from("<I", blob, 4)[0]
    data = zlib.decompress(blob[8:])
    if len(data) != size:
        raise ValueError(f"GAMEDATA size mismatch: header {size}, got {len(data)}")
    footer, count = struct.unpack_from("<II", data, 0)
    orig_ver, cur_ver = struct.unpack_from("<hh", data, 8)
    if footer + 144 * count > len(data):
        raise ValueError("GAMEDATA footer runs past end of data")
    files = {}
    for i in range(count):
        p = footer + 144 * i
        name = data[p:p + 128].decode("utf-16-le").split("\0", 1)[0]
        length, offset, mtime = struct.unpack_from("<IIq", data, p + 128)
        if offset + length > footer:
            raise ValueError(f"file {name!r} runs past the file table")
        files[name] = (data[offset:offset + length], mtime)
    return files, orig_ver, cur_ver



def region_id_to_name(region_id):
    # STO_SaveLoad.obj::CSaveGame::SaveSaveData
    dim = (region_id >> 16) & 0xFF
    if dim not in DIM_PREFIX:
        raise ValueError(f"unknown dimension {dim} in region id 0x{region_id:08x}")
    x = (region_id >> 8) & 0xFF
    z = region_id & 0xFF
    x = x - 256 if x >= 128 else x
    z = z - 256 if z >= 128 else z
    return f"{DIM_PREFIX[dim]}r.{x}.{z}.mcr"


def zero_rle_decode(blob):
    # u32 size, then 1..255 literal / 0,n / 0,0,hi,lo zero runs
    (size,) = struct.unpack_from("<I", blob, 0)
    out, i, n = bytearray(), 4, len(blob)
    try:
        while i < n:
            if blob[i]:
                j = blob.find(b"\x00", i)
                j = n if j == -1 else j
                out += blob[i:j]
                i = j
            elif blob[i + 1]:
                out += bytes(blob[i + 1])
                i += 2
            else:
                out += bytes(((blob[i + 2] << 8) | blob[i + 3]) + 256)
                i += 4
    except IndexError:
        raise ValueError("region blob truncated inside a zero run")
    if len(out) != size:
        raise ValueError(f"region size mismatch: header {size}, got {len(out)}")
    return bytes(out)


def ff_rle_decode(b):
    # chunk-level RLE
    # 255,n<3 -> n+1 x 255; 255,n>=3,v -> n+1 x v
    out = bytearray()
    i, n = 0, len(b)
    while i < n:
        j = b.find(b"\xff", i)
        if j == -1:
            out += b[i:]
            break
        out += b[i:j]
        count = b[j + 1] + 1
        if count <= 3:
            out += b"\xff" * count
            i = j + 2
        else:
            out += bytes((b[j + 2],)) * count
            i = j + 3
    return bytes(out)


def region_slots(region):
    if len(region) < 8192:
        return []
    offsets = struct.unpack_from("<1024I", region, 0)
    return [slot for slot, off in enumerate(offsets) if off]


def read_region_chunk(region, slot):
    (off,) = struct.unpack_from("<I", region, slot * 4)
    sector, count = off >> 8, off & 0xFF
    base = sector * 4096
    if base + 8 > len(region):
        raise ValueError(f"sector {sector} past end of region")
    comp_len, decomp_len = struct.unpack_from("<II", region, base)
    rle_flag = comp_len & 0x80000000
    comp_len &= 0x7FFFFFFF
    if comp_len + 8 > count * 4096:
        raise ValueError(f"chunk length {comp_len} larger than its {count} sectors")
    raw = zlib.decompress(region[base + 8:base + 8 + comp_len])
    payload = ff_rle_decode(raw) if rle_flag else raw
    if len(payload) != decomp_len:
        raise ValueError(f"decompressed {len(payload)} bytes, expected {decomp_len}")
    return payload


def region_dim(name):
    if name.startswith("DIM-1"):
        dim, rest = 1, name[5:]
    elif name.startswith("DIM1/"):
        dim, rest = 2, name[5:]
    elif name.startswith("DIM"):
        return None
    else:
        dim, rest = 0, name
    return None if "/" in rest or not rest.endswith(".mcr") else dim



# --- Chunk payloads ---

def _build_lce_perm():
    # CompressedTileStorage::getIndex: (block, tile) -> x<<11 | z<<7 | y   (y 0..127)
    b = np.arange(512).repeat(64)
    t = np.tile(np.arange(64), 512)
    idx = ((b & 0x180) << 6) | ((b & 0x060) << 4) | ((b & 0x01F) << 2)
    idx |= ((t & 0x30) << 7) | ((t & 0x0C) << 5) | (t & 0x03)
    return idx


LCE_PERM = _build_lce_perm()
AR64 = np.arange(64)


def decode_tile_storage(buf):
    # CompressedTileStorage -> uint8[128 y][16 z][16 x] block ids
    if len(buf) == 0:
        return np.zeros((128, 16, 16), np.uint8)
    if len(buf) < 1024:
        raise ValueError("tile storage shorter than its index")
    idx = np.frombuffer(buf, "<u2", 512).astype(np.int64)
    data = np.frombuffer(buf, np.uint8, len(buf) - 1024, 1024)
    data = np.concatenate([data, np.zeros(256, np.uint8)])
    vals = np.zeros((512, 64), np.uint8)
    typ = idx & 3
    off = (idx >> 1) & 0x7FFE

    zero_bit = (typ == 3) & ((idx & 4) != 0)
    vals[zero_bit] = ((idx[zero_bit] >> 8) & 0xFF)[:, None]

    eight_bit = (typ == 3) & ((idx & 4) == 0)
    if eight_bit.any():
        vals[eight_bit] = data[off[eight_bit][:, None] + AR64]

    for t, bpt in ((0, 1), (1, 2), (2, 4)):
        m = typ == t
        if not m.any():
            continue
        o = off[m]
        ntypes = 1 << bpt
        palette = data[o[:, None] + np.arange(ntypes)]
        packed = data[o[:, None] + ntypes + np.arange(64 * bpt // 8)]
        bits = np.unpackbits(packed, axis=1, bitorder="little").reshape(-1, 64, bpt)
        sel = (bits * (1 << np.arange(bpt, dtype=np.uint8))).sum(axis=2)
        vals[m] = np.take_along_axis(palette, sel.astype(np.int64), axis=1)

    flat = np.empty(32768, np.uint8)
    flat[LCE_PERM] = vals.ravel()
    return flat.reshape(16, 16, 128).transpose(2, 1, 0)  # [x][z][y] -> [y][z][x]


def decode_sparse(planes_and_data, fill15):
    # SparseDataStorage / SparseLightStorage -> uint8[128 y][16 z][16 x] nibbles
    planes = np.frombuffer(planes_and_data, np.uint8, 128)
    data = np.frombuffer(planes_and_data, np.uint8, len(planes_and_data) - 128, 128).reshape(-1, 128)
    out = np.zeros((128, 256), np.uint8)
    stored = planes < 128
    if stored.any():
        rows = data[np.minimum(planes[stored], max(len(data) - 1, 0))] if len(data) else np.zeros((stored.sum(), 128), np.uint8)
        nib = np.empty((rows.shape[0], 256), np.uint8)
        nib[:, 0::2] = rows & 15
        nib[:, 1::2] = rows >> 4
        out[stored] = nib
    if fill15:
        out[planes == 129] = 15
    # within a plane the index is x*16+z
    return out.reshape(128, 16, 16).transpose(0, 2, 1)


class LceChunk:
    __slots__ = ("version", "x", "z", "last_update", "inhabited", "blocks", "data", "sky", "block_light",
                 "heightmap", "populated", "biomes", "tile_entities", "tile_ticks", "entities",
                 "layout")


def _nbt_half_order(arr, nibble):
    # OldChunkStorage full arrays: two 128-high halves, each indexed x<<11 | z<<7 | y -> [y][z][x]
    a = np.frombuffer(arr, np.uint8)
    if nibble:
        n = np.empty(a.size * 2, np.uint8)
        n[0::2] = a & 15
        n[1::2] = a >> 4
        a = n
    if a.size != 65536:
        raise ValueError(f"array has {a.size} values, expected 65536")
    halves = a.reshape(2, 16, 16, 128).transpose(0, 3, 2, 1)  # [half][y][z][x]
    return np.ascontiguousarray(halves.reshape(256, 16, 16))


def parse_nbt_chunk(p):
    # Older 4J chunk format: the whole payload is an NBT compound {Level: {...}} (OldChunkStorage::save(tag))
    # Shows up as chunk version 2560 but is incorrect
    root, end = nbt_read(p)
    if end != len(p):
        raise ValueError(f"{len(p) - end} trailing bytes after NBT chunk")
    lv = tget(root, "Level")
    c = LceChunk()
    c.version = tget(lv, "version", 0)
    c.x, c.z = tget(lv, "xPos"), tget(lv, "zPos")
    c.last_update = tget(lv, "LastUpdate", 0)
    c.inhabited = tget(lv, "InhabitedTime", 0)
    c.blocks = _nbt_half_order(tget(lv, "Blocks"), False)
    c.data = _nbt_half_order(tget(lv, "Data"), True)
    c.sky = _nbt_half_order(tget(lv, "SkyLight"), True)
    c.block_light = _nbt_half_order(tget(lv, "BlockLight"), True)
    c.heightmap = tget(lv, "HeightMap", bytes(256))
    if "TerrainPopulatedFlags" in lv:
        c.populated = tget(lv, "TerrainPopulatedFlags")
    else:
        c.populated = 2046 if tget(lv, "TerrainPopulated", 0) else 0
    c.biomes = tget(lv, "Biomes", b"\xff" * 256)
    c.tile_entities = tget(lv, "TileEntities", (TAG_COMPOUND, []))
    c.tile_ticks = tget(lv, "TileTicks", (TAG_COMPOUND, []))
    c.entities = tget(lv, "Entities", (TAG_COMPOUND, []))[1]
    c.layout = f"NBT v{c.version}"
    return c


def parse_chunk(p):
    if p[:3] == b"\x0a\x00\x00":  # TAG_Compound with an empty name: NBT chunk, not the binary layout
        return parse_nbt_chunk(p)
    (version,) = struct.unpack_from(">h", p, 0)
    if version in (10, 11):
        layouts = (True,)
    elif version == 9:
        # NEEDS SAMPLES. Assume v9 lacks the InhabitedTime long that v10/v11 add, but try both
        # layouts and keep the one that parses exactly to the end of the payload.
        layouts = (False, True)
    else:
        raise ValueError(f"unsupported chunk version {version}")
    errors = []
    for has_inhabited in layouts:
        try:
            c = _parse_chunk_layout(p, has_inhabited)
        except Exception as e:
            errors.append(f"{'with' if has_inhabited else 'without'} InhabitedTime: {e}")
            continue
        c.layout = f"v{version}" + ("" if has_inhabited else " (no InhabitedTime)")
        return c
    raise ValueError(f"chunk version {version} did not parse ({'; '.join(errors)})")


def _parse_chunk_layout(p, has_inhabited):
    c = LceChunk()
    c.version, c.x, c.z, c.last_update = struct.unpack_from(">hiiq", p, 0)
    pos = 18
    c.inhabited = 0
    if has_inhabited:
        (c.inhabited,) = struct.unpack_from(">q", p, pos)
        pos += 8

    def tile():
        nonlocal pos
        (n,) = struct.unpack_from(">i", p, pos)
        pos += 4
        arr = decode_tile_storage(p[pos:pos + n])
        pos += n
        return arr

    def sparse(fill15):
        nonlocal pos
        (n,) = struct.unpack_from(">i", p, pos)
        pos += 4
        size = 128 + 128 * n
        arr = decode_sparse(p[pos:pos + size], fill15)
        pos += size
        return arr

    c.blocks = np.concatenate([tile(), tile()])
    c.data = np.concatenate([sparse(False), sparse(False)])
    c.sky = np.concatenate([sparse(True), sparse(True)])
    c.block_light = np.concatenate([sparse(False), sparse(False)])
    c.heightmap = p[pos:pos + 256]
    pos += 256
    (c.populated,) = struct.unpack_from(">h", p, pos)
    pos += 2
    c.biomes = p[pos:pos + 256]
    pos += 256
    tail, end = nbt_read(p, pos)
    if end != len(p):
        raise ValueError(f"{len(p) - end} trailing bytes after chunk NBT")
    c.tile_entities = tget(tail, "TileEntities", (TAG_COMPOUND, []))
    c.tile_ticks = tget(tail, "TileTicks", (TAG_COMPOUND, []))
    c.entities = []
    return c



def load_entities(blob):
    # entities.dat -> {(cx, cz): [entity compounds]}, as the console wrote them
    out = {}
    if not blob:
        return out
    (count,) = struct.unpack_from(">i", blob, 0)
    pos = 4
    for _ in range(count):
        (key,) = struct.unpack_from(">q", blob, pos)
        pos += 8
        tag, pos = nbt_read(blob, pos)
        cx = key >> 32
        cz = key & 0xFFFFFFFF
        cz = cz - (1 << 32) if cz >= 1 << 31 else cz
        out[(cx, cz)] = tget(tag, "Entities", (TAG_COMPOUND, []))[1]
    # anything after "count" entries is stale data
    return out
