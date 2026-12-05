# SPDX-FileCopyrightText: 2026 PCSX2 agent-debug fork contributors
# SPDX-License-Identifier: MIT
"""Configuration provenance (0.10.0): what a recording was made under, and
whether an instance (or another recording) is the same machine.

PCSX2 changes emulation per setting (speed hacks, clamp and rounding modes,
renderer) and per game (the game database's fixes).  The engine reports the
configuration in force as flat keys with one fingerprint (`config`), and
writes it into every recording:

  * a frame store's run.json: `config` {fingerprint, keys, reference}, `game`
  * `<state>.p2s.json` next to a state saved with `state_save`
  * `<log>.json` next to an input log

    from pcsx2dbg import provenance
    rec = provenance.recorded("capture_dir")        # or a .p2s / input log path
    chk = provenance.check(client, rec)             # {same, differing:[{key, recorded, now}], warning?}
    provenance.diff(rec_a, rec_b)                    # two recordings

Offline apart from `check`.  A recording made before 0.10.0 has no provenance:
`recorded()` returns None and `check()` says so (`recorded: False`).
"""
from __future__ import annotations

import json
from pathlib import Path


def recorded(path) -> dict | None:
    """The provenance of a recording: a frame store folder (run.json), a state
    file or an input log (`<path>.json`), or such a .json itself.
    {config: {fingerprint, keys, reference}, game: {serial, crc, external_writes}, source} or None."""
    p = Path(path)
    cand = [p / "run.json"] if p.is_dir() else ([p] if p.suffix == ".json" else [Path(str(p) + ".json")])
    for c in cand:
        try:
            j = json.loads(c.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        cfg = j.get("config")
        if isinstance(cfg, dict) and isinstance(cfg.get("keys"), dict):
            return {"config": cfg, "game": j.get("game"), "source": str(c),
                    "server_version": j.get("server_version") or (j.get("emulator") or {}).get("server_version")}
    return None


def diff_keys(a: dict, b: dict) -> list[dict]:
    """[{key, a, b}] for every key whose value differs or that only one side has."""
    out = []
    for k in sorted(set(a) | set(b)):
        if a.get(k) != b.get(k):
            out.append({"key": k, "a": a.get(k, "(absent)"), "b": b.get(k, "(absent)")})
    return out


def diff(rec_a: dict | None, rec_b: dict | None) -> dict:
    """Two recordings: {comparable, same, differing: [{key, a, b}], game_same}."""
    if not rec_a or not rec_b:
        return {"comparable": False, "same": None, "differing": [],
                "note": "a recording made before 0.10.0 carries no configuration: nothing to compare"}
    d = diff_keys(rec_a["config"]["keys"], rec_b["config"]["keys"])
    ga, gb = rec_a.get("game") or {}, rec_b.get("game") or {}
    return {"comparable": True, "same": not d, "differing": d,
            "game_same": (ga.get("serial"), ga.get("crc")) == (gb.get("serial"), gb.get("crc"))}


def live(client) -> dict:
    """The running instance's configuration, shaped like recorded()."""
    r = client.call("config")
    g = (client.call("hello").get("game") or {})
    return {"config": r["config"], "game": {"serial": g.get("serial"), "crc": g.get("crc"),
                                            "external_writes": r.get("external_writes")}, "source": "live"}


def check(client, rec: dict | None) -> dict:
    """A recording against the running instance: {recorded, same, differing:
    [{key, recorded, now}], game_same, warning?}.  An engine before 0.10.0 has
    no `config` command: {recorded, same: None, warning}."""
    if rec is None:
        return {"recorded": False, "same": None, "differing": [],
                "warning": "the recording carries no configuration (made before 0.10.0): it cannot be checked "
                           "against this instance"}
    try:
        now = live(client)
    except Exception as e:      # noqa: BLE001  (an older engine answers "unknown command")
        return {"recorded": True, "same": None, "differing": [],
                "warning": f"this engine does not report its configuration ({e}): update it to 0.10.0"}
    d = [{"key": x["key"], "recorded": x["a"], "now": x["b"]}
         for x in diff_keys(rec["config"]["keys"], now["config"]["keys"])]
    g, n = rec.get("game") or {}, now["game"]
    game_same = not g or (g.get("serial"), g.get("crc")) == (n.get("serial"), n.get("crc"))
    out = {"recorded": True, "same": not d and game_same, "differing": d, "game_same": game_same,
           "recorded_fingerprint": rec["config"].get("fingerprint"), "fingerprint": now["config"].get("fingerprint")}
    if not game_same:
        out["warning"] = (f"the recording was made on another game or disc ({g.get('serial')} {g.get('crc')}; "
                          f"this instance runs {n.get('serial')} {n.get('crc')})")
    elif d:
        out["warning"] = ("this instance's configuration differs from the recording's (" +
                          ", ".join(x["key"] for x in d) + "): it is a different machine, a replay may not be exact")
    return out
