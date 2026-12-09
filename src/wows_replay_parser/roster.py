"""Player roster enrichment from replay JSON header + onArenaStateReceived."""

from __future__ import annotations

import io
import json
import logging
import pickle
import struct
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from wows_replay_parser.ship_config import ShipConfig, parse_ship_config

if TYPE_CHECKING:
    from wows_replay_parser.gamedata.entity_registry import EntityRegistry
    from wows_replay_parser.packets.types import Packet
    from wows_replay_parser.state.tracker import GameStateTracker

log = logging.getLogger(__name__)


# ── Key maps for onArenaStateReceived pickle data ──────────────────
# Each player in the pickle is a list of (int_key, value) tuples.
# The int keys map to field names in alphabetically sorted order
# (the game uses Python sets internally, which sort on serialization).
#
# Primary source: data/arena_key_maps.json (extracted from game bytecode
# by the wows-gamedata pipeline). Fallback: hardcoded maps below.

# Fields the matcher relies on — used to validate that a JSON-derived key
# list actually describes the client `onArenaStateReceived` wire record.
_REQUIRED_ARENA_FIELDS = frozenset({"id", "accountDBID", "name", "teamId", "shipId"})


def _is_valid_wire_map(keys: list[str]) -> bool:
    """Whether *keys* is a usable client wire key list.

    The client `onArenaStateReceived` pickle serializes a *flat, deduplicated*
    set of fields in alphabetical order. Two failure modes seen in the wild:

    * duplicate field names — the build-12668706 (patch 15.5) gamedata pipeline
      switched ``arena_key_maps.json`` to a *server-side* group schema where
      ``bot_keys`` concatenates groups and repeats ``accountDBID``/``clanID``/etc.
      Duplicates corrupt the index→name map (a later dup overwrites an earlier
      field, shifting every value), so reject them outright.
    * missing sentinels — that same schema exposes ``player_keys`` as the 7-field
      ``COMMON_DATA`` group, which lacks ``shipId`` and friends. Without those
      the roster can't be matched at all.

    Either case means the JSON isn't the client wire layout; the caller should
    fall back to the hardcoded maps.
    """
    if len(keys) != len(set(keys)):
        return False
    return _REQUIRED_ARENA_FIELDS.issubset(keys)


def _load_key_maps_from_json(
    gamedata_path: Path | None,
) -> tuple[str, dict[int, str], dict[int, str]] | None:
    """Load arena key maps from gamedata JSON, or None if unusable.

    The JSON contains unordered field lists (extracted from Python sets).
    The game serializes in alphabetical order, so we sort before indexing.

    The JSON is only trusted when it validates as a client wire map (see
    ``_is_valid_wire_map``); some gamedata builds ship a server-side group
    schema under the same filename that would silently misalign the roster.
    """
    if gamedata_path is None:
        return None

    # gamedata_path is entity_defs/, JSON is at ../../arena_key_maps.json
    json_path = (gamedata_path / ".." / ".." / "arena_key_maps.json").resolve()
    if not json_path.exists():
        return None

    try:
        with open(json_path) as f:
            data = json.load(f)
        player_keys = sorted(data["player_keys"])
        bot_keys = sorted(data["bot_keys"])
    except Exception:
        log.warning(
            "Failed to load arena_key_maps.json, using hardcoded maps",
            exc_info=True,
        )
        return None

    if not (_is_valid_wire_map(player_keys) and _is_valid_wire_map(bot_keys)):
        log.warning(
            "arena_key_maps.json at %s is not a usable client wire map "
            "(player=%d/bot=%d keys; duplicates or missing sentinels) — the "
            "gamedata pipeline shipped a broken or group-based schema. "
            "Using hardcoded maps.",
            json_path, len(player_keys), len(bot_keys),
        )
        return None

    log.info(
        "Loaded arena key maps from %s (%d player, %d bot keys)",
        json_path, len(player_keys), len(bot_keys),
    )
    return (
        f"gamedata {json_path}",
        dict(enumerate(player_keys)),
        dict(enumerate(bot_keys)),
    )


def _load_key_maps(
    gamedata_path: Path | None,
) -> tuple[dict[int, str], dict[int, str]]:
    """Best-guess key maps without a replay to validate against.

    Prefer ``_select_key_maps`` wherever the JSON header is available — it
    verifies the choice instead of guessing.
    """
    json_maps = _load_key_maps_from_json(gamedata_path)
    if json_maps is not None:
        return json_maps[1], json_maps[2]
    return _FALLBACK_PLAYER_KEY_MAP, _FALLBACK_BOT_KEY_MAP


