from __future__ import annotations

import gzip
import io
import struct
import time
import zlib

import numpy as np

from .fixups import JAVA_DATA_VERSION, fix_items, fix_tile_entity, fix_uuid_fields
from .nbt import (TAG_BYTE, TAG_BYTE_ARRAY, TAG_COMPOUND, TAG_DOUBLE, TAG_INT, TAG_INT_ARRAY, TAG_LIST, TAG_LONG,
                  TAG_STRING, gunzip_if_needed, nbt_read, nbt_write, tget)

JAVA_ANVIL_VERSION = 19133
JAVA_VERSION_NAME = "1.12.2"
JAVA_ICON_SIZE = 64
JAVA_DIM_DIR = {0: "", 1: "DIM-1", 2: "DIM1"}


def _nibbles(a):
    flat = a.reshape(-1)
    return (flat[0::2] | (flat[1::2] << 4)).astype(np.uint8).tobytes()


def build_java_chunk(c, entities):
    sections = []
    for sy in range(16):
        ys = slice(sy * 16, sy * 16 + 16)
        blk = c.blocks[ys]
        if not blk.any():
            continue
        sections.append({
            "Y": (TAG_BYTE, sy),
            "Blocks": (TAG_BYTE_ARRAY, blk.tobytes()),
            "Data": (TAG_BYTE_ARRAY, _nibbles(c.data[ys])),
            "BlockLight": (TAG_BYTE_ARRAY, _nibbles(c.block_light[ys])),
            "SkyLight": (TAG_BYTE_ARRAY, _nibbles(c.sky[ys])),
        })
    # height map (Java index z*16+x): first air block above the top non-air block
    solid = c.blocks != 0
    top = np.where(solid.any(axis=0), 256 - np.argmax(solid[::-1], axis=0), 0)
    for te in c.tile_entities[1]:
        fix_tile_entity(te)
    level = {
        "xPos": (TAG_INT, c.x),
        "zPos": (TAG_INT, c.z),
        "LastUpdate": (TAG_LONG, c.last_update),
        "InhabitedTime": (TAG_LONG, c.inhabited),
        "TerrainPopulated": (TAG_BYTE, 1 if c.populated & 2 else 0),
        "LightPopulated": (TAG_BYTE, 1),
        "V": (TAG_BYTE, 1),
        "Biomes": (TAG_BYTE_ARRAY, bytes(c.biomes)),
        "HeightMap": (TAG_INT_ARRAY, [int(v) for v in top.reshape(-1)]),
        "Sections": (TAG_LIST, (TAG_COMPOUND, sections)),
        "Entities": (TAG_LIST, (TAG_COMPOUND, entities)),
        "TileEntities": (TAG_LIST, (TAG_COMPOUND, c.tile_entities[1])),
    }
    if c.tile_ticks[1]:
        level["TileTicks"] = (TAG_LIST, (TAG_COMPOUND, c.tile_ticks[1]))
    fix_items(level["Entities"][1], TAG_LIST)
    fix_items(level["TileEntities"][1], TAG_LIST)
    return nbt_write({"DataVersion": (TAG_INT, JAVA_DATA_VERSION), "Level": (TAG_COMPOUND, level)})


class JavaRegionWriter:
    def __init__(self):
        self.regions = {}  # (rx, rz) -> {slot: (zlib bytes, timestamp)}

    def add(self, cx, cz, nbt_bytes, ts):
        comp = zlib.compress(nbt_bytes)
        self.regions.setdefault((cx >> 5, cz >> 5), {})[(cx & 31) + (cz & 31) * 32] = (comp, ts)

    def write(self, folder, check=lambda: None):
        folder.mkdir(parents=True, exist_ok=True)
        too_big = 0
        for (rx, rz), chunks in self.regions.items():
            check()
            header = bytearray(8192)
            body = bytearray()
            next_sector = 2
            for slot in sorted(chunks):
                comp, ts = chunks[slot]
                blob = struct.pack(">IB", len(comp) + 1, 2) + comp
                sectors = (len(blob) + 4095) // 4096
                if sectors > 255:
                    too_big += 1
                    continue
                blob += bytes(sectors * 4096 - len(blob))
                struct.pack_into(">I", header, slot * 4, (next_sector << 8) | sectors)
                struct.pack_into(">I", header, 4096 + slot * 4, ts)
                body += blob
                next_sector += sectors
            (folder / f"r.{rx}.{rz}.mca").write_bytes(bytes(header) + bytes(body))
        return too_big


