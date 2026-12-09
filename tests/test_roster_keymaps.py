"""Regression tests for arena key-map loading (roster.py).

Covers the build-12668706 (patch 15.5) gamedata schema change where
``arena_key_maps.json`` switched to a server-side group format: a 7-field
``player_keys`` (the ``COMMON_DATA`` group) and a ``bot_keys`` list that
concatenates groups with duplicate field names. Indexing those blindly
shifted every field — ``clanID`` landed on the list-typed ``crewParams`` and
roster construction crashed with ``int() argument ... not 'list'``. The client
wire format is unchanged, so the loader must reject the bad JSON and fall back
to the hardcoded maps.
"""
from __future__ import annotations

import json

from wows_replay_parser.roster import (
    _FALLBACK_BOT_KEY_MAP,
    _FALLBACK_PLAYER_KEY_MAP,
    _is_valid_wire_map,
    _load_key_maps,
)


def _write_keymaps(tmp_path, data):
    """Lay out a gamedata dir and return the entity_defs path the loader wants."""
    entity_defs = tmp_path / "data" / "scripts_entity" / "entity_defs"
    entity_defs.mkdir(parents=True)
    (tmp_path / "data" / "arena_key_maps.json").write_text(json.dumps(data))
    return entity_defs


def test_is_valid_wire_map_accepts_flat_unique_list():
    assert _is_valid_wire_map(sorted(_FALLBACK_PLAYER_KEY_MAP.values()))
    assert _is_valid_wire_map(sorted(_FALLBACK_BOT_KEY_MAP.values()))


def test_is_valid_wire_map_rejects_duplicates():
    # build-12668706 bot_keys repeats accountDBID/clanID/dogTag.
    keys = sorted(_FALLBACK_PLAYER_KEY_MAP.values()) + ["clanID"]
    assert not _is_valid_wire_map(keys)


def test_is_valid_wire_map_rejects_missing_sentinels():
    # build-12668706 player_keys = COMMON_DATA, which lacks shipId.
    common_data = ["id", "accountDBID", "name", "teamId", "realm", "dogTag", "isAlive"]
    assert not _is_valid_wire_map(common_data)


def test_load_key_maps_uses_valid_json(tmp_path):
    players = sorted(_FALLBACK_PLAYER_KEY_MAP.values())
    bots = sorted(_FALLBACK_BOT_KEY_MAP.values())
    entity_defs = _write_keymaps(tmp_path, {"player_keys": players, "bot_keys": bots})

    pmap, bmap = _load_key_maps(entity_defs)

    assert pmap == dict(enumerate(players))
    assert bmap == dict(enumerate(bots))


def test_load_key_maps_falls_back_on_group_format(tmp_path):
    # The build-12668706 server-side group schema: short player_keys (COMMON_DATA)
    # and a bot_keys list with duplicate field names.
    group_format = {
        "player_keys": ["id", "accountDBID", "name", "teamId", "realm", "dogTag", "isAlive"],
        "bot_keys": [
            "id", "accountDBID", "name", "teamId", "realm", "dogTag", "isAlive",
            "accountDBID", "clanID", "clanID", "clanTag",
        ],
    }
    entity_defs = _write_keymaps(tmp_path, group_format)

    pmap, bmap = _load_key_maps(entity_defs)

    assert pmap == _FALLBACK_PLAYER_KEY_MAP
    assert bmap == _FALLBACK_BOT_KEY_MAP


def test_load_key_maps_falls_back_without_gamedata():
    pmap, bmap = _load_key_maps(None)
    assert pmap == _FALLBACK_PLAYER_KEY_MAP
    assert bmap == _FALLBACK_BOT_KEY_MAP


# ---------------------------------------------------------------------------
# Build 13699633 (patch 15.11): the wire record grew two fields and the
# gamedata pipeline shipped a corrupt map at the same time.
#
# 15.9 added ``shipFrags`` and 15.10 added ``crewConfigDump``; both sort below
# ``shipId`` / ``crewParams``, so every index above them shifted. The 15.11
# gamedata dropped ``name`` (it is a duplicate ``isHidden`` in COMMON_DATA),
# so the loader rejected the JSON and fell back to the 38-key table — which
# put ``shipComponents`` (a dict) on index 32 where ``shipConfigDump`` used
# to be, and parse_ship_config died with
# "TypeError: a bytes-like object is required, not 'dict'".
# ---------------------------------------------------------------------------