# Known client wire key layouts, newest first.
#
# Each entry is the flat, alphabetically sorted field list the client
# serializes in ``onArenaStateReceived``. Transcribed from the
# ``arena_key_maps.json`` of gamedata builds that shipped a *valid* client
# wire map (see ``_is_valid_wire_map``); the broken builds in between are
# exactly why these are needed.
#
# WG appends fields over time and the list is sorted, so a single new field
# shifts every index above it:
#   <=15.8 (build 13187581): 38 player / 28 bot keys
#     15.9 (build 13357625): + shipFrags        -> 39 / 29
#   >=15.10 (build 13533378): + crewConfigDump  -> 40 / 30
#
# ``_select_key_maps`` picks between them by checking the decode against the
# replay's own JSON header, so a stale table degrades to a warning rather
# than a silently shifted roster. Append a new layout here when a patch adds
# a field — do not edit the historical ones.

_WIRE_KEY_LAYOUTS: list[tuple[str, list[str], list[str]]] = [
    (
        ">=15.10 (build 13533378)",
        [
            "accountDBID", "antiAbuseEnabled", "avatarId", "camouflageInfo",
            "clanColor", "clanID", "clanTag", "crewConfigDump", "crewParams",
            "dogTag", "fragsCount", "friendlyFireEnabled", "id",
            "invitationsEnabled", "isAbuser", "isAlive", "isBot",
            "isClientLoaded", "isConnected", "isHidden", "isLeaver",
            "isPreBattleOwner", "isTShooter", "keyTargetMarkers",
            "killedBuildingsCount", "maxHealth", "name", "playerMode",
            "preBattleIdOnStart", "preBattleSign", "prebattleId", "realm",
            "shipComponents", "shipConfigDump", "shipFrags", "shipId",
            "shipParamsId", "skinId", "teamId", "ttkStatus",
        ],
        [
            "accountDBID", "antiAbuseEnabled", "camouflageInfo", "clanColor",
            "clanID", "clanTag", "crewConfigDump", "crewParams", "dogTag",
            "fragsCount", "friendlyFireEnabled", "id", "isAbuser", "isAlive",
            "isBot", "isHidden", "isTShooter", "keyTargetMarkers",
            "killedBuildingsCount", "maxHealth", "name", "realm",
            "shipComponents", "shipConfigDump", "shipFrags", "shipId",
            "shipParamsId", "skinId", "teamId", "ttkStatus",
        ],
    ),
    (
        "15.9 (build 13357625)",
        [
            "accountDBID", "antiAbuseEnabled", "avatarId", "camouflageInfo",
            "clanColor", "clanID", "clanTag", "crewParams", "dogTag",
            "fragsCount", "friendlyFireEnabled", "id", "invitationsEnabled",
            "isAbuser", "isAlive", "isBot", "isClientLoaded", "isConnected",
            "isHidden", "isLeaver", "isPreBattleOwner", "isTShooter",
            "keyTargetMarkers", "killedBuildingsCount", "maxHealth", "name",
            "playerMode", "preBattleIdOnStart", "preBattleSign", "prebattleId",
            "realm", "shipComponents", "shipConfigDump", "shipFrags", "shipId",
            "shipParamsId", "skinId", "teamId", "ttkStatus",
        ],
        [
            "accountDBID", "antiAbuseEnabled", "camouflageInfo", "clanColor",
            "clanID", "clanTag", "crewParams", "dogTag", "fragsCount",
            "friendlyFireEnabled", "id", "isAbuser", "isAlive", "isBot",
            "isHidden", "isTShooter", "keyTargetMarkers",
            "killedBuildingsCount", "maxHealth", "name", "realm",
            "shipComponents", "shipConfigDump", "shipFrags", "shipId",
            "shipParamsId", "skinId", "teamId", "ttkStatus",
        ],
    ),
    (
        "<=15.8 (build 13187581)",
        [
            "accountDBID", "antiAbuseEnabled", "avatarId", "camouflageInfo",
            "clanColor", "clanID", "clanTag", "crewParams", "dogTag",
            "fragsCount", "friendlyFireEnabled", "id", "invitationsEnabled",
            "isAbuser", "isAlive", "isBot", "isClientLoaded", "isConnected",
            "isHidden", "isLeaver", "isPreBattleOwner", "isTShooter",
            "keyTargetMarkers", "killedBuildingsCount", "maxHealth", "name",
            "playerMode", "preBattleIdOnStart", "preBattleSign", "prebattleId",
            "realm", "shipComponents", "shipConfigDump", "shipId",
            "shipParamsId", "skinId", "teamId", "ttkStatus",
        ],
        [
            "accountDBID", "antiAbuseEnabled", "camouflageInfo", "clanColor",
            "clanID", "clanTag", "crewParams", "dogTag", "fragsCount",
            "friendlyFireEnabled", "id", "isAbuser", "isAlive", "isBot",
            "isHidden", "isTShooter", "keyTargetMarkers",
            "killedBuildingsCount", "maxHealth", "name", "realm",
            "shipComponents", "shipConfigDump", "shipId", "shipParamsId",
            "skinId", "teamId", "ttkStatus",
        ],
    ),
]