def make_icon(thumb):
    # reuse the cloud thumb for the java world icon
    try:
        from PIL import Image
        with Image.open(io.BytesIO(thumb)) as im:
            if im.format == "PNG" and im.size == (JAVA_ICON_SIZE, JAVA_ICON_SIZE):
                return bytes(thumb)
            im = im.convert("RGBA").resize((JAVA_ICON_SIZE, JAVA_ICON_SIZE), Image.LANCZOS)
            out = io.BytesIO()
            im.save(out, "PNG")
            return out.getvalue()
    except Exception:
        return None



# extra Java keys console's worlds lack
_JAVA_GAMERULES = {
    "announceAdvancements": "true", "commandBlockOutput": "true", "disableElytraMovementCheck": "false",
    "doDaylightCycle": "true", "doEntityDrops": "true", "doFireTick": "true", "doLimitedCrafting": "false",
    "doMobLoot": "true", "doMobSpawning": "true", "doTileDrops": "true", "doWeatherCycle": "true",
    "gameLoopFunction": "-", "keepInventory": "false", "logAdminCommands": "true",
    "maxCommandChainLength": "65536", "maxEntityCramming": "24", "mobGriefing": "true",
    "naturalRegeneration": "true", "randomTickSpeed": "3", "reducedDebugInfo": "false",
    "sendCommandFeedback": "true", "showDeathMessages": "true", "spawnRadius": "10",
    "spectatorsGenerateChunks": "true",
}
_JAVA_LEVEL_DEFAULTS = {
    "BorderCenterX": (TAG_DOUBLE, 0.0), "BorderCenterZ": (TAG_DOUBLE, 0.0),
    "BorderDamagePerBlock": (TAG_DOUBLE, 0.2), "BorderSafeZone": (TAG_DOUBLE, 5.0),
    "BorderSize": (TAG_DOUBLE, 60000000.0), "BorderSizeLerpTarget": (TAG_DOUBLE, 60000000.0),
    "BorderSizeLerpTime": (TAG_LONG, 0), "BorderWarningBlocks": (TAG_DOUBLE, 5.0),
    "BorderWarningTime": (TAG_DOUBLE, 15.0), "generatorOptions": (TAG_STRING, ""),
}


def convert_level_dat(raw, host_player, level_name=None, last_played=None):
    root, _ = nbt_read(gunzip_if_needed(raw))
    data = tget(root, "Data")
    if level_name:
        # fix world name
        data["LevelName"] = (TAG_STRING, level_name)
    data["version"] = (TAG_INT, JAVA_ANVIL_VERSION)
    data["DataVersion"] = (TAG_INT, JAVA_DATA_VERSION)
    # fix version
    data["Version"] = (TAG_COMPOUND, {"Id": (TAG_INT, JAVA_DATA_VERSION),
                                      "Name": (TAG_STRING, JAVA_VERSION_NAME),
                                      "Snapshot": (TAG_BYTE, 0)})
    data["LastPlayed"] = (TAG_LONG, int(last_played if last_played is not None else time.time() * 1000))
    for key, value in _JAVA_LEVEL_DEFAULTS.items():
        data.setdefault(key, value)
    rules = tget(data, "GameRules")
    if not isinstance(rules, dict):
        rules = {}
        data["GameRules"] = (TAG_COMPOUND, rules)
    for key, value in _JAVA_GAMERULES.items():
        rules.setdefault(key, (TAG_STRING, value))
    if tget(data, "generatorName") == "flat" or data.get("generatorOptions", (TAG_STRING,))[0] != TAG_STRING:
        # LCE keeps flat options as a byte array
        data["generatorOptions"] = (TAG_STRING, "")
    dims = tget(data, "DimensionData")
    if dims is not None:
        fixed = {}
        for name, (t, v) in dims.items():
            key = {"The End": "1", "Nether": "-1", "Overworld": "0"}.get(name, name)
            fight = tget(v, "DragonFight") if t == TAG_COMPOUND else None
            if fight is not None:
                fix_uuid_fields(fight)
            fixed[key] = (t, v)
        data["DimensionData"] = (TAG_COMPOUND, fixed)
    if host_player is not None:
        data["Player"] = (TAG_COMPOUND, host_player)
    return gzip.compress(nbt_write(root))
