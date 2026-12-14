# NBT fix-ups from the console to Java 1.12.2
from __future__ import annotations

import json
import re
import threading
import uuid as uuid_mod

from .nbt import TAG_COMPOUND, TAG_INT, TAG_LIST, TAG_LONG, TAG_STRING, tget

JAVA_DATA_VERSION = 1343  # Java 1.12.2 target

OLD_ENTITY_IDS = {
    "Item": "item", "XPOrb": "xp_orb", "AreaEffectCloud": "area_effect_cloud", "ThrownEgg": "egg",
    "LeashKnot": "leash_knot", "Painting": "painting", "Arrow": "arrow", "TippedArrow": "arrow",
    "SpectralArrow": "spectral_arrow", "Snowball": "snowball", "Fireball": "fireball",
    "SmallFireball": "small_fireball", "ThrownEnderpearl": "ender_pearl", "EyeOfEnderSignal": "eye_of_ender_signal",
    "ThrownPotion": "potion", "ThrownExpBottle": "xp_bottle", "ItemFrame": "item_frame",
    "WitherSkull": "wither_skull", "PrimedTnt": "tnt", "FallingSand": "falling_block",
    "FireworksRocketEntity": "fireworks_rocket", "ArmorStand": "armor_stand", "EnderCrystal": "ender_crystal",
    "DragonFireball": "dragon_fireball", "ShulkerBullet": "shulker_bullet", "Boat": "boat",
    "MinecartRideable": "minecart", "MinecartChest": "chest_minecart", "MinecartFurnace": "furnace_minecart",
    "MinecartTNT": "tnt_minecart", "MinecartHopper": "hopper_minecart", "MinecartSpawner": "spawner_minecart",
    "MinecartCommandBlock": "commandblock_minecart", "Creeper": "creeper", "Skeleton": "skeleton",
    "Spider": "spider", "Giant": "giant", "Zombie": "zombie", "Slime": "slime", "Ghast": "ghast",
    "PigZombie": "zombie_pigman", "Enderman": "enderman", "CaveSpider": "cave_spider",
    "Silverfish": "silverfish", "Blaze": "blaze", "LavaSlime": "magma_cube", "EnderDragon": "ender_dragon",
    "WitherBoss": "wither", "Bat": "bat", "Witch": "witch", "Endermite": "endermite", "Guardian": "guardian",
    "Shulker": "shulker", "Pig": "pig", "Sheep": "sheep", "Cow": "cow", "Chicken": "chicken", "Squid": "squid",
    "Wolf": "wolf", "MushroomCow": "mooshroom", "SnowMan": "snowman", "Ozelot": "ocelot",
    "VillagerGolem": "villager_golem", "EntityHorse": "horse", "Rabbit": "rabbit", "PolarBear": "polar_bear",
    "Villager": "villager", "LightningBolt": "lightning_bolt", "EvocationFangs": "evocation_fangs",
    "LlamaSpit": "llama_spit",
}
OLD_TILE_IDS = {
    "Airportal": "end_portal", "Banner": "banner", "Beacon": "beacon", "Cauldron": "brewing_stand",
    "Chest": "chest", "Comparator": "comparator", "Control": "command_block", "DLDetector": "daylight_detector",
    "Trap": "dispenser", "Dropper": "dropper", "EnchantTable": "enchanting_table", "EndGateway": "end_gateway",
    "EnderChest": "ender_chest", "FlowerPot": "flower_pot", "Furnace": "furnace", "Hopper": "hopper",
    "MobSpawner": "mob_spawner", "Music": "noteblock", "Piston": "piston", "RecordPlayer": "jukebox",
    "Sign": "sign", "Skull": "skull", "Structure": "structure_block",
}
# LCE stores attributes by numeric ID
ATTRIBUTE_NAMES = {
    0: "generic.maxHealth", 1: "generic.followRange", 2: "generic.knockbackResistance",
    3: "generic.movementSpeed", 4: "generic.attackDamage", 7: "generic.attackSpeed",
    8: "generic.armor", 9: "generic.armorToughness", 10: "generic.luck",
}
HORSES = {"horse", "donkey", "mule", "zombie_horse", "skeleton_horse", "llama"}
ZOMBIES = {"zombie", "zombie_villager", "husk", "zombie_pigman"}
_ENT_UUID = re.compile(r"ent([0-9a-fA-F]{32})")

STAT_KEYS = ("unknown_attribute", "renamed_entity", "renamed_tile", "item_damage_reset", "glowing_removed",
             "chunk_entities", "owner_mapped", "sitting_cleared")