# Newest known layout — the default when nothing better can be determined.
_FALLBACK_PLAYER_KEY_MAP: dict[int, str] = dict(enumerate(_WIRE_KEY_LAYOUTS[0][1]))
_FALLBACK_BOT_KEY_MAP: dict[int, str] = dict(enumerate(_WIRE_KEY_LAYOUTS[0][2]))


def _candidate_key_maps(
    gamedata_path: Path | None,
) -> list[tuple[str, dict[int, str], dict[int, str]]]:
    """All plausible (player, bot) key maps, best guess first.

    The gamedata-derived map leads when it validates; the hardcoded layouts
    follow as alternates so a corrupt or stale ``arena_key_maps.json`` can be
    outvoted by ``_select_key_maps``.
    """
    candidates: list[tuple[str, dict[int, str], dict[int, str]]] = []
    seen: set[tuple[tuple[str, ...], tuple[str, ...]]] = set()

    json_maps = _load_key_maps_from_json(gamedata_path)
    if json_maps is not None:
        label, pmap, bmap = json_maps
        seen.add((tuple(pmap.values()), tuple(bmap.values())))
        candidates.append((label, pmap, bmap))

    for label, players, bots in _WIRE_KEY_LAYOUTS:
        key = (tuple(players), tuple(bots))
        if key in seen:
            continue
        seen.add(key)
        candidates.append((label, dict(enumerate(players)), dict(enumerate(bots))))

    return candidates


def _score_key_map(
    records: list[dict[str, Any]],
    header_by_id: dict[int, dict[str, Any]],
) -> int:
    """How many decoded records agree with the replay's JSON header.

    Checks three fields that sit at low, middle and high indices
    (``id`` ~12, ``name`` ~26, ``shipParamsId`` ~36), so any index shift
    anywhere in the record drives the score to zero. The JSON header's
    ``shipId`` is the ship's GameParams id, which the arena record calls
    ``shipParamsId`` — the arena record's own ``shipId`` is the entity id.
    """
    score = 0
    for rec in records:
        account_id = rec.get("id")
        if not isinstance(account_id, int):
            continue
        header = header_by_id.get(account_id)
        if header is None:
            continue
        if rec.get("name") != header.get("name"):
            continue
        if rec.get("shipParamsId") != header.get("shipId"):
            continue
        score += 1
    return score


def _select_key_maps(
    players_blob: bytes,
    bots_blob: bytes,
    vehicles: list[dict[str, Any]],
    candidates: list[tuple[str, dict[int, str], dict[int, str]]],
) -> tuple[dict[int, str], dict[int, str]]:
    """Pick the key map whose decode actually matches the JSON header.

    WG adds fields to the arena-state record between patches and the gamedata
    pipeline has shipped unusable maps more than once (builds 12668706,
    12830008, 13015811, 13699633). Both failure modes shift every index above
    the change, which silently corrupts the whole roster — ``shipConfigDump``
    lands on the dict-valued ``shipComponents``, ``teamId`` on ``skinId``, and
    so on. The JSON header is independent of all of it, so use it as the
    tie-breaker instead of trusting any single source.
    """
    header_by_id = {
        v["id"]: v
        for v in vehicles
        if isinstance(v, dict) and v.get("id")
    }

    best_score = -1
    best: tuple[str, dict[int, str], dict[int, str]] | None = None
    for label, pmap, bmap in candidates:
        records = _decode_arena_players(players_blob, pmap)
        if bots_blob:
            records += _decode_arena_players(bots_blob, bmap)
        score = _score_key_map(records, header_by_id)
        log.debug("Arena key map %s scored %d/%d", label, score, len(header_by_id))
        if score > best_score:
            best_score, best = score, (label, pmap, bmap)
        if score == len(header_by_id) and score > 0:
            break  # perfect match, no need to try older layouts

    if best is None:  # pragma: no cover - candidates is never empty
        return _FALLBACK_PLAYER_KEY_MAP, _FALLBACK_BOT_KEY_MAP

    label, pmap, bmap = best
    if best_score <= 0:
        log.warning(
            "No arena key map matched the JSON header (%d candidates, %d header "
            "vehicles) — the wire record likely gained a field in this build. "
            "Falling back to %s; roster fields may be shifted.",
            len(candidates), len(header_by_id), label,
        )
    elif candidates and label != candidates[0][0]:
        log.warning(
            "Arena key map %s did not match the JSON header; using %s instead "
            "(%d/%d vehicles matched).",
            candidates[0][0], label, best_score, len(header_by_id),
        )
    else:
        log.info(
            "Arena key map %s matched %d/%d header vehicles",
            label, best_score, len(header_by_id),
        )
    return pmap, bmap


