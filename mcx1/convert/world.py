from __future__ import annotations

import argparse
import gzip
import os
import re
import shutil
import struct
import sys
import time
import uuid as uuid_mod
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .fixups import fix_entity, fix_player, merge_chunk_entities, stats, uuid_string
from .java import JAVA_DIM_DIR, JavaRegionWriter, build_java_chunk, convert_level_dat, make_icon
from .lce import (DIM_ENTITIES, load_entities, parse_chunk, read_master, read_region_chunk, region_dim,
                  region_id_to_name, region_slots, zero_rle_decode)
from .nbt import TAG_SHORT, gunzip_if_needed, nbt_read, nbt_write, tget

# Bump if changes are made
# v1    first version
# v2    chunk version 9 support, fix the "Glowing" flags
# v3    fix world icon, level "Version" compound, and stamped DataVersion 1343
# v4    fix LastPlayed value
# v5    chunk version 2560 support
# v6    fix pet ownership loss
CONVERTER_VERSION = 6


DIM_LABELS = {0: "Overworld", 1: "Nether", 2: "End"}
STRUCTURE_RENAMES = {"StrongHold.dat": "Stronghold.dat"}
LCE_ONLY_DATA = {"largeMapDataMappings.dat"}
MAX_ERRORS_KEPT = 200


class ConversionCancelled(Exception):
    pass


class FolderAtoms:
    def __init__(self, folder):
        self.folder = Path(folder)

    def names(self):
        return [p.name for p in self.folder.iterdir() if p.is_file()]

    def size(self, name):
        return (self.folder / name).stat().st_size

    def read(self, name):
        return (self.folder / name).read_bytes()

    def __str__(self):
        return str(self.folder)


def open_atoms(src):
    if hasattr(src, "read") and hasattr(src, "names"):
        return src, lambda: None
    path = Path(src)
    if path.is_file():
        from ..storage.mcxw import PackReader  # only needed for packs
        reader = PackReader(path)
        return reader, reader.close
    return FolderAtoms(path), lambda: None


@dataclass
class ConversionResult:
    output: Path
    level_name: str = ""
    save_version: str = ""
    chunks: int = 0
    java_regions: int = 0
    unreadable_chunks: int = 0
    unreadable_regions: int = 0
    oversized_chunks: int = 0
    orphan_entities: int = 0
    players: list = field(default_factory=list)  # [{"xuid", "uuid", "host"}]
    fixups: dict = field(default_factory=dict)
    chunk_versions: dict = field(default_factory=dict)  # {"v10": n, "v9 (no InhabitedTime)": n, ...}
    errors: list = field(default_factory=list)
    seconds: float = 0.0

    def summary(self) -> str:
        fx = self.fixups
        return (f"{self.chunks} chunks, {self.unreadable_chunks} unreadable, "
                f"{self.unreadable_regions} unreadable regions, {self.oversized_chunks} over 1 MB skipped, "
                f"{self.orphan_entities} entities without a chunk, "
                f"{fx.get('renamed_entity', 0)} entity / {fx.get('renamed_tile', 0)} tile ids renamed, "
                f"{fx.get('unknown_attribute', 0)} unknown attributes dropped, "
                f"{fx.get('item_damage_reset', 0)} item damage values reset, "
                f"{fx.get('glowing_removed', 0)} Glowing flags removed, "
                f"{fx.get('owner_mapped', 0)} pet owners mapped, {fx.get('sitting_cleared', 0)} ownerless pets unsat, "
                f"{self.seconds:.1f}s; "
                f"chunk versions: {', '.join(f'{k}: {n}' for k, n in self.chunk_versions.items()) or 'none'}"
                + (f"; {fx['chunk_entities']} entities taken from inside chunks" if fx.get("chunk_entities") else ""))

    def to_json(self) -> dict:
        return {
            "level_name": self.level_name, "save_version": self.save_version, "chunks": self.chunks,
            "java_regions": self.java_regions, "unreadable_chunks": self.unreadable_chunks,
            "unreadable_regions": self.unreadable_regions, "oversized_chunks": self.oversized_chunks,
            "orphan_entities": self.orphan_entities, "players": self.players, "fixups": self.fixups,
            "chunk_versions": self.chunk_versions,
            "errors": self.errors, "seconds": round(self.seconds, 1),
        }


def convert_world(src, dst, on_progress: Callable[[float, str], None] = lambda f, t: None,
                  is_cancelled: Callable[[], bool] = lambda: False, host: str | None = None,
                  level_name: str | None = None,
                  log: Callable[[str], None] = lambda m: None,
                  last_played: int | None = None,
                  player_uuids: dict[str, uuid_mod.UUID] | None = None) -> ConversionResult:
    # player_uuids: XUID -> Java account UUID, for the player's data and pets; others get a derived one
    dst = Path(dst)
    atoms, close = open_atoms(src)
    partial = dst.with_name(dst.name + ".partial")
    shutil.rmtree(partial, ignore_errors=True)
    partial.mkdir(parents=True)
    try:
        result = _convert(atoms, partial, on_progress, is_cancelled, host, log, level_name, last_played,
                          player_uuids)
    except BaseException:
        shutil.rmtree(partial, ignore_errors=True)
        raise
    finally:
        close()
    backup = dst.with_name(dst.name + ".old")
    shutil.rmtree(backup, ignore_errors=True)
    if dst.exists():
        os.replace(dst, backup)
    os.replace(partial, dst)
    shutil.rmtree(backup, ignore_errors=True)
    result.output = dst
    on_progress(1.0, "Done")
    return result


