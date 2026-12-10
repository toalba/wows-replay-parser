# Changelog

All notable changes to `wows-replay-parser` are documented here.

## [Unreleased]

### Fixed
- **`ShipConfig.consumables` was always empty, and 15.10+ also lost
  modernizations and exteriors.** `shipConfigDump` is a flat run of u32s
  read by a chain of section readers in a fixed order, with no framing, so
  one miscounted section corrupts everything after it. Three things were
  wrong:
  - The value after the units array is `externalConfigId`, a single value,
    not an empty "reserved" section. It happened to consume one slot either
    way while it was zero, which is why this stayed hidden.
  - Patch 15.10 changed a modernization slot from a single id to
    `itemId + extraCount + allowedId * extraCount`. Reading it flat captured
    `extraCount` as a modernization id and desynchronised the rest; by 15.11
    the drift reached the exterior count, which read as 4 253 208 496.
  - The exterior section's trailing data was incomplete: after the auto-buy
    flag and colour-scheme pairs there is an `ExteriorStateKeeper` kill-tag
    map (count + key/value pairs), and after the consumables come ensigns,
    ecoboosts (with their own auto-buy flag), battle cards, visual
    customisation and the naval flag id.

  The layout was recovered from `ShipSlots` in the 15.11 client bytecode.
  Both modernization shapes are now tried and the one that consumes the
  entry array *exactly* is used — verified against 66 real blobs from
  patches 15.9, 15.10 and 15.11, where the correct shape always landed
  exactly on the end and the wrong one never did. A blob matching no known
  layout now keeps `ship_params_id` and `units` (both read before any
  section that can drift), empties the rest and logs a warning, instead of
  silently returning values read at the wrong offsets.

## [0.1.7] — 2026-12-09

### Fixed
- **Patch 15.11 rosters no longer crash (or decode silently shifted).**
  `parse_replay()` on a build-13699633 replay died with
  `TypeError: a bytes-like object is required, not 'dict'` in
  `parse_ship_config`.

  Two things moved at once. The client wire record for
  `onArenaStateReceived` gained `shipFrags` in 15.9 and `crewConfigDump` in
  15.10; both sort below `shipId`/`crewParams` in the alphabetical key list,
  so every index above them shifted (38 → 39 → 40 player keys, 28 → 29 → 30
  bot keys). Separately, the 15.11 gamedata shipped an unusable
  `arena_key_maps.json` — `name` is replaced by a duplicate `isHidden` and
  the whole `AVATAR_DATA` group is missing — so the loader correctly
  rejected it and fell back to the hardcoded table, which still described
  the 15.8 layout. Index 32 then pointed at the dict-valued
  `shipComponents` instead of `shipConfigDump`, and the crash followed.
  Everything else was quietly wrong too: `teamId` read `skinId`, `name`
  read `playerMode`, and header matching found nothing.

  The hardcoded table is replaced by `_WIRE_KEY_LAYOUTS`, the three known
  client layouts transcribed from gamedata builds that shipped a *valid*
  map (13187581, 13357625, 13533378). The layout is now **chosen by
  checking the decode against the replay's own JSON header** rather than
  trusted: `_select_key_maps` scores each candidate on `id`, `name` and
  `shipParamsId` — three fields at low, middle and high indices, so any
  shift anywhere drives the score to zero — and the gamedata-derived map
  competes on the same footing. A layout nobody recognises now logs a
  warning naming the problem instead of producing a plausible-looking
  roster.

  Verified against 25 replays spanning builds 11791718–13699633: every
  player name matches the JSON header and every `shipConfigDump` decodes.

  `parse_ship_config` also returns `None` instead of raising when handed a
  non-binary value, so a future layout change degrades to a missing loadout
  rather than a failed render.

## [0.1.6] — 2026-11-18