@dataclass
class PlayerInfo:
    """Player/vehicle info from the replay header."""

    account_id: int = 0
    name: str = ""
    ship_id: int = 0
    team_id: int = 0
    relation: int = 0  # 0=self, 1=ally, 2=enemy
    entity_id: int = 0
    clan_tag: str = ""
    clan_color: int = 0  # Clan tag display color as packed RGB integer (0 = no custom color)
    max_health: int = 0
    is_bot: bool = False
    ship_config: ShipConfig | None = None  # Parsed loadout from shipConfigDump
    crew_id: int = 0  # GameParams ID of the captain (from crewParams[0])
    prebattle_id: int = 0
    is_prebattle_owner: bool = False
    clan_id: int = 0
    avatar_id: int = 0
    realm: str = ""
    skin_id: int = 0
    ship_params_id: int = 0
    is_leaver: bool = False
    is_connected: bool = False
    is_hidden: bool = False
    dog_tag: Any = None
    player_mode: dict = field(default_factory=dict)
    ship_components: dict = field(default_factory=dict)


def build_roster(
    meta: dict[str, Any],
    tracker: GameStateTracker,
    packets: list[Packet] | None = None,
    registry: EntityRegistry | None = None,
    gamedata_path: Path | None = None,
) -> tuple[list[PlayerInfo], list[bytes] | None, dict[int, str]]:
    """Build player roster from JSON header + onArenaStateReceived.

    Primary approach: decode onArenaStateReceived pickle blobs to get
    the authoritative entity_id <-> account_id mapping.
    Fallback: order-based matching within teams (broken for non-self players).

    Returns (roster, arena_blobs, player_key_map) — arena_blobs and the
    chosen key map can be passed to extract_arena_extras() to avoid
    re-scanning packets and re-deciding the layout.
    """
    player_key_map, _ = _load_key_maps(gamedata_path)

    vehicles = meta.get("vehicles", [])
    if not vehicles:
        return [], None, player_key_map

    # Try arena state matching first
    if packets:
        arena_roster, blobs, player_key_map = _match_via_arena_state(
            vehicles, packets, _candidate_key_maps(gamedata_path),
        )
        if arena_roster:
            return arena_roster, blobs, player_key_map

    # Fallback to old order-based matching
    log.warning("onArenaStateReceived not found, falling back to order-based matching")
    return (
        _match_by_order_fallback(meta, tracker, packets, registry),
        None,
        player_key_map,
    )


class _SafeUnpickler(pickle.Unpickler):
    """Unpickler that handles missing game modules (CamouflageInfo, etc.)."""

    def find_class(self, module: str, name: str) -> type:
        try:
            return super().find_class(module, name)
        except (ModuleNotFoundError, AttributeError):
            # Create a dummy dict subclass for unknown game classes
            cls = type(name, (dict,), {"__module__": module})
            return cls


def _safe_pickle_loads(data: bytes) -> Any:
    """Pickle loads with latin-1 encoding (handles Python 2 pickles)."""
    return _SafeUnpickler(io.BytesIO(data), encoding="latin-1").load()


def _decode_arena_players(
    blob: bytes,
    key_map: dict[int, str],
) -> list[dict[str, Any]]:
    """Decode a pickled player/bot states blob into a list of dicts.

    Each player in the pickle is a list of (int_key, value) tuples.
    We convert using the appropriate key map.
    """
    try:
        data = _safe_pickle_loads(blob)  # noqa: S301
    except Exception:
        log.debug("Failed to unpickle arena state blob", exc_info=True)
        return []

    if not isinstance(data, list):
        return []

    players: list[dict[str, Any]] = []
    for entry in data:
        if not isinstance(entry, (list, tuple)):
            continue
        player: dict[str, Any] = {}
        for item in entry:
            if not isinstance(item, (list, tuple)) or len(item) < 2:
                continue
            idx = item[0]
            val = item[1]
            name = key_map.get(idx)
            if name is not None:
                player[name] = val
        if player:
            players.append(player)
    return players


