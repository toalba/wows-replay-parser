"""Parser for SHIP_CONFIG binary blobs from onArenaStateReceived.

The shipConfigDump field in the arena state pickle carries each player's
full ship loadout: equipped modules (Units), upgrades (Modernizations),
signal flags (Exteriors), consumables (Abilities) and more.

Wire format::

    version(u32) + shipParamsId(u32) + numEntries(u32) + entries(u32 * N)

The entries array is a flat run of u32s consumed by a chain of readers in
a fixed order, each pulling as many values as it needs. There is no
framing, no length prefix per section and no terminator, so one
miscounted section silently corrupts everything after it.

Layout, recovered from ``ShipSlots`` in the 15.11 client bytecode
(``initSlotsFromCompactDescr`` and the per-system ``initFromCompactDescr``
overrides)::

    unitsCount                      # == len(UNIT_TYPE_NAMES)
    unitId * unitsCount
    externalConfigId                # single value, NOT a section
    ModernizationSlots              # see the two layouts below
    ExteriorSlots:
        count ; exteriorId * count
        autoBuy
        colorSchemeCount ; (key, value) * colorSchemeCount
        killTagCount ; (key, value) * killTagCount     # ExteriorStateKeeper
    AbilitySlots:   count ; abilityId * count          # <- the consumables
    EnsignSlots:    count ; ensignId * count
    EcoboostSlots:  count ; ecoboostId * count ; autoBuy
    BattleCardSlots: count ; cardId * count
    VisualCustomizationSlots: count ; id * count
    navalFlagId

``allSlotSystems`` order is taken from ``ShipSlots.__init__``; the
consumables sit third, behind two variable-length sections, which is why
getting Modernizations or Exteriors wrong empties them.

**Two modernization layouts exist.** Up to 15.9 a slot was a single id.
15.10 changed it to ``itemId + extraCount + allowedId * extraCount``:
the "allowed items" list the client uses to populate the slot's dropdown.
Reading 15.10+ data with the old shape captures ``extraCount`` as a
modernization id and then desynchronises; by 15.11 the drift reached the
exterior count, which read as 4 253 208 496.

Nothing in the blob states which layout it uses, so both are tried and the
one that consumes the entry array *exactly* wins. That check is strong:
across 66 real blobs from three patches, the correct layout always landed
exactly on the end and the wrong one never did.

Unit type indices (from ShipConfigConstants.UNIT_TYPE_NAMES)::

    0=hull, 1=engine, 2=fireControl, 3=flightControl, 4=fighter,
    5=torpedoBomber, 6=diveBomber, 7=skipBomber, 8=artillery,
    9=torpedoes, 10=primaryWeapons, 11=secondaryWeapons,
    12=abilities, 13=sonar
"""

from __future__ import annotations

import logging
import struct
from dataclasses import dataclass, field

log = logging.getLogger(__name__)

# A count larger than this means we are reading a GameParams id as if it
# were a length, i.e. the walk has already desynchronised. Real sections
# are small: the largest seen in practice is 15 units and 10 exteriors.
_MAX_SECTION = 256

_LAYOUT_FLAT = "flat"          # <= 15.9: one id per modernization slot
_LAYOUT_EXTENDED = "extended"  # >= 15.10: id + extraCount + allowed ids

# Newest first: most replays in circulation are on the current layout.
_LAYOUTS = (_LAYOUT_EXTENDED, _LAYOUT_FLAT)


@dataclass
class ShipConfig:
    """Parsed ship configuration from a replay."""

    ship_params_id: int = 0
    units: list[int] = field(default_factory=list)
    modernizations: list[int] = field(default_factory=list)
    exteriors: list[int] = field(default_factory=list)
    consumables: list[int] = field(default_factory=list)


@dataclass
class _Walk:
    """Result of walking the entry array with one candidate layout."""

    consumed: int
    units: list[int]
    modernizations: list[int]
    exteriors: list[int]
    consumables: list[int]


class _OverrunError(Exception):
    """The walk ran off the end, or read an implausible section length."""