class _Stats(threading.local):
    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.counts = dict.fromkeys(STAT_KEYS, 0)
        self.chunk_versions = {}  # "v10", "v9 (no InhabitedTime)", "NBT v0"... -> chunks parsed that way
        self.xuid_uuids = {}  # XUID -> uuid.UUID picked by the user, for this conversion only

    def __getitem__(self, key: str) -> int:
        return self.counts[key]

    def __setitem__(self, key: str, value: int) -> None:
        self.counts[key] = value

    def count_version(self, key: str) -> None:
        self.chunk_versions[key] = self.chunk_versions.get(key, 0) + 1


stats = _Stats()


def _signed64(v):
    return v - (1 << 64) if v >= 1 << 63 else v


def _uuid_pair(s):
    m = _ENT_UUID.fullmatch(s)
    if not m:
        return None
    v = int(m.group(1), 16)
    return _signed64(v >> 64), _signed64(v & ((1 << 64) - 1))


def xuid_to_uuid(xuid):
    # players and their pets must get the same one, or the pets belong to nobody
    return stats.xuid_uuids.get(xuid) or uuid_mod.uuid3(uuid_mod.NAMESPACE_OID, f"xbox-xuid:{xuid}")


def fix_uuid_fields(c):
    # UUID: ent<32 hex> -> UUIDMost/UUIDLeast (also for any *UUID key except OwnerUUID)
    for key in [k for k, (t, v) in c.items() if t == TAG_STRING and k.endswith("UUID")]:
        if key == "OwnerUUID" and c[key][1].isdigit():  # tamed pet: the owner's XUID ("" = wild)
            c[key] = (TAG_STRING, str(xuid_to_uuid(c[key][1])))
            stats["owner_mapped"] += 1
            continue
        pair = _uuid_pair(c[key][1])
        if pair is None:
            continue
        if key == "OwnerUUID":  # Java keeps this one as a dashed string
            h = _ENT_UUID.fullmatch(c[key][1]).group(1).lower()
            c[key] = (TAG_STRING, f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}")
            continue
        del c[key]
        c[key + "Most"] = (TAG_LONG, pair[0])
        c[key + "Least"] = (TAG_LONG, pair[1])


def _short_id(full):
    return full.split(":", 1)[1] if full.startswith("minecraft:") else full


def fix_entity_id(c):
    if "id" not in c or c["id"][0] != TAG_STRING:
        return None
    old = c["id"][1]
    new = old
    if old in OLD_ENTITY_IDS:
        new = OLD_ENTITY_IDS[old]
        # split variants exactly like Java's own 1.11 data fixers
        if old == "Skeleton":
            new = {1: "wither_skeleton", 2: "stray"}.get(tget(c, "SkeletonType", 0), "skeleton")
        elif old == "Zombie":
            ztype = tget(c, "ZombieType", 0)
            if 1 <= ztype <= 5:
                new = "zombie_villager"
                c["Profession"] = (TAG_INT, ztype - 1)
            elif ztype == 6:
                new = "husk"
        elif old == "EntityHorse":
            new = {1: "donkey", 2: "mule", 3: "zombie_horse", 4: "skeleton_horse"}.get(tget(c, "Type", 0), "horse")
        elif old == "Guardian" and tget(c, "Elder", 0):
            new = "elder_guardian"
        stats["renamed_entity"] += 1
    new = "minecraft:" + _short_id(new).lower()
    c["id"] = (TAG_STRING, new)
    return _short_id(new)


def fix_attributes(c, short):
    attrs = tget(c, "Attributes")
    if attrs is None:
        return
    kept = []
    for a in attrs[1]:
        if "ID" in a and "Name" not in a:
            aid = a["ID"][1]
            name = ATTRIBUTE_NAMES.get(aid)
            if name is None and aid in (5, 6):
                name = "horse.jumpStrength" if short in HORSES else (
                    "zombie.spawnReinforcements" if short in ZOMBIES else None)
            if name is None:
                stats["unknown_attribute"] += 1
                continue
            del a["ID"]
            a["Name"] = (TAG_STRING, name)
        for m in tget(a, "Modifiers", (TAG_COMPOUND, []))[1]:
            fix_uuid_fields(m)
        kept.append(a)
    c["Attributes"] = (TAG_LIST, (TAG_COMPOUND, kept))


def fix_entity(c):
    short = fix_entity_id(c)
    # The console saves a "Glowing" flag on many entities (item frames, minecarts, villagers...) that never glow
    # there for some reason and so Java takes it literally and outlines them, fix it here
    if c.pop("Glowing", None) is not None:
        stats["glowing_removed"] += 1
    fix_uuid_fields(c)
    # Java only lets tamed pets sit, an ownerless one would slide around in the sitting pose (which is pretty funny to see)
    if tget(c, "Sitting") and not tget(c, "OwnerUUID"):
        c["Sitting"] = (c["Sitting"][0], 0)
        stats["sitting_cleared"] += 1
    fix_attributes(c, short)
    for key in ("Passengers",):
        lst = tget(c, key)
        if lst:
            for sub in lst[1]:
                fix_entity(sub)