def _extract_arena_blobs(
    packet: Packet,
) -> list[bytes] | None:
    """Extract all pickle blobs from onArenaStateReceived.

    The payload format after the 12-byte method header (eid+mid+len):
      arenaUniqueId(INT64, 8) + teamBuildTypeId(INT8, 1) +
      preBattlesInfo(pickle) + playersStates(pickle) + botsStates(pickle) +
      observersState(pickle) + buildingsInfo(pickle)

    BLOBs use variable-length prefix encoding (vlh=1):
      u8 < 0xFF: that's the length
      u8 == 0xFF: read u16, if 0xFFFF: read u32

    Since pickle boundaries can be tricky, we locate each pickle by
    scanning for protocol 2 headers (\\x80\\x02) and deserializing.
    Returns up to 5 pickle blobs (indices 0–4). Index 1 is playersStates,
    index 2 is botsStates. Returns None if fewer than 2 pickles are found.
    """
    raw = packet.raw_payload
    if len(raw) < 100:
        return None

    # Args start after 12-byte method header + 9-byte fixed args
    args_data = raw[12:]

    # Find all pickle protocol 2 boundaries
    pickles: list[bytes] = []
    pos = 0
    while len(pickles) < 5:
        idx = args_data.find(b"\x80\x02", pos)
        if idx == -1:
            break
        stream = io.BytesIO(args_data[idx:])
        try:
            _SafeUnpickler(stream, encoding="latin-1").load()
            consumed = stream.tell()
            pickles.append(args_data[idx : idx + consumed])
            pos = idx + consumed
        except Exception:
            pos = idx + 1

    # pickles[0] = preBattlesInfo, [1] = playersStates, [2] = botsStates
    # pickles[3] = observersState, [4] = buildingsInfo
    if len(pickles) < 2:
        return None

    return pickles


def _find_arena_state_packet(
    packets: list[Packet],
) -> Packet | None:
    """Find the onArenaStateReceived packet.

    First tries by method name. If that fails or yields a tiny payload
    (method sort order mismatch), scans all early Avatar method packets
    for one whose raw payload parses as valid arena state data.
    """
    from wows_replay_parser.packets.types import PacketType

    # Try by method name first
    for p in packets:
        if getattr(p, "method_name", None) == "onArenaStateReceived":
            # Verify it's actually arena data (payload > 1000 bytes)
            if len(p.raw_payload) > 1000:
                return p
            break  # Found but too small — sort order is wrong

    # Fallback: scan early Avatar method packets by content
    # onArenaStateReceived arrives very early (t < 5s) and has a large payload
    for p in packets:
        if p.timestamp > 10.0:
            break
        if p.type != PacketType.ENTITY_METHOD:
            continue
        if len(p.raw_payload) < 1000:
            continue
        # Try to parse as arena state: header(12) + arenaUniqueId(8) + teamBuildTypeId(1)
        # + preBattlesInfo(BLOB) + playersStates(BLOB)
        blobs = _extract_arena_blobs(p)
        if blobs is None:
            continue
        players_blob = blobs[1] if len(blobs) > 1 else b""
        if not players_blob:
            continue
        # Verify it's valid pickle containing a list of player tuples
        try:
            data = _safe_pickle_loads(players_blob)
            if (
                isinstance(data, list)
                and len(data) >= 2
                and isinstance(data[0], (list, tuple))
            ):
                log.info(
                    "Found arena state packet by content probe: t=%.2f, method=%s, %d bytes",
                    p.timestamp,
                    getattr(p, "method_name", "?"),
                    len(p.raw_payload),
                )
                return p
        except Exception:
            continue

    return None


def extract_arena_unique_id(packets: list[Packet]) -> int | None:
    """Extract arenaUniqueId (INT64) from the onArenaStateReceived packet.

    Layout after the 12-byte method header: arenaUniqueId(8 LE) + teamBuildTypeId(1)
    + pickle BLOBs. Returns None if the packet can't be located or decoded.
    """
    import struct

    packet = _find_arena_state_packet(packets)
    if packet is None:
        return None
    raw = packet.raw_payload
    if len(raw) < 20:
        return None
    try:
        return int(struct.unpack_from("<q", raw, 12)[0])
    except struct.error:
        return None