### Fixed
- **Patch 15.10 battle results are decoded against the right schema.**
  15.10 (build 13533378) inserted 12 columns into the vehicle-result tuple,
  growing the `playersPublicInfo` row from 538 to 550 elements. Every field
  from index 66 on shifted, reaching a flat +12 by index 270 — so `damage`
  moved 426 → 438 and the ribbon counter block moved 481 → 493. The decoder
  read the old offsets and returned plausible-looking nonsense: zero damage
  and zero base XP for every player, and ribbon tallies off by 12 slots.
  Nothing failed loudly, because the only guards anywhere tested for a row
  that got *shorter*.

  The schema is now selected by row width, and the ribbon base is derived
  from it (`len(schema) + RIBBON_TAIL_GAP`) instead of hardcoded. The 15.10
  tuple was recovered from the client bytecode (`scripts/m99f8902c.pyc`) and
  is asserted equal to it; 15.9 (`scripts/m865ba929.pyc`) dumped identical
  to the existing tuple, confirming 15.10 is the only break. The twelve
  additions are `shots_phaser_laser{,_splash}`, `hits_phaser_laser_splash`,
  `received_hits_phaser_laser{,_splash}`, `damage_phaser_laser_splash`,
  `damage_event_3`, `received_damage_event_3`,
  `received_damage_phaser_laser{,_splash}`, `damage_shields` and
  `received_damage_shield`.

  Verified on real 15.10 replays against ground truth independent of the
  BattleResults schema: `PlayerInfo.max_health` from arena state (exact for
  every player), summed live `DamageEvent`s (several players exact), and the
  live ribbon stream (12/12 and 6/6 ribbon ids at base 493; 0/12 and 0/6 at
  481).

### Added
- `PlayerBattleResult.schema` / `.schema_known`. An unrecognised row width
  no longer decodes silently: it logs a warning, flags the row, and
  suppresses ribbon counts, so consumers can degrade instead of publishing
  figures the parser cannot vouch for.
- `schema_for_row_length()`, `CLIENT_PUBLIC_RESULT_FIELDS_15_10`,
  `VEH_BASE_RESULT_FIELDS_15_10`, `RIBBON_TAIL_GAP`.

### Deprecated
- `RIBBON_COUNT_BASE_INDEX` — the pre-15.10 constant, kept for
  compatibility. Hardcoding it is the bug; use the schema-derived base.

## [0.1.5] — 2026-11-06

### Fixed
- **Nested-property structures are no longer shared between gamedata
  versions.** `_resolve_type_structure` memoized into a module-global dict
  keyed by type name alone, ignoring the `AliasRegistry` it was handed. A
  type name describes a different field layout in each patch, so in a
  process that parsed replays from two patches the first one seen answered
  for all later ones, and nested-property updates were routed down the wrong
  field path. Visible symptom: `BattleState.team_scores` frozen at the
  opening score for the whole match (the live `missions.teamsScore[*].score`
  updates were dropped) while everything else decoded correctly, since only
  nested properties were affected. The memo now lives on the
  `AliasRegistry`, so its lifetime is the gamedata version.
- **`PacketDecoder` instances are no longer leaked.** `_find_array_paths`
  was decorated with `functools.lru_cache`, which puts `self` in the cache
  key and keeps the cache on the function object — so every decoder ever
  constructed stayed reachable, pinning its entity registry and schema
  builder. Measured at ~40 MB retained per parse, which OOM-killed
  long-lived worker processes. Now memoized per decoder instance.
- **`__version__` matches the packaged version again** — it had been stuck
  at "0.1.0" since 0.1.0, so installs self-reported the wrong version. A
  test now pins it to `pyproject.toml`.

### Notes
- Both cache defects only bite processes that parse more than one replay,
  which is why single-shot CLI use never showed them and long-lived render
  workers did.

## [0.1.4] — 2026-08-18

### Changed
- **`merge_replays()` canonically orders the pair** — the replay whose
  recording player is on team 0 becomes `replay_a` regardless of argument
  order. Dual-perspective renders previously colored replay A's team green
  (ship icons, HP bars, consumable circles derive from replay A's
  recorder-relative `relation`), while capture points, HUD, and rosters color
  by raw team id (team 0 = green) — so passing the team-1 recorder's file
  first produced contradictory team colors. The order is kept unchanged when
  a recorder cannot be identified or both recorders share a team.

## [0.1.3] — 2026-08-13

