"""Regression tests for the shipConfigDump section layout.

The blob is a flat run of u32s whose sections are read strictly in order,
so a single miscounted section corrupts everything after it. Patch 15.10
changed the modernization slot from one id per slot to
``itemId + extraCount + allowedId * extraCount``, which silently emptied
``consumables`` for every player on 15.10 and 15.11 and, by 15.11, made the
exterior count read as 4.25 billion.

The fixtures are real blobs taken from three replays (patches 15.9, 15.10
and 15.11). The strong assertion is that the walk consumes the entry array
*exactly* — the layout is self-checking, because a wrong section shape
leaves the reader off the end or short of it.
"""
from __future__ import annotations

import base64
import json
import struct
from pathlib import Path

import pytest

from wows_replay_parser.ship_config import (
    _LAYOUT_EXTENDED,
    _LAYOUT_FLAT,
    _walk_sections,
    parse_ship_config,
)

_BLOBS = json.loads(
    (Path(__file__).parent / "data" / "ship_config_blobs.json").read_text()
)
_EXPECTED_LAYOUT = {
    "15.9": _LAYOUT_FLAT,
    "15.10": _LAYOUT_EXTENDED,
    "15.11": _LAYOUT_EXTENDED,
}


def _cases():
    for patch, blobs in _BLOBS.items():
        for i, b64 in enumerate(blobs):
            yield pytest.param(patch, base64.b64decode(b64), id=f"{patch}-{i}")


def _entries(raw: bytes) -> list[int]:
    _, _, n = struct.unpack_from("<III", raw, 0)
    return list(struct.unpack_from(f"<{n}I", raw, 12))


@pytest.mark.parametrize("patch,raw", list(_cases()))
def test_layout_consumes_entries_exactly(patch, raw):
    """The chosen layout must land exactly on the end of the entry array."""
    entries = _entries(raw)
    layout = _EXPECTED_LAYOUT[patch]
    parsed = _walk_sections(entries, layout)
    assert parsed is not None, f"{patch}: correct layout failed to parse"
    assert parsed.consumed == len(entries)


@pytest.mark.parametrize("patch,raw", list(_cases()))
def test_wrong_layout_is_rejected(patch, raw):
    """The other layout must NOT also fit — otherwise selection is a coin flip."""
    entries = _entries(raw)
    wrong = (
        _LAYOUT_FLAT
        if _EXPECTED_LAYOUT[patch] is _LAYOUT_EXTENDED
        else _LAYOUT_EXTENDED
    )
    parsed = _walk_sections(entries, wrong)
    assert parsed is None or parsed.consumed != len(entries), (
        f"{patch}: the wrong layout also fits — the discriminator is useless"
    )


@pytest.mark.parametrize("patch,raw", list(_cases()))
def test_parse_selects_the_right_layout(patch, raw):
    """End to end: parse_ship_config picks the layout without being told."""
    cfg = parse_ship_config(raw)
    assert cfg is not None
    _, ship_params_id, _ = struct.unpack_from("<III", raw, 0)
    assert cfg.ship_params_id == ship_params_id
    assert cfg.units, "units are layout-independent and must always parse"


@pytest.mark.parametrize("patch,raw", list(_cases()))
def test_consumables_are_recovered(patch, raw):
    """The regression that started this: consumables came back empty.

    Every ship in these replays carries at least one consumable (damage
    control is mandatory), so an empty list means the walk is misaligned.
    """
    cfg = parse_ship_config(raw)
    assert cfg is not None
    assert cfg.consumables, f"{patch}: consumables empty — layout misaligned"


def test_modernizations_are_ids_not_counts():
    """15.10/15.11 interleave a small extraCount between real ids.

    Reading the section flat captured that counter as a modernization id;
    every value must now look like a GameParams id, not a slot counter.
    """
    for patch in ("15.10", "15.11"):
        for b64 in _BLOBS[patch]:
            cfg = parse_ship_config(base64.b64decode(b64))
            assert cfg is not None
            for mod_id in cfg.modernizations:
                assert mod_id > 1_000_000, (
                    f"{patch}: {mod_id} is a slot counter, not a modernization id"
                )


def test_rejects_non_binary_input():
    """A dict here means the arena key map is misaligned, not a bad blob."""
    assert parse_ship_config({"not": "bytes"}) is None  # type: ignore[arg-type]


def test_rejects_truncated_and_unknown_version():
    assert parse_ship_config(b"\x01\x00\x00\x00") is None
    bad_version = struct.pack("<III", 2, 123, 0)
    assert parse_ship_config(bad_version) is None


def test_unparseable_blob_keeps_units_and_warns(caplog):
    """A future layout change must degrade loudly, not silently.

    Units and shipParamsId are read before any ambiguous section, so they
    stay trustworthy; everything after is dropped rather than guessed.
    """
    entries = [2, 111, 222, 9_999_999, 4_000_000_000, 4_000_000_001]
    raw = struct.pack("<III", 1, 4242, len(entries)) + struct.pack(
        f"<{len(entries)}I", *entries
    )
    with caplog.at_level("WARNING"):
        cfg = parse_ship_config(raw)
    assert cfg is not None
    assert cfg.ship_params_id == 4242
    assert cfg.units == [111, 222]
    assert cfg.consumables == []
    assert any("layout" in r.message.lower() for r in caplog.records)