def _match_via_arena_state(
    vehicles: list[dict[str, Any]],
    packets: list[Packet],
    candidates: list[tuple[str, dict[int, str], dict[int, str]]],
) -> tuple[list[PlayerInfo] | None, list[bytes] | None, dict[int, str]]:
    """Match players using onArenaStateReceived pickle data.

    Returns (roster, blobs, player_key_map) — roster is None if the packet
    wasn't found or decoding failed.  blobs is the raw extracted pickle list
    (reusable by extract_arena_extras to avoid a second scan).
    """
    default_player_map = candidates[0][1] if candidates else _FALLBACK_PLAYER_KEY_MAP

    arena_packet = _find_arena_state_packet(packets)
    if arena_packet is None:
        return None, None, default_player_map

    blobs = _extract_arena_blobs(arena_packet)
    if blobs is None:
        return None, None, default_player_map

    players_blob = blobs[1]
    bots_blob = blobs[2] if len(blobs) > 2 else b""

    player_key_map, bot_key_map = _select_key_maps(
        players_blob, bots_blob, vehicles, candidates,
    )

    arena_players = _decode_arena_players(players_blob, player_key_map)
    arena_bots: list[dict[str, Any]] = []
    if bots_blob:
        arena_bots = _decode_arena_players(bots_blob, bot_key_map)

    if not arena_players and not arena_bots:
        log.warning("onArenaStateReceived found but decoded 0 players")
        return None, blobs, player_key_map

    log.info(
        "Decoded onArenaStateReceived: %d players, %d bots",
        len(arena_players),
        len(arena_bots),
    )

    # Build account_id → vehicle metadata lookup from JSON header
    # The JSON header "id" field is the account-level identifier
    meta_by_account: dict[int, dict[str, Any]] = {}
    for v in vehicles:
        if isinstance(v, dict):
            aid = v.get("id", 0)
            if aid:
                meta_by_account[aid] = v

    # Match arena players to metadata and build roster
    roster: list[PlayerInfo] = []
    all_arena = arena_players + arena_bots

    for ap in all_arena:
        # "id" in the pickle = account-level identifier matching JSON header "id"
        meta_ship_id = ap.get("id", 0)
        # "shipId" in the pickle = Vehicle entity ID in the game world
        entity_id = ap.get("shipId", 0)
        team_id = ap.get("teamId", 0)
        is_bot = bool(ap.get("isBot", False))

        # Match to JSON header metadata
        meta_vehicle = meta_by_account.get(meta_ship_id)

        if meta_vehicle is not None:
            relation = meta_vehicle.get("relation", 2)
            name = meta_vehicle.get("name", ap.get("name", ""))
            ship_id = meta_vehicle.get("shipId", 0)
            account_id = meta_vehicle.get("id", 0)
        else:
            # Bot or unmatched player — use arena state data directly
            relation = 2  # assume enemy for unmatched
            name = ap.get("name", "")
            ship_id = ap.get("shipParamsId", 0)
            account_id = ap.get("accountDBID", 0)

        # Parse ship loadout from shipConfigDump
        config_dump = ap.get("shipConfigDump")
        ship_config = parse_ship_config(config_dump) if config_dump else None

        # Extract crew ID from crewParams
        crew_params = ap.get("crewParams")
        crew_id = crew_params[0] if isinstance(crew_params, (list, tuple)) and crew_params else 0

        roster.append(PlayerInfo(
            account_id=account_id,
            name=name,
            ship_id=ship_id,
            team_id=team_id,
            relation=relation,
            entity_id=entity_id,
            clan_tag=ap.get("clanTag", ""),
            clan_color=int(ap.get("clanColor", 0)),
            max_health=int(ap.get("maxHealth", 0)),
            is_bot=is_bot,
            ship_config=ship_config,
            crew_id=int(crew_id) if crew_id else 0,
            prebattle_id=int(ap.get("prebattleId", 0)),
            is_prebattle_owner=bool(ap.get("isPreBattleOwner", False)),
            clan_id=int(ap.get("clanID", 0)),
            avatar_id=int(ap.get("avatarId", 0)),
            realm=ap.get("realm", ""),
            skin_id=int(ap.get("skinId", 0)),
            ship_params_id=int(ap.get("shipParamsId", 0)),
            is_leaver=bool(ap.get("isLeaver", False)),
            is_connected=bool(ap.get("isConnected", False)),
            is_hidden=bool(ap.get("isHidden", False)),
            dog_tag=ap.get("dogTag"),
            player_mode=ap.get("playerMode") or {},
            ship_components=ap.get("shipComponents") or {},
        ))

    return roster, blobs, player_key_map


