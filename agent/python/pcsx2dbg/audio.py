# SPDX-FileCopyrightText: 2026 PCSX2 agent-debug fork contributors
# SPDX-License-Identifier: MIT
"""Reader/analyser for the emulated-time audio tap (audio_tap): a 48 kHz s16
stereo WAV plus <wav>.marks (sample index at every vsync start).

Agents cannot listen, so: per_vsync() = sample count, RMS per channel and peak
for every vsync; analyse() = a summary (peak, silence, onsets = vsyncs whose RMS
jumps above a threshold, the loudest vsync); write_per_vsync() = the per-vsync
rows as a CSV file.
"""
from __future__ import annotations

import array
import math
import struct
from pathlib import Path


class AudioTap:
    def __init__(self, wav):
        self.wav = Path(wav)
        raw = self.wav.read_bytes()
        if raw[:4] != b"RIFF" or raw[8:16] != b"WAVEfmt ":
            raise ValueError(f"not a WAV: {self.wav}")
        self.rate = struct.unpack_from("<I", raw, 24)[0]
        data_len = struct.unpack_from("<I", raw, 40)[0]
        self.pcm = array.array("h")
        self.pcm.frombytes(raw[44:44 + data_len] if data_len else raw[44:])
        self.frames = len(self.pcm) // 2
        self.marks = []
        mp = Path(str(self.wav) + ".marks")
        if mp.exists():
            m = mp.read_bytes()
            self.c0 = struct.unpack_from("<Q", m, 16)[0]
            for o in range(32, len(m) - 31, 32):
                vs, tk, ee, iop, idx = struct.unpack_from("<IIQQQ", m, o)
                self.marks.append({"vsync": vs, "tick": tk, "ee_cycle": ee, "iop_cycle": iop, "sample": idx})

    def per_vsync(self) -> list[dict]:
        out = []
        for i, mk in enumerate(self.marks):
            start = mk["sample"]
            end = self.marks[i + 1]["sample"] if i + 1 < len(self.marks) else self.frames
            l = self.pcm[start * 2:end * 2:2]
            r = self.pcm[start * 2 + 1:end * 2:2]
            n = max(1, len(l))
            out.append({"vsync": mk["vsync"], "tick": mk["tick"], "start": start, "samples": end - start,
                        "rms_l": math.sqrt(sum(x * x for x in l) / n), "rms_r": math.sqrt(sum(x * x for x in r) / n),
                        "peak": max((abs(x) for x in self.pcm[start * 2:end * 2]), default=0)})
        return out

    def analyse(self, onset_ratio: float = 4.0, floor: float = 200.0, per: list[dict] | None = None) -> dict:
        """The summary. Keys since 0.6.0: first_sound_vsync, last_sound_vsync,
        loudest_vsync, marks (false: no .marks file, so nothing is per vsync)."""
        per = self.per_vsync() if per is None else per
        onsets, prev = [], 0.0
        for p in per:
            rms = max(p["rms_l"], p["rms_r"])
            if rms > floor and rms > onset_ratio * max(prev, 1.0):
                onsets.append(p["vsync"])
            prev = rms
        sound = [p for p in per if p["peak"] > 0]
        loud = max(per, key=lambda p: max(p["rms_l"], p["rms_r"]), default=None)
        return {"samples": self.frames, "seconds": self.frames / self.rate, "vsyncs": len(per),
                "peak": max((p["peak"] for p in per), default=0), "onsets_vsync": onsets[:200],
                "silent_vsyncs": sum(1 for p in per if p["peak"] == 0),
                "first_sound_vsync": sound[0]["vsync"] if sound else None,
                "last_sound_vsync": sound[-1]["vsync"] if sound else None,
                "loudest_vsync": loud["vsync"] if loud and max(loud["rms_l"], loud["rms_r"]) > 0 else None,
                "marks": bool(self.marks)}

    PER_VSYNC_COLUMNS = ("vsync", "tick", "start", "samples", "rms_l", "rms_r", "peak")

    def write_per_vsync(self, out, per: list[dict] | None = None) -> dict:
        """Writes one CSV row per vsync (PER_VSYNC_COLUMNS; RMS with one decimal)."""
        per = self.per_vsync() if per is None else per
        out = Path(out)
        out.parent.mkdir(parents=True, exist_ok=True)
        lines = [",".join(self.PER_VSYNC_COLUMNS)]
        for p in per:
            lines.append(f"{p['vsync']},{p['tick']},{p['start']},{p['samples']},{p['rms_l']:.1f},{p['rms_r']:.1f},"
                         f"{p['peak']}")
        out.write_text("\n".join(lines) + "\n")
        return {"path": str(out), "rows": len(per), "columns": list(self.PER_VSYNC_COLUMNS)}