### Fixed
- **Arena roster crash on patch 15.5 (build 12668706)** — `onArenaStateReceived`
  decoding crashed with `TypeError: int() argument must be a string, a
  bytes-like object or a real number, not 'list'` while building the roster.
  The wows-gamedata pipeline changed `arena_key_maps.json` to a *server-side*
  group schema: `player_keys` became the 7-field `COMMON_DATA` group (missing
  `shipId`/`name`/…) and `bot_keys` concatenated groups with duplicate field
  names (`accountDBID`, `clanID`, …). `_load_key_maps` sorted and indexed those
  blindly, shifting every field — `clanID` landed on the list-typed
  `crewParams`. The client wire format is unchanged (players still 38 fields,
  bots 28, alphabetical), so `_load_key_maps` now validates the JSON (rejecting
  duplicate names and maps missing sentinel fields) and falls back to the
  hardcoded maps when it isn't a usable client wire map. Also fixes the
  field-misalignment behind the "wrong names on ships" roster bug on 15.5.
  The same misalignment has a second signature on the build-13015811 gamedata
  tag, where `player_keys` is a 31-field list missing
  `accountDBID`/`id`/`name`/`teamId` (plus a duplicate `keyTargetMarkers`):
  sorted index 3 becomes `clanColor` while wire key 3 holds `camouflageInfo`,
  crashing with `not 'CamouflageInfo'`. Both are rejected by the new validation.

## [0.1.2] — 2026-04-27

### Fixed
- **Buff zone state asymmetry** — `state.buff_zones` no longer includes
  type==6 InteractiveZones that haven't spawned yet. `_build_buff_zones()`
  now gates on entity presence in the live `all_state` snapshot (mirroring
  `_build_capture_points`); the previous `is_entity_in_aoi` check returned
  True for never-yet-created entities and surfaced all 14 Arms Race buff
  drops at t=0 instead of at their actual ~48s/168s/289s/409s/528s spawn
  times.
- **Buff zones leaking into `state.battle.capture_points`** — the Stage 3.6
  split moved type==6 zones into `state.buff_zones` but `_build_capture_points`
  never filtered `_buff_zone_ids` (only `_weather_zone_ids`). Buff drops were
  showing up in both collections; downstream consumers iterating
  `capture_points` were rendering them as full cap circles. Now skipped
  symmetrically with weather zones.
- **M-3: Ribbon init-burst anomaly** — `extract_recording_player_ribbons()` now
  tracks per-array-slot state (`ribbons[i]` indexed) instead of folding by
  ribbonId. Each slot's ribbonId is locked at first sighting; subsequent
  leaf-set `ribbons[i].ribbonId` ops on the same slot are ignored. Root cause:
  in a subset of replays the server rewrites slot 0's ribbonId through a
  cycle of values at match start (observed `15 → 2 → … → 10` in two of eight
  Chapaev CB replays), producing phantom `BOMB/PLANE/CRIT/...` events and
  misattributing the real MAIN_CALIBER_PENETRATION count to BASE_CAPTURE.
  Cross-checked against all 8 Chapaev CBs: wire sums now match
  `battle_results().own_result.ribbon_counts()` exactly. Regression test:
  `tests/test_ribbons.py::test_ignores_ribbon_id_leaf_set_burst`.

### Added
- **Gamedata auto-sync** — `sync_gamedata()` checks out the correct git tag matching the replay's game version
  - Falls back to closest version tag when exact tag is missing (smallest absolute build-ID delta)
  - SSH URL for gamedata repo clone
  - Dirty-repo detection: refuses checkout if tracked files have uncommitted changes
  - Increased git timeouts for cross-filesystem setups (WSL over `/mnt/c/`)
- **Airstrike params_id preservation** — `activateAirSupport` no longer overwrites the real `params_id`/`team_id` from `receive_addMinimapSquadron`
- **BattleResults decoder** (`battle_results.py`) — decodes the post-match 0x22 packet into a typed `BattleResults` with per-player stats, battle metadata, and own-player private economics
  - 466-field `CLIENT_PUBLIC_RESULTS` schema (PLAYER_INFO 20 + VEH_BASE_RESULTS 446) extracted via Stage-1..4 decompilation of obfuscated `scripts/m0b4b170b.pyc` (aka `BattleResultsShared`) on build 12267945
  - `PlayerBattleResult.stat(name)` named-field lookup + `.raw` / `.extra` for unmapped tail slots
  - `PlayerBattleResult.ribbon_count(ribbon_id)` / `.ribbon_counts()` read the authoritative end-of-match ribbon tallies from `raw[481 + ribbon_id]` — the server's `incomeRibbon.count` post-popup-expiry
- **Ribbon popup coalescing** — `replay.recording_player_ribbon_popups()` merges same-type ribbon events within the client's `LIFE_TIME=6.0s` window to match on-screen popups, reverse-engineered from `RibbonSystem.__updateTempEntity` in `scripts/m102f8b9c/RibbonSystem.pyc`
- **`RibbonEvent.count`** field — delta for the wire update (popup `x N` badge)
- **Three new ribbon IDs** — 57 `WAVE`, 58 `TORPEDO_PHOTON`, 59 `SHIELD`