def _convert(src, dst, on_progress, is_cancelled, host, log, level_name=None, last_played=None,
             player_uuids=None):
    t0 = time.time()
    stats.reset()
    stats.xuid_uuids = dict(player_uuids or {})  # before any entity or player is fixed
    result = ConversionResult(output=dst)

    def check():
        if is_cancelled():
            raise ConversionCancelled()

    def problem(msg):
        log("  ! " + msg)
        if len(result.errors) < MAX_ERRORS_KEPT:
            result.errors.append(msg)

    # --- master file ---
    on_progress(0.0, "Reading GAMEDATA")
    names = set(src.names())
    if "GAMEDATA" not in names:
        raise ValueError(f"no GAMEDATA in {src}: this does not look like a Minecraft world")
    files, orig_ver, cur_ver = read_master(src.read("GAMEDATA"))
    if "level.dat" not in files:
        raise ValueError("GAMEDATA has no level.dat")
    result.save_version = f"{orig_ver}/{cur_ver}"
    try:
        lvl, _ = nbt_read(gunzip_if_needed(files["level.dat"][0]))
        result.level_name = tget(tget(lvl, "Data", {}), "LevelName", "") or ""
    except (ValueError, struct.error, OSError):
        pass
    log(f"GAMEDATA: {len(files)} files, save version {orig_ver}/{cur_ver}")

    # --- region sources: decoded lazily, one at a time ---
    # also handles ConsoleSaveFileSplit::createFile's backwards-compatibility rule
    sources = {n: (len(d), lambda d=d: d) for n, (d, _) in files.items() if n.endswith(".mcr")}
    for atom in sorted(names):
        m = re.fullmatch(r"GAMEDATA_([0-9a-fA-F]{8})", atom)
        if not m:
            continue
        try:
            name = region_id_to_name(int(m.group(1), 16))
        except ValueError as e:
            result.unreadable_regions += 1
            problem(f"{atom}: {e}")
            continue
        if name not in sources:
            sources[name] = (src.size(atom), lambda a=atom: zero_rle_decode(src.read(a)))
    by_dim = {dim: sorted(n for n in sources if region_dim(n) == dim) for dim in (0, 1, 2)}
    region_count = sum(len(v) for v in by_dim.values())
    total_weight = max(1, sum(sources[n][0] for v in by_dim.values() for n in v))
    log(f"regions: {region_count}")

    def report(weight_done, text):
        on_progress(0.02 + 0.93 * min(weight_done / total_weight, 1.0), text)

    done_weight = 0
    region_index = 0
    now = int(time.time())
    for dim in (0, 1, 2):
        label = DIM_LABELS[dim]
        try:
            entities = load_entities(files.get(DIM_ENTITIES[dim], (b"", 0))[0])
            for ents in entities.values():
                for e in ents:
                    fix_entity(e)
        except (ValueError, struct.error, UnicodeDecodeError) as e:
            entities = {}
            problem(f"{label} entities.dat unreadable, entities dropped: {e}")
        writer = JavaRegionWriter()
        seen = set()
        for name in by_dim[dim]:
            check()
            region_index += 1
            weight, load = sources[name]
            report(done_weight, f"{label} · region {region_index}/{region_count} · {result.chunks + len(seen):,} chunks")
            try:
                region = load()
            except (ValueError, zlib.error, struct.error, OSError) as e:
                result.unreadable_regions += 1
                problem(f"{name}: {e}")
                done_weight += weight
                continue
            slots = region_slots(region)
            for i, slot in enumerate(slots):
                if i % 32 == 0:
                    check()
                    report(done_weight + weight * i / len(slots),
                           f"{label} · region {region_index}/{region_count} · {result.chunks + len(seen):,} chunks")
                try:
                    c = parse_chunk(read_region_chunk(region, slot))
                    stats.count_version(c.layout)
                except Exception as e:
                    result.unreadable_chunks += 1
                    problem(f"{name} slot {slot}: {e}")
                    continue
                if (c.x, c.z) in seen:
                    continue
                try:
                    ents = merge_chunk_entities(c.entities, entities.get((c.x, c.z), []))
                    writer.add(c.x, c.z, build_java_chunk(c, ents), now)
                except Exception as e:
                    result.unreadable_chunks += 1
                    problem(f"{name} chunk {c.x},{c.z}: {e}")
                    continue
                seen.add((c.x, c.z))
            done_weight += weight
            del region
        result.orphan_entities += sum(len(v) for k, v in entities.items() if k not in seen)
        if writer.regions:
            report(done_weight, f"{label} · writing {len(writer.regions)} region files")
            out_dir = dst / JAVA_DIM_DIR[dim] / "region"
            skipped = writer.write(out_dir, check)
            result.oversized_chunks += skipped
            result.java_regions += len(writer.regions)
            if skipped:
                problem(f"{label}: {skipped} chunks over 1 MB skipped")
            log(f"dim {dim}: {len(seen)} chunks -> {len(writer.regions)} Java regions")
        result.chunks += len(seen)
        del writer

    # --- players ---
    check()
    on_progress(0.96, "Players")
    players = {}
    for name, (d, mtime) in files.items():
        m = re.fullmatch(r"players/(.+)\.dat", name)
        if not m:
            continue
        try:
            tag, _ = nbt_read(gunzip_if_needed(d))
            fix_player(tag, m.group(1))
        except Exception as e:
            problem(f"player {m.group(1)} unreadable: {e}")
            continue
        players[m.group(1)] = (tag, mtime)
    host_xuid = host or (max(players, key=lambda k: players[k][1]) if players else None)
    if host_xuid and host_xuid not in players:
        raise ValueError(f"host {host_xuid}: no such player (have {', '.join(players) or 'none'})")
    (dst / "playerdata").mkdir(exist_ok=True)
    for xuid, (tag, _) in players.items():
        uuid = uuid_string(tag)
        if uuid is None:
            continue
        (dst / "playerdata" / f"{uuid}.dat").write_bytes(gzip.compress(nbt_write(tag)))
        result.players.append({"xuid": xuid, "uuid": uuid, "host": xuid == host_xuid})
        log(f"player {xuid} -> playerdata/{uuid}.dat" + ("  (host, also in level.dat)" if xuid == host_xuid else ""))

    # --- level.dat ---
    on_progress(0.98, "level.dat and map data")
    host_player = players[host_xuid][0] if host_xuid else None
    (dst / "level.dat").write_bytes(convert_level_dat(files["level.dat"][0], host_player, level_name, last_played))
    if level_name:
        result.level_name = level_name

    # --- world thumbnail ---
    thumb_name = next((n for n in src.names() if n.upper() == "THUMB"), None)
    icon = make_icon(src.read(thumb_name)) if thumb_name else None
    if icon is not None:
        (dst / "icon.png").write_bytes(icon)
    elif thumb_name:
        problem("THUMB is not a readable image: no icon.png")

    # --- data ---
    (dst / "data").mkdir(exist_ok=True)
    max_map = -1
    for name, (d, _) in files.items():
        if not name.startswith("data/"):
            continue
        base = name[5:]
        if base in LCE_ONLY_DATA or "/" in base:
            continue
        m = re.fullmatch(r"map_(\d+)\.dat", base)
        if m:
            max_map = max(max_map, int(m.group(1)))
        out = gzip.compress(d) if d[:2] != b"\x1f\x8b" else d
        (dst / "data" / STRUCTURE_RENAMES.get(base, base)).write_bytes(out)
    if max_map >= 0:
        (dst / "data" / "idcounts.dat").write_bytes(nbt_write({"map": (TAG_SHORT, max_map)}))

    result.fixups = dict(stats.counts)
    result.chunk_versions = dict(sorted(stats.chunk_versions.items()))
    result.seconds = time.time() - t0
    log("done: " + result.summary())
    return result