class _Cursor:
    __slots__ = ("vals", "i")

    def __init__(self, vals: list[int]) -> None:
        self.vals = vals
        self.i = 0

    def u32(self) -> int:
        if self.i >= len(self.vals):
            raise _OverrunError("ran off the end of the entry array")
        val = self.vals[self.i]
        self.i += 1
        return val

    def count(self) -> int:
        n = self.u32()
        if n > _MAX_SECTION:
            raise _OverrunError(f"implausible section length {n}")
        return n

    def ids(self, n: int) -> list[int]:
        return [self.u32() for _ in range(n)]

    def skip(self, n: int) -> None:
        for _ in range(n):
            self.u32()


def _walk_sections(vals: list[int], layout: str) -> _Walk | None:
    """Walk the entry array once with *layout*; None if it does not fit.

    Zeros are kept out of the id lists: an empty slot is serialised as 0,
    and callers want equipped items, not slot cardinality.
    """
    cur = _Cursor(vals)
    try:
        units = cur.ids(cur.count())

        cur.u32()  # externalConfigId — a value, not a section

        mods: list[int] = []
        for _ in range(cur.count()):
            mods.append(cur.u32())
            if layout == _LAYOUT_EXTENDED:
                cur.skip(cur.count())  # allowed-item ids for the slot UI

        exteriors = cur.ids(cur.count())
        cur.u32()                        # auto-buy
        cur.skip(cur.count() * 2)        # colour schemes, key/value
        cur.skip(cur.count() * 2)        # kill tags, key/value

        consumables = cur.ids(cur.count())

        cur.skip(cur.count())            # ensigns
        cur.skip(cur.count())            # ecoboosts
        cur.u32()                        # ecoboost auto-buy
        cur.skip(cur.count())            # battle cards
        cur.skip(cur.count())            # visual customisation

        cur.u32()                        # navalFlagId
    except _OverrunError:
        return None

    return _Walk(
        consumed=cur.i,
        units=[v for v in units if v != 0],
        modernizations=[v for v in mods if v != 0],
        exteriors=[v for v in exteriors if v != 0],
        consumables=[v for v in consumables if v != 0],
    )


def _units_only(vals: list[int]) -> list[int]:
    """Units alone, read before any section whose shape can drift."""
    try:
        cur = _Cursor(vals)
        return [v for v in cur.ids(cur.count()) if v != 0]
    except _OverrunError:
        return []


def parse_ship_config(raw: bytes | str) -> ShipConfig | None:
    """Parse a shipConfigDump blob into a ShipConfig.

    Args:
        raw: The raw bytes (or latin-1 encoded string) from the
            onArenaStateReceived pickle.

    Returns:
        Parsed ShipConfig, or None if the blob is not a ship config at all.
        A blob whose section layout is not recognised still returns a
        ShipConfig carrying ``ship_params_id`` and ``units`` — both are read
        before the first section that can drift — with the rest left empty
        and a warning logged. Returning half the truth beats returning
        values read at the wrong offsets.
    """
    if isinstance(raw, str):
        raw = raw.encode("latin-1")

    if not isinstance(raw, (bytes, bytearray)):
        # A non-binary value here means the arena-state key map is misaligned
        # and we are looking at some other field (shipComponents is a dict).
        # Report it rather than crashing the whole parse — roster.py validates
        # its key map against the JSON header and logs the real cause.
        log.warning(
            "shipConfigDump is %s, not bytes — arena key map is misaligned",
            type(raw).__name__,
        )
        return None

    if len(raw) < 12:
        return None

    version, ship_params_id, num_entries = struct.unpack_from("<III", raw, 0)
    if version != 1 or len(raw) < 12 + num_entries * 4:
        return None

    vals = list(struct.unpack_from(f"<{num_entries}I", raw, 12))

    for layout in _LAYOUTS:
        walk = _walk_sections(vals, layout)
        # Exact consumption is the whole validation: the blob has no
        # terminator, so "ended precisely on the last entry" is the only
        # evidence that every section in between had the right shape.
        if walk is not None and walk.consumed == num_entries:
            return ShipConfig(
                ship_params_id=ship_params_id,
                units=walk.units,
                modernizations=walk.modernizations,
                exteriors=walk.exteriors,
                consumables=walk.consumables,
            )

    log.warning(
        "shipConfigDump (ship %s, %d entries) matches no known section "
        "layout — the wire format has probably changed again. Keeping units "
        "and dropping the rest; consumables and modernizations will be empty.",
        ship_params_id,
        num_entries,
    )
    return ShipConfig(ship_params_id=ship_params_id, units=_units_only(vals))