### Changed
- **Ribbon extraction semantics** — `recording_player_ribbons()` now emits **one RibbonEvent per server wire update** (matching `Avatar.gRibbon.fire()` invocations) instead of `delta` events per snapshot, fixing over-count on replays with counter resets
- **Ribbon wire-id names** corrected: 39-41 renamed `ACOUSTIC_HIT_*` → `ACOUSTIC_HIT_VEHICLE_*`; 55 renamed `MISSILE_HIT` → `MISSILE`

### Removed
- **`derive_ribbons()`** — the hit-event-inferred ribbon path is removed; ribbons are now exclusively server-authoritative from `privateVehicleState.ribbons`. Also removed the vestigial `RibbonEvent.derived` flag, `RIBBON_DISPLAY_NAMES` dict, and per-id convenience constants (`RIBBON_MAIN_CALIBER`, etc.) that only existed to serve the deleted function.

## [0.1.0] — 2026-04-02

### Added
- **Full replay parsing** — parse `.wowsreplay` files with complete state tracking (positions, properties, events)
- **State query API** — `state_at(t)` for random access, `iter_states()` for O(delta) sequential access (24x faster)
- **100% method decode** — deterministic method ID resolution from `.def` files via sort_size stable sort with depth-first interface merge order
- **Auto-detect method IDs** — runtime refinement by observing packet payloads (fixed-size matching, trial-parse, semantic validation, elimination)
- **Self-player tracking** — position via `PLAYER_ORIENTATION` packets, team detection from `ENTITY_CREATE` state data
- **27 packet types** decoded — all known BigWorld packet types including entity methods, property updates, position, nested properties
- **Nested property decoder** — handles deep updates, array slices, and speculative array-length decoding
- **65 event types** — damage, kills, ribbons, consumables, capture points, chat, vision, aircraft, scores, and more
- **37 model fields** exposed across PlayerInfo, ShipState, BattleState, DamageEvent, etc.
- **6 API methods** — `parse_replay()`, `state_at()`, `iter_states()`, `position_at()`, `events`, `packets`
- **Squadron and airstrike tracking** — CV squadrons (controllable) and airstrike planes in GameState
- **SmokeScreenState and BuildingState** — smoke puff positions and building entities tracked
- **Capture zone inline state** — hardened decoding of capture point progress from BattleLogic
- **DamageEvent fields** — `attacker_id` and `damage_type` populated from decoded BLOB args
- **Server-authoritative ribbon API** — recording player ribbon counts from `receiveDamageStat`
- **Auto-decode BLOBs** — all known `implementedBy` BLOBs and plain BLOB args decoded at parse time
- **SHIP_CONFIG binary decoder** — full ship loadout parsing (modules, consumables, skills, camos)
- **CLI export** — `wows-export` command for structured JSON output with optional state snapshots
- **Clan color extraction** — `clan_color` field from `onArenaStateReceived` into PlayerInfo
- **Consumable calc module** — `compute_effective_reloads()` for cooldown computation from GameParams
- **LearnedSkills decoding** — commander skill tree parsing with correct ship type index order
- **Gamedata disk cache** — schema caching and copy-on-write snapshots for performance
- **Blowfish optimization** — bulk ECB + struct XOR chain (9x faster decrypt)

### Fixed
- Team ID in PlayerInfo derived from relation field (not raw packet data)
- ShipState.team_id injected from roster into tracker + snapshots
- Only ships with position data included in `state_at()`/`iter_states()`
- Parser traps: MinimapVisionInfo, NonVolatilePosition, death position cache
- `iter_states()` no longer uses stale end-of-match state as starting point
- Container mutation no longer corrupts history; `position_at()` no longer returns future positions
- Nested property decoder handles array slices and missing properties correctly
- Airstrike team_id derived from own Vehicle, not Avatar
- ShipConfigParser wire format corrected
- `implementedBy` parser fixes for tracker compatibility
- Snapshot shallow-copy bug: deep-copy mutable property values
- 1-based entity type_idx mapping from entities.xml
- Fix `learnedSkills` ship type index order to alphabetical
- Stale test: `position_at()` returns None before first recorded position