def main():
    ap = argparse.ArgumentParser(prog="python -m mcx1.convert", description="Convert an Xbox One LCE save dump to a Java 1.12.2 world.")
    ap.add_argument("input", help="folder with GAMEDATA and GAMEDATA_xxxxxxxx blobs, or a .mcxw world pack")
    ap.add_argument("output", help="Java world folder to create")
    ap.add_argument("--name", help="world name to write in level.dat (default: keep the console's)")
    ap.add_argument("--host", help="XUID of the player to put in level.dat (default: most recently saved)")
    ap.add_argument("--force", action="store_true", help="replace an existing non-empty output folder")
    ap.add_argument("--player", action="append", default=[], metavar="XUID=UUID",
                    help="give a console player's data and pets to this Java account UUID (repeatable)")
    args = ap.parse_args()
    player_uuids = {}
    for spec in args.player:
        xuid, _, u = spec.partition("=")
        try:
            player_uuids[xuid.strip()] = uuid_mod.UUID(u.strip())
        except ValueError:
            ap.error(f"--player {spec!r}: expected XUID=UUID")

    dst = Path(args.output)
    if dst.exists() and any(dst.iterdir()) and not args.force:
        sys.exit(f"{dst} is not empty (use --force to replace it)")
    last = [-1]

    def progress(fraction, text):
        pct = int(fraction * 100)
        if pct != last[0]:
            last[0] = pct
            print(f"\r{pct:3d}%  {text:<60}", end="", flush=True)

    def log(msg):
        print("\r" + " " * 70 + "\r" + msg)

    try:
        convert_world(args.input, dst, progress, host=args.host, level_name=args.name, log=log,
                      player_uuids=player_uuids)
    except ValueError as e:
        sys.exit(f"\nerror: {e}")
    print()


if __name__ == "__main__":
    main()