import pickle  # noqa: E402

import pytest  # noqa: E402

from wows_replay_parser.roster import (  # noqa: E402
    _WIRE_KEY_LAYOUTS,
    _candidate_key_maps,
    _select_key_maps,
)
from wows_replay_parser.ship_config import parse_ship_config  # noqa: E402

# A real 15.11 player record, reduced to the fields the selector checks.
_15_11_PLAYERS = [
    (268602784, "pecos25", 4184782160),
    (268530593, "oldof58", 4290721776),
]
_15_11_BOTS = [(268395072, ":Sherman:", 4185863920)]


def _encode(records, keys):
    """Serialize records the way the client does: (index, value) tuples."""
    out = []
    for account_id, name, ship_params_id in records:
        values = {"id": account_id, "name": name, "shipParamsId": ship_params_id}
        out.append([(i, values.get(k, 0)) for i, k in enumerate(keys)])
    return pickle.dumps(out, protocol=2)


def _vehicles(*record_groups):
    return [
        {"id": aid, "name": name, "shipId": spid, "relation": 1}
        for group in record_groups
        for aid, name, spid in group
    ]


def test_layouts_are_sorted_and_complete():
    """Each layout must be the alphabetical, deduplicated client wire list."""
    for label, players, bots in _WIRE_KEY_LAYOUTS:
        assert players == sorted(players), label
        assert bots == sorted(bots), label
        assert _is_valid_wire_map(players), label
        assert _is_valid_wire_map(bots), label
        # Bots carry no avatar/pre-battle state, but share everything else.
        assert set(bots) < set(players), label


def test_newest_layout_is_first():
    sizes = [len(players) for _, players, _ in _WIRE_KEY_LAYOUTS]
    assert sizes == sorted(sizes, reverse=True)


@pytest.mark.parametrize(
    "label,players,bots", _WIRE_KEY_LAYOUTS, ids=[x[0] for x in _WIRE_KEY_LAYOUTS],
)
def test_select_key_maps_recovers_every_known_layout(label, players, bots):
    """The right layout wins against all the others, for every era."""
    pmap, bmap = _select_key_maps(
        _encode(_15_11_PLAYERS, players),
        _encode(_15_11_BOTS, bots),
        _vehicles(_15_11_PLAYERS, _15_11_BOTS),
        _candidate_key_maps(None),
    )
    assert pmap == dict(enumerate(players)), label
    assert bmap == dict(enumerate(bots)), label


def test_select_key_maps_outvotes_corrupt_gamedata_json(tmp_path):
    """A corrupt arena_key_maps.json must not shift the roster.

    Build 13699633 shipped exactly this: ``name`` replaced by a second
    ``isHidden``, which dedupes to a 30-key list.
    """
    players, bots = _WIRE_KEY_LAYOUTS[0][1], _WIRE_KEY_LAYOUTS[0][2]
    corrupt = [k for k in players if k != "name"]
    entity_defs = _write_keymaps(
        tmp_path, {"player_keys": corrupt, "bot_keys": corrupt},
    )

    pmap, bmap = _select_key_maps(
        _encode(_15_11_PLAYERS, players),
        _encode(_15_11_BOTS, bots),
        _vehicles(_15_11_PLAYERS, _15_11_BOTS),
        _candidate_key_maps(entity_defs),
    )

    assert pmap == dict(enumerate(players))
    assert bmap == dict(enumerate(bots))


def test_select_key_maps_keeps_first_candidate_when_nothing_matches(caplog):
    """An unknown future layout warns instead of silently picking garbage."""
    future = sorted([*_WIRE_KEY_LAYOUTS[0][1], "aaaNewField"])
    candidates = _candidate_key_maps(None)

    with caplog.at_level("WARNING"):
        pmap, _ = _select_key_maps(
            _encode(_15_11_PLAYERS, future),
            b"",
            _vehicles(_15_11_PLAYERS),
            candidates,
        )

    assert pmap == candidates[0][1]
    assert "No arena key map matched the JSON header" in caplog.text


def test_parse_ship_config_rejects_non_binary_input():
    """A misaligned key map must not crash the parse (dict lands here)."""
    assert parse_ship_config({"artillery": {}, "abilities": {}}) is None