def extract_arena_extras(
    packets: list[Packet],
    gamedata_path: Path | None = None,
    arena_blobs: list[bytes] | None = None,
    player_key_map: dict[int, str] | None = None,
) -> dict[str, Any]:
    """Extract prebattles_info, observers, and buildings_info from onArenaStateReceived.

    If arena_blobs is provided (from build_roster), reuses them to avoid
    re-scanning packets.  Otherwise finds and extracts blobs from scratch.
    Pass ``player_key_map`` from build_roster too: observers share the player
    record layout, and build_roster's choice is validated against the JSON
    header where this function has nothing to validate against.

    Returns a dict with keys 'prebattles_info' (dict), 'observers' (list),
    'buildings_info' (list). All default to empty if the blob is missing or
    cannot be decoded.
    """
    result: dict[str, Any] = {
        "prebattles_info": {},
        "observers": [],
        "buildings_info": [],
    }

    blobs = arena_blobs
    if blobs is None:
        arena_packet = _find_arena_state_packet(packets)
        if arena_packet is None:
            return result
        blobs = _extract_arena_blobs(arena_packet)
    if blobs is None:
        return result

    if player_key_map is None:
        # No validated map from build_roster — best guess from gamedata.
        player_key_map, _ = _load_key_maps(gamedata_path)

    if len(blobs) > 0:
        try:
            prebattles = _safe_pickle_loads(blobs[0])
            if isinstance(prebattles, dict):
                result["prebattles_info"] = prebattles
        except Exception:
            log.debug("Failed to decode prebattles_info blob", exc_info=True)

    if len(blobs) > 3:
        try:
            observers_raw = _safe_pickle_loads(blobs[3])
            if isinstance(observers_raw, list) and observers_raw:
                first = observers_raw[0]
                first_item_is_tuple = (
                    isinstance(first, (list, tuple))
                    and first
                    and isinstance(first[0], (list, tuple))
                )
                if first_item_is_tuple:
                    # Same (int_key, value) tuple structure as playersStates
                    observers = []
                    for entry in observers_raw:
                        if not isinstance(entry, (list, tuple)):
                            continue
                        player: dict[str, Any] = {}
                        for item in entry:
                            if not isinstance(item, (list, tuple)) or len(item) < 2:
                                continue
                            name = player_key_map.get(item[0])
                            if name is not None:
                                player[name] = item[1]
                        if player:
                            observers.append(player)
                    result["observers"] = observers
                else:
                    result["observers"] = observers_raw
            elif isinstance(observers_raw, list):
                result["observers"] = observers_raw
        except Exception:
            log.debug("Failed to decode observersState blob", exc_info=True)

    if len(blobs) > 4:
        try:
            buildings = _safe_pickle_loads(blobs[4])
            if isinstance(buildings, list):
                result["buildings_info"] = buildings
        except Exception:
            log.debug("Failed to decode buildingsInfo blob", exc_info=True)

    return result


# ── Fallback: order-based matching (old broken approach) ───────────

def _match_by_order_fallback(
    meta: dict[str, Any],
    tracker: GameStateTracker,
    packets: list[Packet] | None = None,
    registry: EntityRegistry | None = None,
) -> list[PlayerInfo]:
    """Fallback roster building using order-based matching within teams."""
    from wows_replay_parser.packets.types import PacketType

    vehicles = meta.get("vehicles", [])
    vehicle_entity_ids = tracker.get_vehicle_entity_ids()

    if not vehicle_entity_ids or not vehicles:
        return _build_fallback(vehicles)

    self_avatar_eid = None
    if packets:
        for p in packets:
            if p.type == PacketType.BASE_PLAYER_CREATE:
                self_avatar_eid = p.entity_id
                break

    vehicle_team: dict[int, int] = {}
    vehicle_owner: dict[int, int] = {}
    if packets and registry:
        vehicle_team, vehicle_owner = _decode_vehicle_state(packets, registry)

    self_vehicle_eid = None
    if self_avatar_eid is not None:
        for eid, owner in vehicle_owner.items():
            if owner == self_avatar_eid:
                self_vehicle_eid = eid
                break

    if self_vehicle_eid is not None and vehicle_team:
        self_team = vehicle_team.get(self_vehicle_eid)
        ally_eids: set[int] = set()
        enemy_eids: set[int] = set()
        for eid in vehicle_entity_ids:
            tid = vehicle_team.get(eid)
            if tid is None:
                enemy_eids.add(eid)
            elif tid == self_team:
                ally_eids.add(eid)
            else:
                enemy_eids.add(eid)
    else:
        ally_eids = set()
        enemy_eids = set(vehicle_entity_ids)

    return _match_by_team(vehicles, self_vehicle_eid, ally_eids, enemy_eids)