def fix_tile_entity(c):
    if "id" in c and c["id"][0] == TAG_STRING:
        old = c["id"][1]
        short = OLD_TILE_IDS.get(old, _short_id(old).lower())
        if old in OLD_TILE_IDS:
            stats["renamed_tile"] += 1
        c["id"] = (TAG_STRING, "minecraft:" + short)
        if short == "mob_spawner":
            sd = tget(c, "SpawnData")
            if sd:
                fix_entity_id(sd)
            for pot in tget(c, "SpawnPotentials", (TAG_COMPOUND, []))[1]:
                ent = tget(pot, "Entity")
                if ent:
                    fix_entity_id(ent)
            if "EntityId" in c and c["EntityId"][0] == TAG_STRING:
                eid = c["EntityId"][1]
                c["EntityId"] = (TAG_STRING, "minecraft:" + OLD_ENTITY_IDS.get(eid, _short_id(eid)).lower())
        elif short == "sign":
            for i in range(1, 5):
                key = f"Text{i}"
                if key in c and c[key][0] == TAG_STRING:
                    s = c[key][1]
                    if not (s.startswith("{") or s.startswith('"')):
                        c[key] = (TAG_STRING, json.dumps({"text": s}))


# The console keeps the placed block's metadata (facing, axis...) on some picked-up block items, e.g. a lever
# with Damage 4. Java has no item model for those values, so these ids are reset to 0
ORIENTATION_ONLY_ITEMS = {
    "lever", "piston", "sticky_piston", "torch", "redstone_torch", "unlit_redstone_torch", "observer", "end_rod",
    "chest", "trapped_chest", "ender_chest", "furnace", "lit_furnace", "dispenser", "dropper", "hopper",
    "ladder", "tripwire_hook", "pumpkin", "lit_pumpkin", "hay_block", "bone_block", "purpur_pillar",
    "rail", "golden_rail", "detector_rail", "activator_rail", "end_portal_frame", "daylight_detector",
    "daylight_detector_inverted", "map", "vine", "web", "cactus", "reeds", "glass", "glass_pane",
}
ORIENTATION_ONLY_SUFFIXES = ("_stairs", "_shulker_box", "_glazed_terracotta", "fence_gate", "_button", "trapdoor")


def fix_items(v, t=TAG_COMPOUND):
    if t == TAG_COMPOUND:
        idt = v.get("id")
        if idt and idt[0] == TAG_STRING and "Count" in v and "Damage" in v and v["Damage"][1]:
            short = _short_id(idt[1])
            if short in ORIENTATION_ONLY_ITEMS or short.endswith(ORIENTATION_ONLY_SUFFIXES):
                v["Damage"] = (v["Damage"][0], 0)
                stats["item_damage_reset"] += 1
        for tt, vv in v.values():
            if tt in (TAG_COMPOUND, TAG_LIST):
                fix_items(vv, tt)
    elif t == TAG_LIST:
        et, items = v
        if et in (TAG_COMPOUND, TAG_LIST):
            for it in items:
                fix_items(it, et)


def fix_player(c, xuid):
    fix_items(c)
    fix_uuid_fields(c)
    if "UUIDMost" not in c:
        v = xuid_to_uuid(xuid).int
        c.pop("UUID", None)
        c["UUIDMost"] = (TAG_LONG, _signed64(v >> 64))
        c["UUIDLeast"] = (TAG_LONG, _signed64(v & ((1 << 64) - 1)))
    fix_attributes(c, "player")
    for key in ("ShoulderEntityLeft", "ShoulderEntityRight"):  # parrots have an OwnerUUID too
        sub = tget(c, key)
        if sub:
            fix_entity(sub)
    for key in ("GamePrivileges",):  # console-only
        c.pop(key, None)
    # DataVersion(922)
    c["DataVersion"] = (TAG_INT, JAVA_DATA_VERSION)


def merge_chunk_entities(in_chunk, from_file):
    # merge old chunks that have embedded entities with newer relying on entities.dat
    if not in_chunk:
        return from_file

    def ident(e):
        return (tget(e, "UUIDMost", None), tget(e, "UUIDLeast", None)) if "UUIDMost" in e else None

    known = {ident(e) for e in from_file} - {None}
    out = list(from_file)
    for e in in_chunk:
        fix_entity(e)
        if ident(e) is None or ident(e) not in known:
            out.append(e)
            stats["chunk_entities"] += 1
    return out



def uuid_string(tag):
    most, least = tget(tag, "UUIDMost"), tget(tag, "UUIDLeast")
    if most is None or least is None:
        return None
    h = f"{((most & (1 << 64) - 1) << 64) | (least & (1 << 64) - 1):032x}"
    return f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}"