def _decode_vehicle_state(
    packets: list[Packet],
    registry: EntityRegistry,
) -> tuple[dict[int, int], dict[int, int]]:
    """Decode teamId and owner from Vehicle ENTITY_CREATE inline state data."""
    from wows_replay_parser.packets.types import PacketType

    vehicle_entity = registry.get("Vehicle")
    if vehicle_entity is None:
        return {}, {}

    prop_info: dict[int, tuple[str, int | None]] = {}
    for i, prop in enumerate(vehicle_entity.client_properties):
        s = prop.sort_size
        prop_info[i] = (prop.name, None if s >= 0xFFFF else s)

    vehicle_team: dict[int, int] = {}
    vehicle_owner: dict[int, int] = {}
    seen: set[int] = set()

    for p in packets:
        if p.type != PacketType.ENTITY_CREATE:
            continue
        if getattr(p, "entity_type", "") != "Vehicle":
            continue
        eid = p.entity_id
        if eid in seen:
            continue
        seen.add(eid)

        if len(p.raw_payload) < 42:
            continue
        state_len = struct.unpack_from("<I", p.raw_payload, 38)[0]
        state_data = p.raw_payload[42:42 + state_len]
        if not state_data:
            continue

        num_props = state_data[0]
        offset = 1

        for _ in range(num_props):
            if offset >= len(state_data):
                break
            prop_id = state_data[offset]
            offset += 1

            if prop_id not in prop_info:
                break

            name, byte_size = prop_info[prop_id]

            if byte_size is None:
                if offset + 4 > len(state_data):
                    break
                vlen = struct.unpack_from("<I", state_data, offset)[0]
                offset += 4 + vlen
            else:
                if name == "teamId" and offset + 1 <= len(state_data):
                    vehicle_team[eid] = struct.unpack_from(
                        "<b", state_data, offset,
                    )[0]
                elif name == "owner" and offset + 4 <= len(state_data):
                    vehicle_owner[eid] = struct.unpack_from(
                        "<i", state_data, offset,
                    )[0]
                offset += byte_size

    return vehicle_team, vehicle_owner


def _match_by_team(
    vehicles: list[dict[str, Any]],
    self_vehicle_eid: int | None,
    ally_eids: set[int],
    enemy_eids: set[int],
) -> list[PlayerInfo]:
    """Match JSON header vehicles to entity IDs by team (order-based fallback)."""
    self_vehicles: list[dict[str, Any]] = []
    ally_vehicles: list[dict[str, Any]] = []
    enemy_vehicles: list[dict[str, Any]] = []

    for v in vehicles:
        if not isinstance(v, dict):
            continue
        rel = v.get("relation", 0)
        if rel == 0:
            self_vehicles.append(v)
        elif rel == 1:
            ally_vehicles.append(v)
        else:
            enemy_vehicles.append(v)

    ally_eid_list = sorted(
        ally_eids - ({self_vehicle_eid} if self_vehicle_eid else set()),
    )
    enemy_eid_list = sorted(enemy_eids)

    players: list[PlayerInfo] = []

    for v in self_vehicles:
        players.append(PlayerInfo(
            account_id=v.get("id", 0),
            name=v.get("name", ""),
            ship_id=v.get("shipId", 0),
            team_id=0,
            relation=0,
            entity_id=self_vehicle_eid or 0,
        ))

    for i, v in enumerate(ally_vehicles):
        eid = ally_eid_list[i] if i < len(ally_eid_list) else 0
        players.append(PlayerInfo(
            account_id=v.get("id", 0),
            name=v.get("name", ""),
            ship_id=v.get("shipId", 0),
            team_id=0,
            relation=1,
            entity_id=eid,
        ))

    for i, v in enumerate(enemy_vehicles):
        eid = enemy_eid_list[i] if i < len(enemy_eid_list) else 0
        players.append(PlayerInfo(
            account_id=v.get("id", 0),
            name=v.get("name", ""),
            ship_id=v.get("shipId", 0),
            team_id=1,
            relation=2,
            entity_id=eid,
        ))

    return players


def _build_fallback(vehicles: list[dict[str, Any]]) -> list[PlayerInfo]:
    """Fallback: build roster without entity matching."""
    players: list[PlayerInfo] = []
    for v in vehicles:
        if not isinstance(v, dict):
            continue
        relation = v.get("relation", 0)
        team_id = 0 if relation in (0, 1) else 1
        players.append(PlayerInfo(
            account_id=v.get("id", 0),
            name=v.get("name", ""),
            ship_id=v.get("shipId", 0),
            team_id=team_id,
            relation=relation,
        ))
    return players
