# Exactness ledger

What this fork claims about exactness, determinism and observer effects, what
proves each claim and in which units, and what is not proven. A decompilation
or port project that says "the original does X because the emulator showed
it" should be able to point at a row here. The rule of this page: a label is
not evidence. A sentence in a doc or a comment is a claim; only a check that
would fail if the claim were false counts as proof, and a claim that cannot
be made true is rewritten until it says exactly what holds.

State of this page: engine 0.11.0, after the exactness audit of 2026-12-05
(0.10.0) and the follow-up that took its first open items (0.11.0: saves at
awkward moments, input replay on a game, long horizons, states across
processes, [measured below](#awkward-moments-measured)). Measured on one
machine (Apple M1 Pro, macOS, the x86_64 build under Rosetta 2, base PCSX2
v2.9.217), on the fork's test program, on a BIOS boot and on one commercial
game: from a gameplay state (the audit) and over one scripted run from
power-on (the follow-up). Nothing here was run on Linux, Windows or a native
x86-64 host, on a second game, or with a hardware renderer except where a row
says so, and no emulator test runs in CI: every result is a hand run of a
repository test ([TESTS.md](TESTS.md)). Rerun
`agent/tests/test_exactness.py` and `agent/tests/test_moments.py` with your
own game before you rely on a row for that game.

What "exact" can mean here. PCSX2 is not cycle-accurate hardware emulation:
it runs code in blocks, checks events at block ends and rounds cycle counts
per block ([DETERMINISM.md](DETERMINISM.md)). This page is about a different
property: that the tool **reports the emulated machine without changing it,
and reproduces it**. Whether PCSX2's machine equals the console is outside
this ledger; where a setting moves PCSX2 away from or toward the console, the
[reference configuration](#the-reference-configuration) says which value a
ground-truth capture uses and the recording carries it.

## Summary

| Status | Claims |
|---|---|
| proven | 13 |
| proven with limits | 61 |
| disproved, fixed | 8 |
| disproved, documented | 12 |
| untested | 19 |
| total | 113 |

At 0.10.0 the page had 93 rows (12, 45, 4, 13, 19). 0.11.0 added 18 (saves at
awkward moments, long horizons and fresh processes, input on the vsync of a
load, sticks and two pad slots, process-independent state bytes, `activity`,
`step_ticks {pads}`, and the claims of `profile discover` and of boot-rooted
recordings, which had no rows; two of the discover rows are "disproved,
documented": on the measured game its counter and pad proposals were not the
hand-made profile's) and moved two: cold boots repeat (untested to proven
with limits) and byte-identical state files (documented to fixed). The
discovery follow-up (2026-12-05, the Python side only) found why those two
discover rows failed, changed the tool and moved both to "disproved, fixed",
and added two rows: `profile verify`, and what discovery's own instruments do
to what it measures (DISC-05, DISC-06).

Statuses:

| Status | Meaning |
|---|---|
| **proven** | a repository test compares the property directly, in cycles and state, on the test program and on one commercial game |
| **proven with limits** | as above, under a limit the row states (one PC, one renderer, a short horizon, the test program only) |
| **disproved, fixed** | the claim was false or its check could not see a violation; the engine or the tools were changed (0.10.0, 0.11.0 or later, the row says) and a test with a failing control now holds it |
| **disproved, documented** | the claim was false and cannot be made true; the docs now say what holds |
| **untested** | asserted, or supported only by reading the code; the row says what experiment would decide it |

## What the instruments cover

Every row below was measured with some of these. Know what each can see.

**REC, the per-vsync record** (`test_exactness.py`, `test_observer.py`,
`test_restore.py`, `test_step.py`): `ee_cycle`, `iop_cycle` and a root hash,
at every vsync or tick stop. `test_exactness.py` hashes all 14 regions (the
default 12 plus VU1 code and data).

**The root hash** is XXH3-64 of the region hashes of the regions in use;
a region hash is XXH3-64 of its 4 KiB page hashes.

| Region | Size | Contents | In the default set |
|---|---|---|---|
| `ee_ram` | 32 MiB | EE main memory | yes |
| `ee_scratch` | 16 KiB | the scratchpad | yes |
| `ee_hw` | 64 KiB | the EE hardware-register backing array, raw | yes |
| `gs_priv` | 8 KiB | the GS privileged registers as the EE wrote them | yes |
| `vu0_code`, `vu0_data` | 4 KiB each | VU0 memory | yes |
| `vu1_code`, `vu1_data` | 16 KiB each | VU1 memory | no (opt in) |
| `iop_ram` | 2 MiB | IOP main memory | yes |
| `iop_hw` | 64 KiB | the IOP hardware-register backing array, raw | yes |
| `spu2_regs`, `spu2_ram` | 64 KiB, 2 MiB | SPU2 registers as last written, sound RAM | yes |
| `cpu_ee` | 4 KiB | EE GPRs (128-bit), HI, LO, COP0, SA, PC, FPU registers and control, VU0 registers | yes |
| `cpu_iop` | 4 KiB | IOP GPRs, HI, LO, PC, COP0, GTE registers | yes |

**Not in any hashed region**: the cycle counters (reported beside the hash:
compare them), GS local memory (VRAM) and GS drawing state, VU1 registers,
the event schedule (pending events and their target cycles), timer
internals (the register arrays hold backing values, not what a guest read
returns), DMA/GIF/VIF/SIF/IPU unpack and FIFO state, CDVD, SIO, pads, memory
cards, SPU2 voice and reverb internals. Two runs can therefore have equal
root hashes and differ. That is why the next instrument exists.

**END, the whole-machine end state** (`test_exactness.py`): at the end of a
variant a save state is taken and every entry of it is compared with the
baseline's, entry by entry, plus the XXH3 of GS local memory. A PCSX2 save
state is what the emulator itself needs to continue the machine: CPU and
COP0, both RAMs, hardware registers, timers and the event schedule,
DMA/GIF/VIF/SIF/IPU, VU0 and VU1 with their registers, SPU2 with its voices,
CDVD, SIO and pads, memory-card seats, the GS with its local memory (16
entries with the software renderer). It is the widest instrument the
emulator offers, at one instant.

A state also holds **host state that is not machine state**: no load reads it
back, and it can differ between two states of the same emulated instant. The
audit found two such fields inside one process; comparing end states between
processes (0.11.0) found three more, all host addresses:

| Field | Why it is not machine state | Differs between | Since 0.11.0 |
|---|---|---|---|
| each GIF path's two `readAmount` counters | bytes the GS thread has still to take from a host-side packet buffer; a save itself changes one and a load zeroes both | two saves in a row with nothing run in between | saved as zero. The instrument still saves twice and compares the second file, which also covers states from older engines |
| each GIF path's `buffer` | the address of that packet buffer; a load keeps the live one | two processes | saved as zero |
| each SPU2 voice's `SBuffer` | an address inside the ADPCM decode cache; a load recomputes it | two processes | saved as zero |
| the PS1 CD-ROM's `pTransfer` | an address inside its sector buffer: null in a process that never loaded a state, the buffer's address after any load, and discarded by a load while no PS1 sector is being transferred | a run that loaded a state and one that did not; two processes | saved as zero while no PS1 sector is being transferred (always, for a PS2 game) |
| `cpuRegs.code` ("current instruction") | the EE recompiler uses it as a scratch variable while it compiles, so its value depends on when code was last compiled; no code path reads it before writing it (by reading the recompiler: every interpreter call is preceded by a store of the opcode) | runs whose code was compiled at different times | unchanged in the file. The instrument zeroes it, and only when the four bytes before it equal the PC, so a layout change cannot hide other bytes; it counts how often it did and the tests require that count to equal the number of states read |

All five were found as END differences with identical REC. They are the
reason a byte comparison of two state files was not a divergence test; since
0.11.0 it is one, entry by entry, with `cpuRegs.code` and the screenshot
entry left out (`EndState.of_file` in `test_exactness.py` is that
comparison). States saved
by engines before 0.11.0, or by upstream, still hold the addresses.

**RUN, the whole run from power-on** (`test_moments.py`, 0.11.0): four kinds
of process play one script from power-on. The first stops at every vsync,
asks `activity` there and logs its inputs: its records are the uninterrupted
run and its activity picks the moments. The second repeats it without
`activity` or a log and saves states at the moments, at the vsync and at the
first tick stop after it, and an end state N vsyncs after each: REC against
the first for the whole run, END at the end. The third reaches each moment in
one run with no stop inside, saves there and runs N vsyncs three times:
straight on, after `state_load`, after `checkpoint_restore`. The others are
fresh processes booted from the second one's state files and driven by slices
of the first one's input log. REC and END are always against a process that
never restored anything, which is what `test_exactness.py` cannot do: there
every variant, and the baseline, begins with a `checkpoint_restore` in one
process.

**FREE, the run with no stop inside**: one `run {vsyncs:N}` must end at the
stepped baseline's last record and END. Every other reference in the test
suites halts and hashes at each tick or vsync; this is the check that the
halting and hashing itself changes nothing.

**A frame record is not a stop.** A frame store's per-frame hashes and pages
are taken inside the vsync start, before the emulator raises that vsync's
interrupt bits; a stop is parked after. Same cycles, different `ee_hw` (INTC
status), `iop_hw` (IOP interrupt status) and `cpu_ee`; RAM regions equal
([FORMATS.md](FORMATS.md)). Compare stores with stores and stops with stops.

## What the audit measured

`agent/tests/test_exactness.py`: one hidden instance, every variant from one
`checkpoint_restore` with the code caches dropped, against the run that used
nothing. (The table is as re-run on 0.11.0, where the second client is a
connection of its own; at 0.10.0 its requests went out on the first client's
connection between `run_wait` slices: defect 12.) "REC" = every vsync's record equal; "END" = every save-state entry
and GS local memory equal at the end; "end record" = the last record equal
(the variant has no stops inside to record at).

| Feature in use (against the run without it) | Test program, 40 vsyncs | One commercial game, 120 vsyncs from a gameplay state |
|---|---|---|
| one `run` of N vsyncs, no stop inside | end record and END equal | end record and END equal |
| the run cut into pieces of 1 to 9 vsyncs | end record and END equal | end record and END equal |
| `state` polled on a second connection during one blocking `run`, and during an `async` run awaited with `run_wait` (20 x N vsyncs on the game, 300 x N on the test program) | end record and END equal | end record and END equal |
| reads of both hardware-register arrays, SPU2 and GS registers, scratchpad, VU memory; all-region hashes; GS local memory; `card_status`, `probe_list`, `input_status` and other status queries; a memory search: on a second connection during one blocking `run` | end record and END equal | end record and END equal |
| GS field and VRAM reads, hardware-register reads, `card_status`, `state`, `input_status` at every vsync stop | REC and END equal | REC and END equal |
| a hash-only capture | REC and END equal | REC and END equal |
| ... free running | end record and END equal | end record and END equal |
| a capture with contents of all regions and fields, keyframes every 8 frames | REC and END equal | REC and END equal |
| ... free running | end record and END equal | end record and END equal |
| a capture with state keyframes every 8 frames | REC and END equal | REC and END equal |
| ... free running | end record and END equal | end record and END equal |
| watch tables on the vsync, the tick and a hot PC (RAM, IOP RAM, hardware registers, both register blocks) | REC and END equal | REC and END equal |
| inline count probes on sampled hot EE and IOP block PCs and the instructions after them | REC and END equal | REC and END equal |
| 8 inline log probes with a call trace | REC and END equal | REC and END equal |
| the tick PC armed at one third of the run, disarmed at two thirds | REC and END equal | REC and END equal |
| the audio tap | REC and END equal | REC and END equal |
| a GS dump of N/2 frames | REC and END equal | REC and END equal |
| a symbol set loaded into the engine and the emulator's symbol database | REC and END equal | REC and END equal |
| presentation on | REC and END equal | REC and END equal |
| a checkpoint, an `exact:false` state and an exact state saved mid-run, none restored | REC and END equal | REC and END equal |
| `halt` at random host times (6 per run): every stop is a baseline vsync record, and stepping on reaches the baseline's end | holds | holds |
| v1 `pause` at random host times, likewise | holds | holds |
| `restore_frame`, then on: the restored vsync, every later record and END equal the run that never restored | holds | holds |
| counters: stop, `state`, `hash_regions` agree; vsync +1 per stop and not rewound; cycles rewind with the machine | holds | holds |
| addresses: segment spellings, unaligned reads, the end of RAM, unmapped memory | holds | holds |
| provenance: `config`, fingerprint, the reference configuration, stores, state side files, the checks with their failing controls | holds | holds |

Documented effects, measured (metrics, not checks):

| Armed | Test program | One commercial game |
|---|---|---|
| a log-only memwatch on 16 bytes that are never written | differs from vsync 0: ee_cycle -2, iop_cycle +0 there, hashes differ from then on | differs from vsync 0: ee_cycle +5, iop_cycle +1 there, hashes differ from then on |
| a v1 breakpoint at a PC that is never executed | no difference | no difference |
| a stop probe (never halting) at a hot PC that a path runs through | no difference | no difference |

Controls that must fail, and do: one flipped bit in RAM (REC and END differ);
split probe blocks with the tick armed on the test program (cycles differ); a
store whose recorded `ee_cycle` is off by one (`restore_frame` does not
verify); a recording made under another configuration (the differing keys are
named).

## Awkward moments, measured

`agent/tests/test_moments.py` (the RUN instrument above), software renderer,
MTVU off, the launcher's generated ini, N = 240 vsyncs after each save or
restore. The moments are chosen from what `activity` reported at the vsync
stops of the first process: the middle of the longest stretch with a disc
read in flight, with the IPU busy and with a memory card being addressed; the
stop with the most voices sounding; the stop with the most of these at once;
and a vsync on which a scripted input changes, so that after a load the
change is due on the very first vsync. "Equal" is against the uninterrupted
run: every vsync's ee_cycle, iop_cycle and hash of all 14 regions (REC), and
every save-state entry plus GS local memory (END).

| | A BIOS boot with two controllers, 2,800 vsyncs | One commercial game, 8,750 vsyncs from power-on (BIOS, a movie, menus, loads, 3D play with stick input; a second controller moving its sticks) |
|---|---|---|
| What the vsync stops of the run held | voices sounding at 2,673 (22 at most), a memory card addressed during 2; no disc read, no IPU | a disc read in flight at 869, the IPU busy at 233, a memory card addressed during 2, voices sounding at 5,001 (13 at most); no memory-card write |
| Moments | 3: card access; 22 voices; an input on the load vsync | 6: card access; the IPU decoding with a disc read in flight and its DMA started; a disc read in flight with the IPU busy; 13 voices; a disc read with 8 voices; an input on the load vsync |
| Two cold boots, REC at every vsync | equal, 2,800 of 2,800 | equal, 8,750 of 8,750 |
| ... END at the end of the script (the second boot saved states at every moment and end states after them; the first asked `activity` at every stop and logged its inputs) | equal | equal |
| The state saved at a moment by two processes, entry by entry | equal at 3 of 3 | equal at 6 of 6 |
| One run with no stop inside from the previous moment (or power-on): the record there | equal at 3 of 3 | equal at 6 of 6 |
| Saved, then on: REC over 240 vsyncs, END after them | equal at 3 of 3 | equal at 6 of 6 |
| `state_load`, then on | equal at 3 of 3 | equal at 6 of 6 |
| `checkpoint_restore`, then on | equal at 3 of 3 | equal at 6 of 6 |
| After all those restores, one run to the end of the script: last record and END | equal (305 vsyncs after the last restore) | equal (668 vsyncs after the last restore) |
| A fresh process booted from the state file, inputs from the slice of the first boot's input log: it stands at the saved cycle counts; REC over 240 vsyncs, END | equal at 3 of 3 (states saved at the vsync: the BIOS has no tick PC) | equal at 6 of 6 (four states saved at a tick stop; the two inside the movie at the vsync, because the game passes no tick there) |
| Long horizon: the earliest moment's fresh process stepped to the end of the script | every one of 2,742 vsyncs and END equal | every one of 8,475 vsyncs and END equal |
| Control: the inputs re-armed one vsync late after the load | seen in the records, 2 vsyncs after the load | seen in the records, 2 vsyncs after the load |
| Control: one pad slot's left stick one step off from the vsync of the load on | both slots: only in the end state's controller entry (the BIOS does not read the sticks) | slot 0: in the records; slot 1: only in the end state's controller entry (this game does not read a second controller) |
| Control: one flipped bit in RAM after the load | not run (needs a profile's address) | seen in the records |

What this is and is not. It is one game, one route and one BIOS; a game with
other disc access patterns, VU1 programs or sound streaming may behave
differently, and the test takes any game with a script. Every instant here is
a vsync boundary or a tick stop, that is, a block start with the event test
done: a stop in the middle of a block does not exist in this engine (a stop
probe at a PC a path runs through ends that path's block, OBS-06). No route
wrote to a memory card: upstream refuses a state load for 300 vsyncs after a
card write and a state does not carry the card image (CARD-03). Nothing was
compared with a hardware renderer, with MTVU, or by ear: the SPU2 entry and
sound RAM are in the instruments, the mixed samples across a load are not
(AUD-01).

## Defects found by the audit and by the follow-up

| # | Defect | Severity for a decompilation project | What was done | Held by |
|---|---|---|---|---|
| 1 | **Recordings did not say which machine they were made on.** Speed hacks, clamp and round modes, the game database's fixes, patches, the BIOS: none was recorded with a store, a state or an input log (only renderer, MTVU and the timing model, and only in a store). Measured: four of PCSX2's default-on or optional speed settings change the machine history of one game (table below), and nothing warned when a replay or a comparison crossed them | high: two people's captures of "the same" run can differ, and a replay can fail, with no way to see why | `config`, the fingerprint, provenance in every recording, warnings naming the differing keys, the reference configuration and the launcher preset (0.10.0) | `test_exactness.py`: provenance checks and the control with altered keys |
| 2 | **`restore_frame`'s `verified` ignored the cycle counters.** It compared root hashes; the cycle counters are in no hashed region | high: "verified" was the tool's strongest word and could be true for a replay standing at another emulated instant | every replayed frame's ee_cycle and iop_cycle must equal the recorded ones (`cycles_verified`) | control: a store with one cycle count off by one does not verify |
| 3 | **The divergence finder ignored `iop_cycle` and the stores' lengths** | medium: an IOP-side timing difference with equal memory at the vsync was reported as "no divergence"; so was a store that simply ended early | compares iop_cycle; reports `frames_a`, `frames_b`, `same_length` | `test_offline.py` still passes; exercised by `test_game.py` |
| 4 | **"Equal root hashes mean equal machine state"** (three docs and a tool text). The hash covers RAM, register arrays and CPU registers, not cycles, GS memory, the event schedule or device internals | high as a habit: comparing roots alone is how the 0.7.x probe defect stayed hidden | wording corrected everywhere; the END instrument compares what the hash cannot see | the instruments section; END in every `test_exactness.py` variant |
| 5 | **A frame record is not the machine at a stop.** At the same vsync and cycles, a store's frame differs from `hash_regions` at the stop in `ee_hw` (INTC status), `iop_hw` (IOP interrupt status) and `cpu_ee`: the record is taken before the vsync's interrupt bits are raised. Undocumented | medium: a per-vsync table from a store and one from `step_ticks` disagree about interrupt status words, and a store hash never equals a stop hash | documented (FORMATS.md, here); no behaviour change (stores stay comparable with older stores) | `test_exactness.py`: only those regions may differ; RAM regions must be equal |
| 6 | **README said memory watches have no observer effect.** Four other docs said they perturb | medium: a memwatch armed during a compared run changes it (measured: 2 to 5 EE cycles at the first vsync, then a different path) | README and agent/README corrected; the effect is measured as a metric | `test_exactness.py` metric |
| 7 | **A stop probe at a PC a path runs through changes timing silently** (the documented open point after 0.8.0) | medium: the tick PC of a new profile may be such a PC, and nothing said so | `set_tick_pc` replies `path_may_run_through`, `probe_add {action:"stop"}` replies `run_through_pcs`, with a `timing_note`; measured drift below. Making it exact would need a second kind of block entry in the recompilers; not attempted | `test_exactness.py`: the flag on the test program's two PCs; two armed runs agree |
| 8 | **The launcher's generated ini left every emulation setting to PCSX2's built-in defaults, unrecorded**, and a cold boot from the Python client read the host clock (the MCP bridge fixed it) | medium: a default changing in a later PCSX2 would have changed captures silently | the reference values are written explicitly (same values, no timing change), the clock is fixed by default with the generated ini, and everything is recorded | `test_exactness.py`: the generated ini conforms to the reference, no deviation |
| 9 | **Two fields of a save state are not machine state** (`readAmount` of each GIF path, `cpuRegs.code`): two state files of the same machine can differ in them | low for users (nothing reads them), but any byte comparison of state files reports a false divergence | documented; the END instrument neutralises both with guards | `test_exactness.py`: "the end-state instrument found cpuRegs.code next to the PC" |
| 10 | **The stop field `exact` is a constant** (`true` for every stop but a timed-out halt), and "with no agent connected the emulator behaves like upstream" was false as written (the fork's timing model is always on) | low: misleading labels | documented here and in CONTRIBUTING.md; `exact` left as is (removing it would break clients). 0.11.0: PROFILES.md's "check exactness" step and `profile discover` checked that constant; both now use `path_may_run_through` | none |
| 11 | **State bytes depended on the process and on whether a state had been loaded** (0.11.0). Three host addresses are written into a save state (GIF path buffers, SPU2 voices' `SBuffer`, the PS1 CD-ROM's `pTransfer`, which only becomes non-null at the first load). The audit's END instrument never saw them: all its variants, and its baseline, ran in one process after a `checkpoint_restore` | medium: END, or any comparison of state files, between two processes or between a run that restored and one that did not reported differences in two entries although the machines were equal; it was the reason nobody could compare end states across processes | the fork saves those fields as zero (three marked edits in upstream's freeze functions; the live state and what a load does are unchanged); the timing model is unchanged and the reference digests are equal before and after | `test_moments.py`: the state two processes save at the same instant is equal entry by entry; END across processes and across loads in every variant. Before the change the same test failed in `PCSX2 Internal Structures.dat` and `SPU2.bin` with every REC equal |
| 12 | **The audit's "second client" was the first client's connection** (0.11.0). `Instance.client()` returns the instance's one `Client`; a `Client` holds a lock per request. The rows that said "from a second client while the VM runs" measured requests sent between `run_wait` slices on one connection, and the reported "a blocking `run` does not answer a second connection's `state` (0 polls)" was that lock, not the server | low for the engine (it always answered: one thread per connection; 455,220 `state` replies during one blocking run of 4,000 BIOS vsyncs, the slowest after 10 ms); medium for the ledger: three rows claimed more than was run | `test_exactness.py` uses a connection of its own and polls during a blocking `run` and during an `async` one; `Instance.new_client()`; `Instance.client()` says that it is shared; API.md | `test_exactness.py`: "the second client is a connection of its own", and the poll count during a blocking run must be above zero |
| 13 | **`test_cleanup.py --emulator` used the caller's keep root** (0.11.0). With `PCSX2_AGENT_KEEP` set to a folder other sessions keep things in, the test's `clean` listed and tidied their folders while its own sessions lived, one check failed on them, and the last checks then could not find the test's own keep folders | low: no keeper was ever deleted (the cleanup rules held), but a test acted on folders that were not its own | the emulator part runs with a keep root of its own, where the default layout puts it | run with `PCSX2_AGENT_KEEP` pointing at a folder with two other sessions' keep folders: 82/82, the folder's 70 files unchanged; before: one failed check and an exception |
| 14 | **The provenance of a recording begun at power-on is the BIOS-phase configuration** (0.11.0). PCSX2 forces one game fix on while the BIOS runs and applies the game database's fixes when the game's executable starts, so `config` changes at that point (measured on one game: one key, `gamefixes`). An input log or a boot-rooted recording begun at power-on stored only the earlier one | low: the stored keys were true for the instant they were taken at, and two recordings begun the same way still compare; but the fixes the game ran under were not in the recording, and a check of a later instance against the log's side file named a difference that is not one | documented with the reference configuration; a boot-rooted recording now also stores the fingerprint at `finish` and regeneration compares it | `test_moments.py` reports the keys that change between power-on and the end of the script as a metric, and compares a fresh process's fingerprint with the saving process's at the same moment |

## The reference configuration

A capture is comparable with another capture, on this machine or another,
only if both ran the same emulated machine. PCSX2's machine depends on its
settings and on the game (the game database turns on per-game fixes and
overrides clamp and round modes when the game starts). Since 0.10.0 the engine
reports the effective configuration (`config`: flat keys, one fingerprint),
writes it into every recording, and the tools warn, naming the keys, when a
replay or a comparison crosses two configurations
([API.md](API.md#configuration-provenance-0100),
[FORMATS.md](FORMATS.md#10-provenance-the-configuration-of-a-recording-0100)).

`reference-1` is the configuration a ground-truth capture is expected to
run with. `config.reference.deviations` lists every key that differs, with
the reason; `hello.emulator.reference_config` is the one-bit answer.

| Key | Reference | Why |
|---|---|---|
| `timing.model` | 3 | canonical blocks with whole probe blocks: restores, and stop probes at branch targets, are timing-neutral |
| `cpu.ee`, `cpu.iop` | recompiler | probes, ticks and memory watches exist only in the x86-64 recompilers |
| `speedhack.ee_cycle_rate`, `speedhack.ee_cycle_skip` | 0, 0 | any other value scales or drops EE time against everything else (measured: a different machine history from the first vsync) |
| `speedhack.fast_cdvd` | false | shortens disc seek and read times |
| `speedhack.mtvu` | false | VU1 on its own host thread; the measured histories were identical with it on, but its results arrive on host timing and nothing guarantees it |
| `core.patches`, `core.cheats`, `core.widescreen_patches`, `core.no_interlacing_patches`, `patches.active` | false, 0 | patches and cheats rewrite the game's code and data: the capture would not be of the original |
| `core.host_fs` | false | not the console's |
| `core.game_fixes` | true | the game database's fixes are part of how PCSX2 emulates that game correctly; they stay on and are recorded by name (`gamefixes`), with the clamp and round modes they select |
| `rtc.manual` | true | a cold boot otherwise reads the host clock |
| `gs.renderer` | 13 (software) | fields and VRAM reads are the exact GS memory only with the software renderer; a hardware renderer also answers a game's GS readbacks with its own pixels |

Recorded but not judged (no reference value, because the right value is
per game or a PCSX2 default with no better alternative): the clamp modes and
floating-point control words (`clamp.*`, `fp.*`), `speedhack.wait_loop`,
`speedhack.intc_stat`, `speedhack.vu_flag_hack`, `speedhack.vu1_instant`
(PCSX2's defaults are on; see the measurements below), `core.fast_boot`,
`gs.framerate_*`, the software renderer's options, and the BIOS identity
(`bios.*`: two captures on different BIOS versions are different machines;
the keys say so, the reference does not pick one).

**The configuration changes once during a boot.** PCSX2 applies the game
database's fixes, and the clamp and round modes they select, when the game's
executable starts; while the BIOS runs it forces one fix of its own on
(`InstantDMA`). `config` reports what is in force at the moment it is asked,
so its fingerprint at power-on is not the one the game runs under (measured
on one game: the `gamefixes` key differs, nothing else). A side file written
at power-on (an input log started there, a boot-rooted recording's
`engine.fingerprint`) therefore names the BIOS-phase configuration; a state
or a store made later names the game's. Compare like with like: two
recordings begun at power-on, or two instants after the game started
(a boot-rooted recording stores both since 0.11.0: `engine.fingerprint_end`).

**The launcher.** With its generated minimal ini (no base ini of your own)
the launcher writes the reference values into the ini explicitly
(`LaunchConfig.preset`, default `"auto"`; `REFERENCE_INI` in
`agent/python/pcsx2dbg/launcher.py`) and fixes the clock at 2026-01-01
00:00:00 unless `rtc` is given. Before 0.10.0 the generated ini wrote none of
it: speed hacks, game fixes, clamping and rounding were whatever PCSX2's
built-in defaults were (on this base the same values, so no recording's
timing changed), nothing recorded them, and a cold boot from the Python
client read the host clock. The generated ini never enabled anything beyond
PCSX2's defaults; what it does turn on is fast boot (skips the BIOS logo:
recorded as `core.fast_boot`) and what it turns off is patches. With a base
ini of your own the launcher forces nothing unless you pass
`preset="reference"`; either way `config` shows what is in force.

**What each setting does to the machine history**, measured on one
commercial game from one gameplay state, 120 vsyncs, the per-vsync record
(cycles and all-region hashes) of the unobserved baseline as one digest:

| Changed against the reference | ee_cycle and iop_cycle at every vsync | Hashes of all regions at every vsync | Reading |
|---|---|---|---|
| nothing (a second process) | same | same | the baseline repeats across processes |
| the host under 10 CPU-bound processes | same | same | host load does not reach the machine |
| the frame limiter on (real-time speed) | same | same | host speed does not reach the machine |
| MTVU on | same | same | identical here, VU1 memory hashed; host-timed by design, so not guaranteed |
| the Metal hardware renderer | same | same | identical here (GS memory is not in these records); a game that reads pixels back from the GS can differ |
| `vuFlagHack` off | same | same | no difference here |
| game fixes off | same | same | no difference here: for this game and window the game database changed nothing that shows |
| `fpuFullMode` on | same | same | no difference in this window; float results can differ elsewhere |
| `WaitLoop` off | differ (+0 EE, +1 IOP cycles at vsync 120) | differ | a different machine history: the idle-loop fast-forward is part of PCSX2's timing |
| `IntcStat` off | differ (+1 EE, +0 IOP cycles at vsync 120) | differ | a different machine history, likewise |
| `vu1Instant` off | differ (+5 EE, +1 IOP cycles at vsync 120) | differ | a different machine history: VU1 timing |
| `fastCDVD` on | same | differ | same cycles, different memory: disc data arrives at other times |
| `EECycleRate` -1 | differ (+3 EE, +1 IOP cycles at vsync 120) | differ | a different machine (the control) |

Read this table as "for this game and this state". A setting whose digest
is unchanged here is not proven neutral for another game (a game with
VU1-heavy or disc-streaming code may differ); a setting whose digest changes
is a different machine, and the recorded keys are how a reader of the
capture knows which one it was.

## Status of every claim

IDs refer to the inventory below, which holds each claim's wording, where it
is stated and how it stood at 0.8.0.

| ID | Claim | Status | Evidence, limits |
|---|---|---|---|
| STEP-01 | a `run {vsyncs}` stop is exact | **proven** | `test_exactness.py` free run and runs cut at random vsyncs: end record and END equal the stepped baseline |
| STEP-02 | `halt` on a running VM lands at a vsync boundary, exactly | **proven with limits** | `test_exactness.py`: 6 halts at random host times per run; every stop is one of the baseline's vsync records (cycles and hashes) and stepping on reaches its last record. Limit: 6 stops per run |
| STEP-03 | v1 `pause` likewise | **proven with limits** | `test_exactness.py`: as STEP-02, 6 stops per run |
| STEP-04 | a timed-out run halts at a vsync boundary and can go on | **untested** | no test forces a timeout mid-script and compares the continuation |
| STEP-05 | one tick = one pass of the main loop | **proven with limits** | `test_game.py`: one counter word, 200 ticks; true for a tick PC that is the loop top |
| STEP-06 | halting at a stop probe equals not halting | **proven with limits** | `test_observer.py` (set membership of vsync records); the stepped baseline itself is now tied to a free run by STEP-01 |
| STEP-07 | `step_ticks` is deterministic under host load and equals `pad_set` + `run` | **proven with limits** | `test_step.py`, 600 ticks, per-tick cycles and hashes; on the test program the pad is ignored. `step_ticks {pads}` (0.11.0): PAD-03 |
| STEP-08 | a stop's `exact` field says whether the stop is exact | **disproved, documented** | the engine writes `exact: true` for every stop except a halt that timed out; it is a constant, not a measurement. Rely on the rows of this page, not on the field. 0.11.0: PROFILES.md and `profile discover` no longer check it; they use `set_tick_pc`'s `path_may_run_through` |
| STEP-09 | stops at a PC or stop probe are exact | **proven with limits** | as STEP-06 for agent stop probes. A v1 breakpoint on the IOP is checked inline by upstream and a halt there drops the block's earlier cycles: untested, avoid v1 IOP breakpoints in compared runs |
| STEP-10 | state-changing commands on a running VM apply at the next vsync | **untested** | by reading the code; which vsync is decided by host time, so only a paused VM makes a write reproducible (documented in API.md) |
| OBS-01 | inline `count` probes on the EE have no observer effect | **proven** | `test_exactness.py`: count probes on up to 24 sampled hot block PCs and the three instructions after each (mid-block), REC and END equal; `test_observer.py` |
| OBS-02 | inline `log` probes and PC-triggered tables have no observer effect | **proven with limits** | `test_exactness.py`: 8 log probes with a call trace, and tables on the vsync, the tick and a hot PC: REC and END equal. Limit: 8 log probes |
| OBS-03 | inline probes on the IOP have no observer effect | **proven with limits** | `test_exactness.py`: count probes on up to 12 sampled hot IOP block PCs and the two instructions after each, in the same variant as OBS-01. The test program gives the IOP little to do: the game run is the evidence |
| OBS-04 | arming the tick PC at a branch target changes nothing | **proven with limits** | `test_observer.py` (one PC per program); `test_exactness.py`: armed at one third of the run and disarmed at two thirds, REC and END equal |
| OBS-05 | the same for an IOP stop probe at the exception vector | **proven with limits** | `test_observer.py`: one address |
| OBS-06 | a stop probe at a PC a path runs through: bounded, and the same in every armed run | **proven with limits** | `test_exactness.py`: two armed runs agree; the difference against the unarmed run is reported as a metric (test program: no difference, +0 EE and +0 IOP cycles at the last vsync; one game: no difference, +0 EE and +0 IOP cycles at the last vsync). No bound is proven. Since 0.10.0 `set_tick_pc` and `probe_add` flag such a PC (`path_may_run_through`, `run_through_pcs`) |
| OBS-07 | a capture with contents and fields equals the free run | **proven** | `test_exactness.py`: hash-only and contents+fields captures, stepped and free running: REC and END equal; the store's per-frame cycles are the stops' own |
| OBS-08 | state keyframes in a capture do not perturb | **proven** | `test_exactness.py`: state keyframes every 8 frames, stepped and free running: REC and END equal (END after the two non-machine fields above; before that neutralisation this row looked false) |
| OBS-09 | tables, the audio tap, GS reads and memory reads are read-only | **proven** | `test_exactness.py`: each on against off, REC and END; GS field and VRAM reads and hardware-register reads at every stop; the same reads, hashes and status queries on a second connection during one blocking `run` (0.11.0; at 0.10.0 they ran on the first client's connection between `run_wait` slices, defect 12). GS reads: software renderer only (GS-03) |
| OBS-10 | memory watches have no observer effect | **disproved, documented** | false, and README no longer says so. Measured (`test_exactness.py`, metric): a log-only memwatch on 16 bytes that are never written moves ee_cycle by 2 (test program) and 5 (game) at the first vsync and the run leaves the baseline's path |
| OBS-11 | presentation on or off has no effect on emulation | **proven with limits** | `test_exactness.py`: presentation on, REC and END equal. Limits: software renderer, hidden window |
| OBS-12 | the hidden, input-less, silent launch changes no emulation | **untested** | no instance in any test runs visible (windows are shown only when the human asks). Host-load and frame-limiter runs gave the same machine history (table above) |
| OBS-13 | `jit_reset` does not change timing | **proven with limits** | `test_restore.py`; true with canonical blocks only, and `probe_blocks` in the same command selects another timing model |
| OBS-14 | arming or disarming mid-run: the cache drop is timing-neutral | **proven with limits** | `test_exactness.py` (OBS-04's mid-run variant), at a branch target |
| OBS-15 | with no agent connected the emulator behaves like upstream | **disproved, documented** | false as written: the fork's timing model 3 is on with or without a client. CONTRIBUTING.md now says so. That timing model 1 with the engine idle equals an unmodified upstream build is an assumption: no build without the hooks exists to compare with |
| OBS-16 | v1 breakpoints, memchecks and split probe blocks perturb | **proven with limits** | split blocks: required control. Memwatch: OBS-10. A v1 breakpoint at a PC that is never executed: no difference in REC or END (`test_exactness.py`, metric) |
| SAVE-01 | a state saved by this fork replays exactly | **proven with limits** | `test_restore.py` (per tick, both cycle counts, 500 ticks); 0.11.0, `test_moments.py`: states saved at six moments of one game's run from power-on and at three of a BIOS boot, loaded in the saving process and in fresh ones: REC and END equal ([Awkward moments](#awkward-moments-measured)). The frame counts and four-process figure quoted in DETERMINISM.md were hand runs, not repository checks |
| SAVE-02 | restore-then-run equals the straight run (checkpoint, state file, `jit_reset`) | **proven with limits** | `test_restore.py`; its upstream-blocks control is a metric. `test_moments.py`: `state_load` and `checkpoint_restore` at each moment against the run of a process that never restored anything, REC over 240 vsyncs and END |
| SAVE-03 | the same after `restore_frame` | **proven** | `test_exactness.py`: restore to a frame, then on: cycles and hashes at the restored vsync are the baseline's, every later record equal, END equal |
| SAVE-04 | `exact:false` saves continue identically | **proven** | `test_exactness.py`: a checkpoint, an `exact:false` state and an exact state saved mid-run and never restored: REC and END equal |
| SAVE-05 | a state restores the pad it was saved with | **proven with limits** | `test_game.py`: the emulator's pad object, not a guest read; DualShock 2 only; pressure reduced to pressed or not |
| SAVE-06 | `checkpoint_restore` restores the v1 pad hold | **proven with limits** | `test_restore.py`: a reply field |
| SAVE-07 | exact loads restore SPU2 voice decoding | **proven with limits** | `test_exactness.py` on the game: the SPU2 state entry is in END for every restore variant (SAVE-03, OBS-08). `test_moments.py`: a state saved with 13 voices sounding (the game) and with 22 (the BIOS), loaded in the same process and in a fresh one: REC (with SPU2 registers and sound RAM hashed) and END (with the SPU2 entry) equal 240 vsyncs on. No sample-by-sample audio comparison across a load |
| SAVE-08 | exact loads keep the saved event scheduling; vsync timing is rescaled when frame-rate settings differ | **untested** | the rescale path has no test; since 0.10.0 a state's side file and `state_load` name a differing `gs.framerate_*` |
| SAVE-09 | a game state loaded into a VM that never booted the game diverges, and `state_load` warns | **proven with limits** | `test_game.py` checks only the good case |
| SAVE-10 | `restore_frame` is verified on every replayed frame | **disproved, fixed** | `verified` compared root hashes only; the cycle counters are in no hash. 0.10.0: every replayed frame's ee_cycle and iop_cycle must equal the recorded ones (`cycles_verified`); `test_exactness.py` control: a store with one cycle count off by one does not verify |
| SAVE-11 | a state carries no block shapes | **proven with limits** | `test_observer.py` |
| SAVE-12 | a state saved at an awkward moment carries everything the machine needs | **proven with limits** | `test_moments.py` on one game, states at: a disc read in flight with the IPU busy (two moments inside a movie), a memory card being addressed, 13 voices sounding, a disc read with 8 voices: saved and run on, `state_load` and `checkpoint_restore` in the saving process, and a fresh process from the file: REC over 240 vsyncs and END equal each time ([table](#awkward-moments-measured)). Limits: one game, one route, 240 vsyncs per moment; the instants are vsync boundaries and tick stops (block starts), never the middle of a block; inside the movie the game passes no tick, so those two are vsync states; software renderer; no memory-card write |
| SAVE-13 | a state saved by one process continues identically in a fresh process | **proven with limits** | `test_moments.py`: a fresh process booted from each of the six states (four saved at a tick stop) stands at the saved cycle counts under the saving process's configuration, and with the logged inputs equals the uninterrupted run in REC and END; the same at three BIOS moments. `test_regen.py` (chain) on the test program. Limit: both processes are the same build on the same machine; a fresh unformatted memory card in both |
| SAVE-14 | a restore stays exact for thousands of vsyncs | **proven with limits** | `test_moments.py`: from the earliest state in a fresh process, every one of 8,475 vsyncs (one game) and 2,742 (BIOS) to the end of the script equals the uninterrupted run, and END there; in the process that restored three times at each of six moments, the last record and END after the final 668 vsyncs. The audit's horizon was 120 vsyncs |
| REPLAY-01 | a start state plus the applied pad per vsync replays a run exactly | **proven with limits** | `test_bios.py` (BIOS menus); 0.11.0, `test_moments.py` on one game: the slice of an input log recorded from power-on (two pad slots, 63 stick entries on the slot the game reads), replayed from six states in fresh processes: REC over 240 vsyncs and END equal, and from the earliest state every one of 8,475 vsyncs. Limits: one game and one route; button pressure is pressed or not; the log's own provenance is the configuration at its start (see the reference configuration) |
| REPLAY-02 | recordings made before 0.8.0 replay exactly with split probe blocks | **untested** | hand runs only; no fixture in the repository |
| REPLAY-03 | `restore_frame` and `inputs.replay()` select the recording's timing model | **proven with limits** | `test_observer.py`, `test_offline.py`; the switch is not undone afterwards |
| REPLAY-04 | a replay arms the store's stop probes | **disproved, documented** | it does not: `restore_frame` compares and warns, `inputs.replay()` warns on a tick-PC mismatch. FORMATS.md now says `restore_frame` warns |
| REPLAY-05 | same checkpoint, same run, twice: identical | **proven** | `test_exactness.py` baseline: REC and END, twice; `test_game.py`, `test_observer.py` |
| REPLAY-06 | instances launched the same way from one state replay identically in parallel | **proven with limits** | `test_game.py`: two instances, per-vsync root and ee_cycle |
| REPLAY-07 | a fixed RTC makes cold boots repeat | **proven with limits** | `test_moments.py`: two processes from power-on, every vsync's ee_cycle, iop_cycle and all-region hash equal over 8,750 vsyncs of one game and 2,800 of the BIOS, END equal at the end; `test_regen.py` replays boot-rooted recordings on fresh instances. Limits: one machine, the launcher's generated ini, the same BIOS and NVRAM files, a fresh unformatted memory card in both |
| REPLAY-08 | the input log holds the pad actually applied, whatever set it | **proven with limits** | `test_bios.py` for timeline, v1 and replay sources. Host input: by reading, the record is written before that vsync's host poll, so a host-played take may replay one vsync late; untested (the launcher turns host input off) |
| REPLAY-09 | engine versions moved no timing | **proven with limits** | 0.8.0 to 0.10.0: `test_exactness.py`'s baseline digest on the test program and on the game is the same on both engines. 0.10.0 to 0.11.0 (builds of both trees, one state file each): every vsync's record equal over 40 vsyncs of the test program and 120 of the game, and the end states differ only in the fields 0.11.0 saves as zero (five byte runs in the internal structures, six in the SPU2 entry on the game); the previous base's recordings replay identically on both (REC-02). Earlier versions: hand runs |
| REPLAY-10 | an input that lands on the first vsync after a load is applied there | **proven with limits** | `test_moments.py`: a state saved on the vsync before a scripted pad change; after `state_load`, `checkpoint_restore` and in a fresh process the change arrives on the first vsync (REC and END equal the uninterrupted run). Control: the same inputs re-armed one vsync late are seen in the records (on the game after 2 vsyncs). One game and the BIOS |
| REPLAY-11 | input logs and timelines with analog sticks and two pad slots at once replay exactly | **proven with limits** | `test_moments.py`: the log's applied pads equal the script's at every one of 8,750 vsyncs on both slots (63 stick entries on slot 0 from the script, 147 on a second controller the test adds); replays of its slices equal the uninterrupted run (REPLAY-01). Controls per slot, left stick one step off from the vsync of the load on: slot 0 is seen in the records; slot 1 only in the end state's controller entry, because this game does not read a second controller. So two slots at once are proven at the emulator's side (applied, logged, saved, restored), and reach a program's memory only where it reads both; `test_bios.py` holds the BIOS case |
| PAD-01 | input applies at a vsync start | **proven with limits** | `test_bios.py`: the emulator's pad object; when the game sees it is game-specific |
| PAD-02 | injected frames are deterministic regardless of host input | **untested** | holds only because the launcher disables host input; untested with host input on |
| PAD-03 | `step_ticks {pads}` holds several pad slots, applied at the same vsync start as a timeline's entries | **proven with limits** | `test_bios.py` (0.11.0): a 16-vsync script on two slots through `step_ticks {pads}` and through `input_timeline {ports}` from one checkpoint: every vsync's ee_cycle, iop_cycle, root hash and both controllers equal; holds survive `checkpoint_restore`; the input log names them as source v1. BIOS only |
| MEM-01 | v2 reads have no side effects | **proven** | `test_exactness.py`: 64 KiB reads of both hardware-register arrays, SPU2 registers, GS privileged registers, the scratchpad and VU memory, at every stop and on a second connection during a blocking `run`: REC and END equal |
| MEM-02 | segment spellings fold; unmapped bytes read as 0 and clear `all_mapped` | **proven with limits** | `test_exactness.py`: one RAM word through the 0x2, 0x3, 0x8 and 0xA spellings; unaligned and partial reads; a read across the end of RAM; unmapped memory. Addresses are folded by fixed rules, not through the guest's TLB |
| MEM-03 | `mem_write` drops stale compiled code | **untested** | never tested on code. By reading: an IOP write while the IOP's cache-isolation bit is set is dropped yet counted; EE writes through the 0x2/0x3 spellings bypass the checked path; register-array and VU writes are raw stores |
| MEM-04 | writes count as external mutations and flag the frame | **proven with limits** | `test_exactness.py`: the count (`external_writes`) rises by one per `mem_write` and is recorded with every recording since 0.10.0. The frame flag and its position are untested |
| MEM-05 | `step_ticks` hash equals `hash_regions` | **proven** | `test_bios.py` |
| MEM-06 | a frame store reconstructs offline to the recorded pages | **proven with limits** | `test_bios.py`, `test_game.py`: the store against itself |
| MEM-07 | v1 `read_memory` semantics | **proven with limits** | `test_bios.py`: 16 bytes. v1 IOP reads call hardware handlers, and the v1 `watch_change` poller does so on host time: do not use v1 IOP reads or `watch_change` in compared runs |
| MEM-08 | equal root hashes mean equal machine state | **disproved, documented** | false: the hash covers the regions above. AGENT_GUIDE, RECIPES and the tool text now say "equal contents of the hashed regions; compare the cycle counts too" |
| GS-01 | GS reads are exact | **proven with limits** | true as "the bytes in GS local memory, software renderer" (GS-02). README wording now carries the renderer. No pixel is compared with an independent reference |
| GS-02 | software renderer: fields and `gs_vram` are the exact GS memory | **proven with limits** | `test_exactness.py`: END includes GS local memory, equal across every read variant; by reading, the read flushes the rasteriser and copies local memory |
| GS-03 | GS reads are read-only | **proven with limits** | software renderer: proven (`test_exactness.py`, reads at every stop, REC and END with GS local memory). Hardware renderers: measured on one game with the Metal renderer, 60 vsyncs (baseline repeats: yes): GS field and VRAM reads at every stop: REC equal, END differs in `GS.bin`; a capture with fields: REC equal, END differs in `GS.bin`; presentation on: REC and END equal. By reading, a hardware renderer's read downloads render targets into GS local memory, so treat hardware-renderer GS reads as approximate and not neutral for the GS. 0.11.0: the engine says so: `renderer_warning` in the replies of `gs_field`, `gs_vram`, `mem_read` and `mem_hash` on space `gs` and `capture_start` with fields (`test_bios.py`, with the Metal renderer) |
| GS-04 | field rectangles and parity | **untested** | sizes only; no reply carries the field parity |
| GS-05 | a GS dump is complete and replayable | **proven with limits** | `test_exactness.py`: taking a dump changes nothing (REC, END). Its content is not replayed or compared |
| GS-06 | software renderer output does not depend on the presentation device | **untested** | not run |
| AUD-01 | the tap is sample-exact | **untested** | counts only; no two taps of one span are byte-compared |
| AUD-02 | marks line audio up with frames exactly | **untested** | SPU2 mixing is lazy: a mark's sample index is "mixed so far" |
| AUD-03 | the tap does not change emulation | **proven** | `test_exactness.py`: tap on against off, REC and END (with the SPU2 entry) |
| CARD-01 | `card_reseat` is deterministic and recorded | **untested** | no repository test |
| CARD-02 | states carry each card's seat | **untested** | no repository test |
| CARD-03 | `card_status` and the unused card change nothing | **proven with limits** | `card_status` at every stop and while running: REC and END equal (`test_exactness.py`). A state does not carry the card image: a replay across a save to the card starts from a different card. A state saved while a memory card was being addressed (read) restores exactly (`test_moments.py`, SAVE-12); no route here writes to a card, and upstream refuses `state_load` for 300 vsyncs after a card write (`activity.memcard.busy`): untested |
| CFG-01 | MTVU did not cause divergence | **proven with limits** | one game, one state, 120 vsyncs: the machine history with MTVU on equals MTVU off, VU1 memory hashed (table above). Not a guarantee: the reference keeps it off |
| CFG-02 | the game tests pass on the generated minimal ini | **proven with limits** | one game. 0.10.0: that ini is now the reference configuration, written out and recorded |
| CFG-03 | applying a profile sets the tick PC and loads symbols | **disproved, documented** | it can also select the probe block shape and zeroes the tick counter (PROFILES.md is the profile lane's) |
| CFG-04 | settings that change emulation are part of "the same machine" | **disproved, fixed** | nothing recorded or enforced them. 0.10.0: `config`, the fingerprint, provenance in every recording, warnings that name the differing keys; `test_exactness.py` control |
| CFG-05 | only the x86-64 recompilers under Rosetta 2 on one machine were run | **disproved, documented** | an admitted limit every row inherits |
| NUM-01 | `ee_cycle` and `iop_cycle` are 64-bit | **proven with limits** | by reading; `test_exactness.py`: stop, `state` and `hash_regions` report the same values at a stop, and a store's per-frame cycles equal the stops' |
| NUM-02 | v1 `status.cycles` is the low 32 bits | **untested** | by reading |
| NUM-03 | the vsync counter is +1 per vsync and never rewound | **proven** | `test_exactness.py`: +1 per stop, not rewound by `checkpoint_restore`; the cycle counters rewind with the machine |
| NUM-04 | the tick counter across restores | **untested** | by reading: `checkpoint_restore` and `restore_frame` restore it, a plain `state_load` keeps counting unless `tick` is given; a state file does not carry it |
| NUM-05 | one NTSC vsync is about 4,920,120 EE cycles | **proven with limits** | `test_bios.py`: one sample. The cycle at a vsync record is the cycle of the event test that noticed the vsync |
| NUM-06 | 800.8 samples per field | **proven with limits** | `test_bios.py`: a count |
| NUM-07 | inline-probe records carry the cycle at the start of the containing block | **disproved, documented** | an admitted limit: a call trace's or PC-triggered table row's `ee_cycle` is the block's, not the instruction's |
| NUM-08 | 1,200 probes: speed unchanged | **untested** | a hand metric |
| NUM-09 | historical figures in DETERMINISM.md and CHANGELOG.md | **untested** | they describe older builds; only the split-block control is a required check |
| NUM-10 | every statement in DETERMINISM.md comes from a test | **disproved, documented** | it cites hand runs too. DETERMINISM.md now points here for what is a repository check |
| FMT-01 | v1 is byte-compatible | **proven with limits** | `v1_smoke.py`: structure, not against the original server |
| FMT-02 | the input log header carries the armed stop-probe set | **disproved, documented** | a count and a hash, from which the set cannot be recovered (FORMATS.md is right, the changelog entry overstated) |
| FMT-03 | a replay is checked with the recording's end hash | **disproved, documented** | an input log holds no hash; record one yourself or replay under a capture |
| FMT-04 | frame flag bits | **untested** | FORMATS.md and `pxfs.py` disagree about bit 7 |
| NEW-01 | a frame record equals a stop at the same vsync | **disproved, documented** | it does not, in `ee_hw`, `iop_hw` and `cpu_ee` (the vsync's interrupt bits); RAM regions equal. Found by `test_exactness.py`, which now holds exactly that; FORMATS.md says it |
| NEW-02 | two state files of one machine are byte-identical | **disproved, fixed** | at 0.10.0 not in two fields that are not machine state (`readAmount`, `cpuRegs.code`), and, found at 0.11.0, not across processes or after a load (host addresses: NEW-07). 0.11.0 saves all of them but `cpuRegs.code` as zero; `test_moments.py` compares the entries of states saved at the same instant by two processes: equal at every moment, with `cpuRegs.code` left out by the instrument |
| NEW-03 | the divergence finder reports any difference between two stores | **disproved, fixed** | it ignored iop_cycle and the stores' lengths; 0.10.0 compares the first and reports the second (`same_length`) |
| NEW-04 | a recording says which configuration it was made under | **disproved, fixed** | CFG-04 |
| NEW-05 | host speed and host load do not change the machine | **proven with limits** | one game, 120 vsyncs: under 10 CPU hogs and with the frame limiter on, the baseline's history equals the idle unlimited run (table above); `test_step.py`, `test_restore.py` under load |
| NEW-06 | a second client can observe a running VM | **proven with limits** | yes, during a blocking `run` too: each connection has its own server thread. `test_exactness.py` (0.11.0) polls `state` on a second connection during one blocking `run` (the count is a metric and must be above zero) and during an `async` run: end record and END equal. The audit's "0 polls during a blocking run" was its own test: `Instance.client()` returns the instance's one `Client`, so its second client shared the first one's connection and lock (defect 12). Limit: what a running VM answers is a sample, not a stop |
| NEW-07 | equal machines give equal state bytes, whichever process saved them and whatever it loaded before | **disproved, fixed** | false up to 0.10.0: a state held three kinds of host address (each GIF path's buffer, each SPU2 voice's `SBuffer`, the PS1 CD-ROM's `pTransfer`, which is null until the first load) and the `readAmount` counters. Found as END differences between processes with every REC equal (defect 11). 0.11.0 saves them as zero; `test_moments.py`: states saved at the same instant by two processes are equal entry by entry, and END is compared across processes and across loads in every one of its variants |
| NEW-08 | `activity` reports the devices without changing them | **proven with limits** | `test_moments.py`: one process asks `activity` at every vsync stop of a whole run, another never: REC equal at all 8,750 vsyncs (game) and 2,800 (BIOS), END equal at the end. What it reports is PCSX2's device state as it stands (a disc read in flight, the IPU, DMA start bits, card addresses, voices, scheduled events); that those fields mean what their names say is by reading the emulator |
| DISC-01 | `profile discover` applies nothing and puts the machine back | **proven with limits** | `test_discover.py` on the test program: tick PC, probes, write watches and checkpoints as before, equal region hashes and EE cycle before and after; the draft is marked as a draft and carries the running program's crc. Limits: hashes and the EE cycle at one instant, not END; while it works it is not neutral (it arms write watches, OBS-10, and presses buttons from a checkpoint) |
| DISC-02 | the tick PC it proposes is the main-loop top | **proven with limits** | test program and its discovery variant: the true loop top, verified by stepping in two states, confidence high (`test_discover.py`). One commercial game, `test_discover.py` from three states (a menu, two of gameplay): the profile's tick PC is the first of 6, 10 and 21 loop heads, verified in each; confidence medium with one state, high when a second state is given. 0.11.0: the verification records `path_may_run_through` and lowers the confidence when it is true; it no longer looks at the constant `exact` |
| DISC-03 | its counter and generator proposals are the game's | **disproved, fixed** | false at 0.11.0 on one commercial game: the hand-made profile's loop counter was not among the 2 or 3 proposals and its vsync counter was 6th or 20th of 30 (two gameplay states). Causes, measured: the loop counter is in the scratchpad, where no write watch was placed, and the kind was then decided by where in the frame the word changes, which says nothing (that game counts after the vertical blank); the vsync counter had the right evidence and was sorted by value. Changed (the Python side, after 0.11.0): every candidate is read at each of 64 ticks and over a free run, and one that misses a tick is rejected with its count; write watches cover the scratchpad; the writer's stack decides the kind when every tick takes one vsync, counting where a state lags; a word written by another thread is listed under both kinds at confidence low. Now, same game, three states (`test_discover.py`, 18/18 each): the profile's loop counter is the first of 22 to 28 proposals (1 to 3 share its confidence, high), its vsync counter the first of 20 to 28 and the only one at high. Failing controls on the test program's discovery variant: a counter in the scratchpad written after the vertical blank must be a loop counter, a word that counts on 31 passes of 32 must be rejected (it is: "+1 on 62 of 64 ticks"), and `test_offline.py` holds the classification rule with a lagging run. Limits: one game; no measured state lagged, so the words written by another thread stayed undecided (19 to 27 per state); only aligned u32 counters in main memory and the scratchpad are searched; "the main loop's stack" is the megabyte below the stack pointer at the tick PC, so a thread whose stack lies inside that megabyte would pass for the main loop; "first" among several true counters of passes is a ranking (the one written closest to the loop), not a fact of the game; the generator part is unchanged (right on the test program, no generator named by that game's profile) |
| DISC-04 | its pad word and latency proposals are the game's | **disproved, fixed** | false at 0.11.0 in one of two gameplay states of one commercial game: none of 5 words was the profile's pad word, and a latency of 2 ticks was reported with confidence high where the profile says 3. Causes, measured: that state had been saved with the stick held; the game's word changed on the third tick after the experiment's first neutral pad, inside the two-tick window that measured noise, and was thrown out as noise; the proposal then fell to a raw word (the pad library's buffer), whose latency of 2 is true of that word. Changed (the Python side, after 0.11.0): a neutral pad for 8 ticks before anything is measured; the words are reported as a chain of links with a latency each and a kind (raw: 0 = pressed; game: 1 = pressed; edge); the proposal is the first game word, and a raw-only result says that it is not the game's own and is at most confidence medium; every word is read through a second run with another pad schedule and must show the history the first run predicts. Now, same game, three states (one saved with the stick held, one with a button held): the profile's word is the first of 7 in each, latency 3 in each with "the first link shows a button after 2", chain of three links (2, 3, 4 ticks); in the second run both game words and the three edge words are as predicted and the two raw words are not (they are filled in turn, so they have no single latency). Failing controls on the discovery variant: discovery started with buttons held must find the same word; a raw word that shows a button a tick earlier must not be the proposal; `profile verify` with a latency one too high must fail. Limits: one game, two buttons (L2, R2); the variant's chain is simulated at its first link (the test writes the word a pad library would fill), so no repository test has a controller reach a program through the pad modules |
| DISC-05 | `profile verify` passes a right profile, fails a wrong one, and applies nothing | **proven with limits** | `test_discover.py` on the discovery variant: the program's own profile passes in every field (tick PC over 120 ticks, both counters on every tick and over a free run of 37, the pad word in one bit per button with the stated latency); four wrong profiles fail in the right field and say what was measured (the decoy as loop counter: fewer ticks than measured; a word that is no counter; a latency of 3 where 2 was measured; an edge word as pad word; a tick PC that is never passed, after which the rest is "not checked"); tick PC, checkpoints, region hashes and the EE cycle are as before. One commercial game: its hand-made profile passes every field in three states. Limits: the hashes and the EE cycle at one instant, not END; while every tick takes one vsync it cannot tell a counter of ticks from a counter of vsyncs and its note says so; `rng` and a project's own names are not checked; one state proves one mode |
| DISC-06 | what discovery and `profile verify` report as a count or a latency is not shifted by their own instruments | **proven with limits** | by construction, checked by reading the code: counts and latencies come from memory reads at tick stops (snapshots and `step_ticks` reads: read-only, OBS-09) with only the tick PC armed (OBS-04); the write watches that shift timing (OBS-10) are armed for three ticks per batch to ask who writes a counter and for the generator's writes, never while a latency or a count is taken, and `profile verify` arms none. Measured agreement: discovery's pad latency, `profile verify`'s and the hand-made profile's are equal on one game in three states and on the discovery variant. Limits: the tick PC must be a pure branch target for the armed tick itself to be neutral (`path_may_run_through`, reported by both); discovery as a whole is not neutral while it works (DISC-01) |
| REC-01 | a boot-rooted recording replays on the same build to the same machine | **proven with limits** | `test_regen.py`: the BIOS with two controllers (800 vsyncs), the test program (1,199 vsyncs, 1,189 ticks), a three-take chain with one take recorded in another process. What the comparison sees: per vsync ee_cycle, iop_cycle and the hashes of the default 12 regions; per tick the profile's words and the EE cycle. What it does not: VU1 memory, GS memory, device internals, END |
| REC-02 | recordings made on the previous base regenerate identically on this one | **proven with limits** | `test_regen.py --record-app` in full, 18/18 (2026-12-05, on engine 0.10.0 and again on 0.11.0): recorded by the v2.9.114 build, regenerated by it and by this build: BIOS 800 of 800 vsyncs, test program 1,199 of 1,199 vsyncs and 1,189 of 1,189 ticks, one game 8,749 of 8,749 vsyncs and 8,197 of 8,197 ticks, by vsync and by tick ([UPSTREAM_SYNC.md](UPSTREAM_SYNC.md#what-survives-an-upstream-update-measured)). "Identical" is REC-01's instrument: states of two save versions cannot be compared entry by entry |
| REC-03 | the comparison can fail | **proven** | `test_regen.py`: another button at vsync 260 of the BIOS recording is seen within three vsyncs; the test program under the other timing model differs by 1 EE cycle at vsync 10 and in its timer word at tick 1 |
| REC-04 | every state of a recording is saved again at its instant | **proven with limits** | `test_regen.py`: same tick and vsync in the take, the replaying build's save version, the file exists; each take starts where the previous replay ended (cycle counts, hashes, words). The regenerated state's content is not compared with the original's (across bases it cannot be; on one build it could be since 0.11.0 and is not yet) |
| REC-05 | the `tick` alignment keeps a replay on the game's logic when emulated timing differs | **untested** | both alignments were only ever run where timing did not differ (they then give the same run); no pair of builds with a measured timing difference was replayed |
| REC-06 | a recording says which configuration it was made under | **proven with limits** | the launch settings, BIOS and disc identity and the engine's configuration fingerprint are stored and compared at regeneration. The fingerprint at `begin` is the power-on one, and PCSX2 changes the game-fix set when the game's executable starts (measured on one game: one key, `gamefixes`); 0.11.0 also stores the fingerprint at `finish` (`engine.fingerprint_end`) and compares it. Memory-card contents written during a take are not carried |

## Where the next audit continues

Done since the audit (0.11.0): input-log replay on a game with sticks and two
slots, saves at awkward moments, thousands of vsyncs after a restore, a state
file across processes, cold-boot repeatability. What is still open, in order
of value for a project that cites this tool:

1. **A second game, and other moments.** Everything on this page about a
   game is one game and one route. Run `test_moments.py` with another game
   and script: one that streams sound from the disc, runs heavy VU1 programs,
   and **writes to a memory card** (upstream refuses a state load for 300
   vsyncs after a card write, and a state does not carry the card image: both
   untested here; CARD-01, CARD-02, CARD-03).
2. **A program that reads two controllers** (REPLAY-11): on the measured game
   the second pad's input never reached memory, so two slots at once are
   proven only at the emulator's side and on the BIOS.
3. **A stop inside a block** (OBS-06): a stop probe at a PC a path runs
   through still ends that path's block (0 to 1 EE cycle measured). The design
   that would make it exact is in [ROADMAP.md](ROADMAP.md#an-exact-stop-probe-inside-a-block-design-note);
   it was not attempted.
4. **Idle equals upstream** (OBS-15): needs a build with the hooks compiled
   out, then timing model 1 against it by END at the same vsync. Since 0.11.0
   three of the hooks also change what a save writes (not what the machine
   computes): a state file is no longer byte-equal to upstream's in those
   fields.
5. **`mem_write` on code, and register writes** (MEM-03): self-modifying
   consistency through each address spelling and on the IOP during a cache
   flush; v1 `write_register` and `set_pc` run on the client thread.
6. **Audio content** (AUD-01, AUD-02): two taps of one span byte-compared,
   and a tap across a state load against the uninterrupted tap; marks against
   IOP cycles.
7. **GS**: fields against an independent rendering of a GS dump; field parity
   in replies; hardware renderers (GS-03 is one renderer, one game, 60
   vsyncs); the Null renderer aborts on this base (an upstream assertion at
   the first primitive that asks for coverage alpha).
8. **Recordings**: the `tick` alignment under a real timing difference
   (REC-05); regenerated states compared entry by entry with the originals on
   one build (REC-04); `profile discover` on more games (DISC-02 to DISC-06
   rest on one game and the test program): a game at half the field rate or
   one that lags, where the two kinds of counter separate by counting; a game
   whose logic runs in a thread; a loop per mode; and a test program that
   reads the pad through the BIOS's pad modules (the discovery variant's pad
   chain starts at a word the test writes).
9. **A visible window** (OBS-12), a second machine, Linux, Windows, a native
   x86-64 host, MTVU and a full base ini: nothing here was run there.
10. **Emulator tests in CI**: every row is a hand run.
11. Smaller: the tick counter across restores (NUM-04), a timed-out run
    (STEP-04), frame flag bit 7 (FMT-04), the 0.7.0 recording fixture
    (REPLAY-02), host input (REPLAY-08, PAD-02), the frame-rate rescale on
    load (SAVE-08), `cpuRegs.code` saved as zero like the other host fields
    (it would end the instrument's last mask, and needs the proof that no
    path reads it after a load).


## The inventory as found at 0.8.0

The claims as they were found by reading every doc, tool description, code
comment and test at commit `23474dc19` (engine 0.8.0), before anything was
measured or changed: where each is stated, the check that stood behind it,
and the assessment then (PROVEN, PROVEN-WITH-LIMITS, WEAK, UNTESTED,
CONTRADICTED). Line numbers refer to that commit. It is kept because it says
where each claim lives; the status table above says where each stands now.
"Configuration recorded today" and "Launcher ini settings" describe 0.8.0:
since 0.10.0 the configuration is recorded and the generated ini writes the
reference values ([The reference configuration](#the-reference-configuration)).

### Limits of the tests as they stood at 0.8.0

Read these once; the tables refer to them as L1 to L7.

- **L1. No emulator test runs in CI.** The CI workflow only asserts that each
  emulator test prints `SKIPPED` (`.github/workflows/agent-ci.yml:120-126`).
  Every result quoted in the docs was produced by a person, on one machine
  (Apple Silicon, the x86_64 build under Rosetta 2), and transcribed.
- **L2. The commercial-game results are "one game, by hand".** With no game
  given, the four game tests run on the fork's test program
  (`agent/tests/testprog/build.py`), which has no pad read, no IOP work of its
  own, no VU0/VU1, no FPU, no SPU2 sound, no CDVD, no code loaded at run time
  and about ten compiled blocks.
- **L3. No baseline is a free run.** In `test_step.py`, `test_restore.py` and
  `test_observer.py` every run, the reference included, halts and hashes at
  every tick or vsync. In `test_game.py` the "free run" is a hash-only capture
  with the tick PC armed and symbols loaded (`test_game.py:70-77`, `:104`,
  `:131`); the one capture-free run is only timed (`test_game.py:146-147`).
- **L4. `test_game.py` never compares iop_cycle.** All its determinism checks
  go through `pxfs.diverge`, which tests root hash and ee_cycle per vsync
  (`agent/python/pcsx2dbg/pxfs.py:506`) over the common prefix of the two
  stores (`pxfs.py:494`); the second store's length is not asserted.
- **L5. The root hash does not cover the whole machine** ("What the instruments cover" above).
- **L6. `restore_frame`'s `verified` is a root-hash comparison** at each
  replayed vsync, over the regions the store holds. Cycle counts are in the
  store but are not compared (`pcsx2/DebugTools/AgentStore.cpp:881-912`,
  `:2010-2011`).
- **L7. Defaults.** Unless a row says otherwise: software renderer (13),
  MTVU off (PCSX2's default; `--mtvu` exists only on `test_step.py`,
  `test_restore.py` and the first instance of `test_bios.py`), presentation
  off, hidden window, null audio backend, no frame limiter, fast boot,
  patches off, PCSX2's default speed hacks on (see "Launcher ini settings"),
  timing model 3, no host load.

Shorthand for what a check compares:

| Name | Compared |
|---|---|
| DIV | `pxfs.diverge`: per vsync, root hash and ee_cycle, common prefix (L4) |
| REC7 | `test_step.py`: per tick, stop reason, tick, vsync, ee_cycle, iop_cycle, root hash, ee_ram hash (as a SHA-256 of the record list) |
| REC6 | `test_restore.py`: per tick, stop reason, tick, ee_cycle, iop_cycle, root hash, ee_ram hash |
| REC3 | `test_observer.py`: per vsync, ee_cycle, iop_cycle, root hash; "in" = set membership of the records, not sequence equality |
| VER | `restore_frame` reply `verified` (L6) |
| END | one root hash at the end of the run |

### Claims

Columns: the claim (key words quoted), where it is stated, the check that
stands behind it (file:line and the label in the test source), what the check
compares and for how long, the configuration, the assessment, and for WEAK or
UNTESTED rows an experiment that would falsify the claim. Doc paths are under
`agent/docs/` unless they start with another folder; `mcp.py` is
`agent/mcp-server/pcsx2_agent_mcp.py`; engine files are under
`pcsx2/DebugTools/`.

#### Run control and stops

| ID | Claim | Where stated | Check (source label) | Units, horizon | Configuration | Assessment | Falsifier |
|---|---|---|---|---|---|---|---|
| STEP-01 | "Stops at a vsync boundary are exact" for `run {vsyncs}` | DETERMINISM "Exact" row 1; AGENT_GUIDE:46; mcp.py:70; AgentRun.cpp:13-14 | none compares a run stopped at vsyncs with a run not stopped. Nearest: `test_step.py:306` (both sides stop every tick), `test_observer.py:173` (both stop every vsync) | REC7 / REC3 between two stopped runs | L3 | WEAK | From one checkpoint: one `run {vsyncs:600}` under a hash-only capture against 600 `run {vsyncs:1}`; compare ee_cycle, iop_cycle and root per vsync |
| STEP-02 | `halt` sent while the VM runs lands "at the next vsync boundary" and is exact | DETERMINISM "Exact" row 1; AGENT_GUIDE:46; API:161; MCP_TOOLS:72 | none: no test sends `halt` to a running VM and compares | none | none | UNTESTED (code: the request runs at the vsync message pump and exits Execute after that vsync's event processing, AgentRun.cpp:683-708) | Two runs from one checkpoint with a hash-only capture; in one send `halt` at random host times and resume; compare REC3 per vsync |
| STEP-03 | The v1 `pause` "lands at the next vsync boundary (exact)" | DETERMINISM "Perturbing" table; PROTOCOL_V1:78 | `v1_smoke.py:135` "pc and cycles frozen while paused" (a paused VM stays paused) | two reads 0.1 s apart | BIOS, limiter on, host RTC | UNTESTED | As STEP-02 with v1 `pause`/`resume` |
| STEP-04 | A run that times out is "halted at the next vsync boundary" and can go on | API:230-233; MCP_TOOLS:54 | none | none | none | UNTESTED | Force a timeout mid-script, resume, compare with the uninterrupted script |
| STEP-05 | Tick stepping: each single-tick run is exactly one pass of the game's main loop | README:11-12; AGENT_GUIDE:33; TESTS "Tick stepping is exact" | `test_game.py:121` "{n} single-tick runs: stop on the tick PC, loop counter +1 each" | one u32 per tick, 200 ticks | cold boot, tick armed | PROVEN-WITH-LIMITS: one memory word; holds for a tick PC that is the loop top; L1, L2 | |
| STEP-06 | Halting at the tick PC or a stop probe equals not halting (same probes armed) | DETERMINISM "Exact" rows 2-3 and the contract table | `test_observer.py:185` "tick PC armed, halting at every tick: every vsync record is one of the unarmed run's"; `:193`, `:217`, `:227`, `:239`, `:261`; `test_game.py:168` "tick-stepped ({n} halts) equals the free run" | REC3 "in" (at least n/4 records at `:185`, at least one at the others); DIV over the stepped frames, more than 10 required | test program 60 vsyncs; one game 120 vsyncs by hand | PROVEN-WITH-LIMITS: set membership, not sequence equality; one record satisfies four of the checks; L1-L4 | |
| STEP-07 | `step_ticks` is "Deterministic under host load"; a script through it is "byte-identical" to `pad_set` (paused) + `run` | API:225-226, :258-265; MCP_TOOLS:60; DETERMINISM "Exact" last row | `test_step.py:305` "{n} step_ticks runs byte-identical (idle and under load)"; `:306` "pad_set + run (legacy) runs equal the step_ticks runs" | REC7, 600 ticks, 3 idle + 3 loaded + 2 legacy runs, fresh instance each | from one state file; `yes` processes as load | PROVEN-WITH-LIMITS: "byte-identical" is equality of digests of 7 fields per tick; the load is recorded, not verified to contend; `:306` is a subset test and is vacuous with `--legacy-runs 0`; on the test program the pad is ignored, so pad timing is not exercised (L2); L1, L3 | |
| STEP-08 | The `exact` field of a stop says whether the stop is exact ("If `exact` is false the address is not a block start") | PROFILES:125-128; listed without definition in AGENT_GUIDE:34, API:158, MCP_TOOLS:54, RECIPES:66 | none | none | none | CONTRADICTED: the engine writes `exact: true` for every vsync, tick, pc, probe, pause, breakpoint and memwatch stop (AgentRun.cpp:468, :540, :553, :572; AgentWatch.cpp:604); only a halt that timed out is false (AgentRun.cpp:714). The flag is a constant, not a measurement, and the PROFILES check can never fail | |
| STEP-09 | "Stops at a PC are exact" / "stops at a stop probe are exact" | AGENT_GUIDE:47; API:176; mcp.py:70; IMPLEMENTATION:135-137 | the STEP-06 checks | as STEP-06 | as STEP-06 | PROVEN-WITH-LIMITS for agent stop probes. Not for a v1 breakpoint on the IOP, which upstream checks inline, so the halt drops the block's earlier cycles (iR3000A.cpp:1729-1731; the 0.8.0 changelog describes the same defect for probes before the fix) | |
| STEP-10 | While the VM runs, state-changing commands "run on the emulator's CPU thread ... at the next vsync" | API:34-38, :561; IMPLEMENTATION:97-99 | none | none | none | UNTESTED as to effect (code agrees: VMManager.cpp:3006). Which vsync is decided by host timing; only a paused VM makes it reproducible. Not stated in the docs for reads | Send `mem_write`/`probe_add` to a running VM at a random time; show the run is reproducible only when paused |

#### Observer effect

| ID | Claim | Where stated | Check (source label) | Units, horizon | Configuration | Assessment | Falsifier |
|---|---|---|---|---|---|---|---|
| OBS-01 | Inline `count` probes on the EE have "no observer effect" | AGENTS.md:7; README.md:13; agent/README.md:10; AGENT_GUIDE:51, :167; API:175; MCP_TOOLS:86; RECIPES:197; IMPLEMENTATION:132; mcp.py:70, :903; AgentRun.cpp:97-100; `pcsx2/x86/ix86-32/iR5900.cpp:1727-1729`; DETERMINISM "Exact" row 4; TESTS "Probes have no observer effect" | `test_observer.py:203` "{n} inline count probes: every vsync's cycles and hash equal the unarmed run"; `test_game.py:191` "{n} inline probes armed: hash log equals the free run (no observer effect)" | REC3 sequence equality, 60 vsyncs; DIV, 600 vsyncs | test program: 6 PCs, three of them mid-block (`test_observer.py`), 3 PCs none mid-block (`test_game.py`: one never executed, one is the armed tick PC). A game: 1 PC (the tick PC) in `test_observer.py`; up to 1,200 function entries with `--symbols` in `test_game.py`, by hand | PROVEN-WITH-LIMITS: cycle-level proof for mid-block PCs exists only on the test program (6 PCs, about ten blocks); on a game with many probes the proof is root hash and ee_cycle without iop_cycle (L4) against a baseline that is itself a capture with the tick armed (L3); L1, L2 | |
| OBS-02 | Inline `log` probes and table `trigger {pc}` have no observer effect | same sentences ("count/log", "table triggers") | none: no check compares a run with a `log` probe or a PC-triggered table against a run without. `test_bios.py:333` checks the trace file size | none | none | UNTESTED (same emit path as `count`, plus a queue write that can block the CPU thread in host time, AgentCore.cpp:747-759) | REC3 from one checkpoint with and without 1,000 `log` probes and a PC-triggered table |
| OBS-03 | Inline probes on the IOP have no observer effect | same sentences (no CPU qualifier) | `test_bios.py:343` "IOP inline probe counts" (hits > 0) | a count | BIOS | UNTESTED | REC3 on a game with IOP load, IOP count probes on module entry points, against none |
| OBS-04 | Whole probe blocks (0.8.0): arming the tick PC or a stop probe at a PC "every path reaches by a branch or jump" changes "nothing": every vsync's ee_cycle, iop_cycle and hashes | DETERMINISM "Whole probe blocks"; AGENT_GUIDE:47-50; API:177-180; RECIPES:200-203; PROFILES:52; mcp.py:70-71; AgentDebug.h:49-51 | `test_observer.py:179` "tick PC armed (never halting): every vsync's ee_cycle, iop_cycle and hash equal the unarmed run"; `:250` | REC3 sequence equality, 60 vsyncs (120 on one game, by hand) | one instance, one checkpoint, every variant after `jit_reset {cpu:"ee"}` | PROVEN-WITH-LIMITS: one PC per program; the unarmed reference also halts and hashes at every vsync (L3); L1, L2 | |
| OBS-05 | The same for an IOP stop probe "at the IOP's exception vector" | DETERMINISM contract table and evidence paragraph | `test_observer.py:212` "IOP stop probe at a block start (the exception vector), not halting: equals the unarmed run"; `:217` | REC3, 60 vsyncs | as OBS-04; the PC is a hard-coded constant; the IOP code cache is not reset between variants | PROVEN-WITH-LIMITS: one address; that it is a block start is assumed, not checked; the test program gives the IOP almost nothing to do | |
| OBS-06 | A stop probe at a PC that a path runs through: the effect is "Bounded, and the same in every run with that probe armed" | DETERMINISM contract table; API:179; RECIPES:203 | `test_observer.py:261` "stop probe at a PC one path runs through: halting or not, the armed runs agree" (test program only); `:227` (IOP). Armed against unarmed is a metric (`:257`, `:223`) | REC3 "in" | test program | PROVEN-WITH-LIMITS for "armed runs agree"; "Bounded" is UNTESTED: no bound is stated or measured (one figure: 1 cycle at the second vsync on the test program) | Measure the drift against the unarmed run over 10,000 vsyncs on a game, for a probe inside a hot loop |
| OBS-07 | A capture without state keyframes, "with contents and fields", is "identical to the free run over 600 frames" | DETERMINISM "Exact" row 5; mcp.py:952 | `test_game.py:203` "capture without state keyframes (contents+fields) equals the free run" | DIV, 600 vsyncs | the reference is also a capture (hash-only) | WEAK: both sides capture (L3); no iop_cycle (L4); GS memory is not hashed, so an effect of the per-vsync field read on the GS cannot show; under MTVU the field read waits for the VU1 thread (AgentTaps.cpp:335-336) and no check runs that way | REC3 from one checkpoint, capture on against off, also with MTVU on and with a hardware renderer |
| OBS-08 | State keyframes in a capture are "no longer perturbing since 0.4.0" ("`test_game.py` also reports no differing frame") | DETERMINISM "Perturbing" row 1; AGENT_GUIDE:268 ("cost speed, not exactness") | `test_game.py:227` is a **metric** ("state_keyframed_capture_first_frame_differing_from_free_run"), and its own comment (`:224-225`) says the run "may drift". The required check `:229` compares two keyframed captures with each other | DIV, 600 vsyncs, reported not required | one instance | CONTRADICTED: `mcp.py:952` and MCP_TOOLS:116 say "0 = no rewind and no observer effect", which implies an effect at the default; the test comment says "may drift"; DETERMINISM says none. The only required check has the keyframes on both sides | Make `:227` a required check; add REC3 with and without `state_every` |
| OBS-09 | "Watch tables, audio tap, GS reads, memory reads" are "read-only taps" | DETERMINISM "Exact" row 6; agent/README.md:10-12 | none: no check compares a run with any of the four against a run without | none | none | UNTESTED. By code: tables and memory reads use direct pointers (AgentCore.cpp:559-672); the audio tap is a flag and a call per mixed sample (`pcsx2/SPU2/spu2.cpp:518-521`); GS reads are GS-01/GS-03 | REC3 from one checkpoint with each tap on against off; for memory reads, poll `mem_read` over `ee_hw`/`iop_hw` every vsync |
| OBS-10 | Memory watches have "no observer effect" | README.md:13-14; agent/README.md:10-12 | none | none | none | CONTRADICTED by DETERMINISM "Perturbing" (memwatches: "event timing can change"), AGENT_GUIDE:263, API:469, MCP_TOOLS:140. The size of the effect is not measured anywhere; arming also resets the EE recompiler (`pcsx2/DebugTools/Breakpoints.cpp:767-789`) | |
| OBS-11 | Presentation off or on has "no effect on emulation" | AGENT_GUIDE:274; API:80, :104; MCP_TOOLS:158; AgentDebug.h:29-31; AgentCore.cpp:1525 | `test_bios.py:833` "presentation off: footprint flat over 3,000 vsyncs" (host memory) | megabytes | no instance in any test runs with presentation on | UNTESTED | REC3 and field pixels with `present` on against off |
| OBS-12 | Hidden window, host input off, null audio, no hotkeys: "None of this changes emulation" | SAFETY:69-72; launcher.py:168 | none; every test launch is hidden | none | none | UNTESTED. The sentence also sits beside settings that do change emulation (fast boot, patches off, renderer) | Two instances from one state, hidden against visible, DIV plus iop_cycle |
| OBS-13 | `jit_reset` "does not change timing" | API:167; MCP_TOOLS:92; mcp.py:911; DETERMINISM model paragraph | `test_restore.py:236` "jit detours at {positions}: every later tick equals the straight run" | REC6, 500 ticks, resets at 3 ticks | fresh instance from a state | PROVEN-WITH-LIMITS: true only with canonical blocks; the tool text is unconditional, and the same tool's `probe_blocks` argument changes the timing model; L1-L3 | |
| OBS-14 | Arming or disarming a probe mid-run: "the cache drop itself is timing-neutral since 0.4.0" | DETERMINISM "Perturbing" row 6 | covered only through OBS-13 and the per-variant `jit_reset` in `test_observer.py` | as OBS-13 | as OBS-13 | WEAK: no check arms or disarms in the middle of a run and compares. A probe on a ROM address resets the whole recompiler instead of clearing a range (AgentRun.cpp:189-216) | Arm and disarm a branch-target stop probe at tick 100 of a 500-tick script; compare REC6 with the straight run |
| OBS-15 | "with no agent connected the emulator must behave like upstream" | CONTRIBUTING:17-20 | none | none | none | CONTRADICTED: canonical block shapes are on by default with or without a client (AgentCore.cpp:67-70; `pcsx2/x86/ix86-32/iR5900.cpp:2398`; `pcsx2/x86/iR3000A.cpp:1721`), and "Timing differs from earlier builds from the first block" (CHANGELOG:513). Upstream timing is the opt-in | |
| OBS-16 | v1 breakpoints, memchecks and split probe blocks perturb (stated as perturbing) | DETERMINISM "Perturbing" | `test_observer.py:244` "test program: split probe blocks time differently from the unarmed run" | REC3 must differ | test program | PROVEN-WITH-LIMITS for split blocks; UNTESTED for v1 breakpoints and memchecks (no measurement of size) | |

#### Save states, checkpoints, restore

| ID | Claim | Where stated | Check (source label) | Units, horizon | Configuration | Assessment | Falsifier |
|---|---|---|---|---|---|---|---|
| SAVE-01 | A state saved by this fork replays exactly: "live run vs loaded state: byte-identical over 120 frames (BIOS, MTVU on and off) and 240 frames (game); 4 separate processes replaying one state file: identical" | DETERMINISM "Exact" row 7; AGENT_GUIDE:59; RECIPES:506; MCP_TOOLS:98; mcp.py:72, :918; AgentRun.cpp:1701-1707 | `test_bios.py:389` "replay after state_load is deterministic (30 vsyncs)"; `test_game.py:340` "two parallel instances, same state file: identical hash logs (300 frames)"; `test_restore.py:236` "file detours ..." | END after 30 vsyncs (BIOS); DIV 300 vsyncs, two instances; REC6 500 ticks | BIOS: one instance, MTVU as the ini says unless `--mtvu`; game tests as L7 | PROVEN-WITH-LIMITS: the figures in DETERMINISM (120 and 240 frames, both MTVU settings, four processes) are not what the repository checks perform: the BIOS check is one end-state root hash after 30 vsyncs, the parallel check has two instances, MTVU is one setting per invocation. The strong evidence is `test_restore.py` (per tick, both cycle counts). L1-L5 | |
| SAVE-02 | Restore-then-run equals the straight run after `checkpoint_restore`, `state_load` or `jit_reset`: "every later tick's stop reason, tick, ee_cycle, iop_cycle, root hash and ee_ram hash" | DETERMINISM "Canonical block shapes"; AGENT_GUIDE:62; API:289-302; RECIPES:492; mcp.py:72-73 | `test_restore.py:236` "{kind} detours at {positions}: every later tick equals the straight run" (three kinds); `:240`; `:244` "mixed detours ... under {n} `yes` processes equal the straight run" | REC6, 500 ticks, detours at 3 ticks, 40-tick detour | fresh instance per variant from one state; one loaded repetition | PROVEN-WITH-LIMITS: the straight run is tick-stepped and hashed too (L3); the upstream-blocks control that shows the test can fail is a metric (`:254`) and "none in this window" passes; the Metal and MTVU runs quoted in DETERMINISM were by hand; L1, L2, L5 | |
| SAVE-03 | The same after `restore_frame` | AGENT_GUIDE:62-65; API:292-296 | none: `test_restore.py` has no `restore_frame` detour. Only VER checks exist (`test_game.py:253`, `test_bios.py:528`) | VER | | WEAK: VER shows the replay reached the recorded hashes, not that what follows equals a run that never restored, and not in cycles (L6) | Add a `restore_frame` detour to `test_restore.py` |
| SAVE-04 | "`exact:false` saves continue identically too" | DETERMINISM "Canonical block shapes", third bullet | none (a hand measurement on 0.3.0 is quoted) | none | none | UNTESTED | A `state_save {exact:false}` variant in `test_restore.py` |
| SAVE-05 | A state saved by this fork restores "the pad it was saved with"; the pad held before a load does not matter | DETERMINISM "Fork fixes" item 4; API:277, :309; AgentDebug.h:155-159 | `test_game.py:421` "state_load / checkpoint_restore restore the pad saved with the state"; `:437` "same input after a state load, different pad before it: identical runs"; `:402`, `:404` | the emulator's pad object (`input_status`); DIV 60 vsyncs | one instance | PROVEN-WITH-LIMITS: the pad object is checked, not a guest read; `:437` is a tautology on the test program (it ignores the pad); DualShock 2 slots only (AgentInput.cpp:149-154); button pressure is reduced to pressed/not pressed; L1, L2 | |
| SAVE-06 | `checkpoint_restore` restores the v1 pad hold in force at the save | DETERMINISM fourth bullet; API:279 | `test_restore.py:238` "checkpoint_restore brings back the pad hold of the save (reply pad_hold)"; `:240` | the reply's `pad_hold` (holding, buttons, lx, ly); REC6 | fresh instance | PROVEN-WITH-LIMITS: a reply field; right-stick values not compared; a missing "before" passes; on the test program a wrong hold changes nothing | |
| SAVE-07 | Exact loads restore "SPU2 voice decoding" exactly | DETERMINISM "Fork fixes" item 1; API:306; `pcsx2/SaveState.cpp:658-673` | none dedicated. Indirect: root hash (SPU2 RAM and registers) in game runs by hand | root hash | the test program is silent | WEAK: the hash sees the SPU2 output area only where the game's sound reaches RAM; no audio comparison across a load | Tap audio across a load made mid-voice; compare the WAV with the live continuation, sample by sample |
| SAVE-08 | Exact loads keep the saved event scheduling; "vsync timing is still rescaled if the frame-rate settings differ" | DETERMINISM "Fork fixes" item 2; `pcsx2/SaveState.cpp:54-61`, `:108-109` | none for the rescale path | none | none | UNTESTED. When the settings differ the load is not exact and no reply says so; the exact path is chosen by the presence of the entry's name alone (`pcsx2/SaveState.cpp:1464-1469`) | Load a state under a different frame-rate setting; confirm the reply warns |
| SAVE-09 | A game state loaded into a VM that never booted the game diverges, and `state_load` warns | DETERMINISM "Pitfalls"; AGENT_GUIDE:241 | `test_game.py:327` "state_load into a VM that booted the game: no warning" | absence of a key | second instance | PROVEN-WITH-LIMITS: only the good case is checked; the warning's condition is "has booted an ELF, or no disc serial" (AgentRun.cpp:1854), not "booted this game" | |
| SAVE-10 | `restore_frame` is "verified by hashes" on every replayed frame | agent/README.md:16-17; AGENT_GUIDE:59-61; API:405; MCP_TOOLS:122 | `test_bios.py:528` "restore_frame {f} verified"; `:758`; `:773`; `test_game.py:253`; `:402`; `test_observer.py:304` | VER; at most 59 replayed vsyncs | BIOS and game tests | PROVEN-WITH-LIMITS: root hash only, no cycle counts (L6); a store with fewer regions verifies fewer; the test reads back nothing itself | |
| SAVE-11 | A state "runs under whichever model the instance has" and carries no block shapes | DETERMINISM "Whole probe blocks" | `test_observer.py:304` (a store recorded under split blocks restores from whole) | VER, one frame, two regions | | PROVEN-WITH-LIMITS | |

#### Replay and input

| ID | Claim | Where stated | Check (source label) | Units, horizon | Configuration | Assessment | Falsifier |
|---|---|---|---|---|---|---|---|
| REPLAY-01 | "A start state plus the applied pad per vsync is enough to replay a run exactly"; "replay input tick for tick" | README.md:19; RECIPES:291; mcp.py:53 | `test_bios.py:692` "a replay of the two-port log equals the run it was recorded from (hash logs)"; `:738` "two replays of the format-1 log are the same run (hash logs, 200 frames)" | DIV, 16 vsyncs; DIV, 200 vsyncs | BIOS menus, second instance | WEAK: at `:692` the "recorded" side is a new run with the timeline installed directly, not the recording run (which had no capture); `:738` compares a replay with a replay, with no stored expectation; no input-log replay check exists on a game; no iop_cycle (L4) | Record an input log and a hash-only capture during play of a game that reads the pad; replay from the start state under a capture; compare REC3 per vsync |
| REPLAY-02 | Recordings made before 0.8.0 with the tick armed replay exactly with split probe blocks | DETERMINISM "Recordings made before 0.8.0"; CHANGELOG:25-36 | none in the repository (TESTS says "Also checked by hand ... not a repository test"). Mechanics: `test_observer.py:239`, `:304` | by hand: 300 ticks, cycles and hashes | test program and one game, by hand | WEAK (by hand; DETERMINISM itself notes the game matched under either model "by luck") | Keep a 0.7.0 hash log of the test program as a fixture and replay it in a test |
| REPLAY-03 | `restore_frame` and `inputs.replay()` select the recording's timing model | DETERMINISM table; CHANGELOG:31-34 | `test_observer.py:304` "restore_frame on {label}, from whole blocks: switches to split and verifies frame {n}"; `test_offline.py` timing checks (no emulator) | reply fields and VER, one frame | | PROVEN-WITH-LIMITS: the switch is not undone afterwards (AgentStore.cpp:1895-1899; inputs.py:244-246); a log without a header is assumed model 2, also when it was really model 1 | |
| REPLAY-04 | "a replay arms the same ones" (the stop probes a store was recorded with) | FORMATS:42-43 | none | none | none | CONTRADICTED by code: `restore_frame` compares and warns (AgentStore.cpp:1970-1979); `inputs.replay()` arms nothing and only warns on a tick-PC mismatch (inputs.py:267-273) | |
| REPLAY-05 | "Same checkpoint, same run, twice: identical over 600 frames" | DETERMINISM "Exact" row 8 | `test_game.py:158` "same checkpoint, same run: identical hash log"; `test_observer.py:173` "nothing armed, twice from one checkpoint: identical over {n} vsyncs" | DIV 600 vsyncs; REC3 60 vsyncs | one instance | PROVEN-WITH-LIMITS: L1-L5 | |
| REPLAY-06 | "Instances launched the same way from the same statefile replay identically in parallel" | AGENT_GUIDE:231 | `test_game.py:340` | DIV, 300 vsyncs | two instances, both loaded by `state_load` after a halt | PROVEN-WITH-LIMITS: the test halts and loads; an instance launched with `statefile` "starts running at once" (RECIPES:584), so the sentence as written is not what is tested | |
| REPLAY-07 | A fixed RTC makes "cold boots repeat" | AGENT_GUIDE:213; DETERMINISM "Pitfalls" | none: no test compares two cold boots | none | none | UNTESTED | Two cold boots with the same RTC under a hash-only capture from vsync 0; DIV plus iop_cycle |
| REPLAY-08 | The input log holds "the pad state actually applied at each vsync, whatever set it" (host included) | FORMATS:170, :222; API:318; AgentInput.cpp:11-12 | `test_bios.py:426`, `:669`, `:733` (timeline and replay sources, the engine's own record) | the engine's record against the engine's timeline | BIOS | PROVEN-WITH-LIMITS for timeline, v1 and replay sources. UNTESTED for host input: by reading, the record is written before that vsync's host poll (`pcsx2/VMManager.cpp:2983` against `:3006`), so a host-played take would replay one vsync late. The launcher turns host input off, so this needs a deliberate setup | Record with host input on; replay; compare |
| PAD-01 | "Input applies at a vsync start"; a pad set while paused reaches the controller at the next vsync start | AGENT_GUIDE:56; API:221-224, :336 | `test_bios.py:175` "step_ticks pad: hold set, the game reads it after a vsync"; `:659` | the emulator's pad object after 2 and 6 vsyncs | BIOS | PROVEN-WITH-LIMITS: the label says "the game reads it" but no guest read is observed; when the game sees the pad is game-specific and unmeasured in the repository (PROFILES:83-85 says the latency step "has not been re-run") | |
| PAD-02 | "injected frames are deterministic regardless of host input" | DebugServer.cpp:457-458 | none | none | none | UNTESTED; doubtful by code when host input is on (the host poll follows the injection in the same vsync; the analog and pressure-mode inputs are never written, DebugServer.cpp:461-466). Holds in practice only because the launcher disables host input | Attach to a human-started emulator and press keys during a `pad_set` |
| REPLAY-09 | Engine changes "moved no timing" across versions (0.5.0 to 0.6.0; across the base update on the test program) | TESTS "Reference results"; IMPLEMENTATION:305-307 | none in the repository (digests and recordings "kept on the development machine only") | by hand | | WEAK (by hand; not reproducible from the repository) | Commit the test program's `test_step.py` digest as an expected value |

#### Memory reads, writes and hashes

| ID | Claim | Where stated | Check (source label) | Units, horizon | Configuration | Assessment | Falsifier |
|---|---|---|---|---|---|---|---|
| MEM-01 | v2 reads are "without side effects": "no MMIO handler runs, nothing is popped from a FIFO" | API:499-502; MCP_TOOLS:164; IMPLEMENTATION:25; ROADMAP:88; AgentCore.cpp:7; mcp.py:1012 | none: no test reads a hardware-register range and compares the run | none | none | UNTESTED (the code supports it: `GuestPtr`, AgentCore.cpp:559-672) | See OBS-09 |
| MEM-02 | "kseg0/kseg1/uncached mirrors fold onto physical addresses. Unmapped bytes read as 0 and clear `all_mapped`" | API:499-502, :251 | none: every comparison uses the same address spelling on both sides; `all_mapped` appears in no test | none | none | UNTESTED. By code: addresses are folded by fixed rules, not through the guest's TLB, so a TLB-mapped address reads as unmapped or as something else | Read one word through 0x0, 0x2, 0x3, 0x8 and 0xA prefixes and compare; read across the end of RAM |
| MEM-03 | `mem_write` reports `written`; RAM writes go through the write path that "un-protects and drops stale blocks" | API:495; IMPLEMENTATION:125-127; AgentCore.cpp:1342-1343 | none: `mem_write` is only used on data words (`test_game.py:361`, `test_restore.py:108`); never on code, never read back in a check | none | none | UNTESTED, with three code doubts: (1) an IOP RAM write is dropped while the IOP's cache-isolation bit is set, yet counted as written (`pcsx2/IopMem.cpp` `iopMemWrite8`; AgentCore.cpp:1356-1364); (2) EE addresses in the 0x2/0x3 mirrors are not folded before the write, so they bypass `memWrite8` (AgentCore.cpp:1344-1355); (3) writes to hardware-register arrays and VU memory are raw stores: no handler runs and no VU program cache is cleared | Write an instruction into a compiled loop, run, and check the new instruction executes; repeat through each mirror and on the IOP during a cache flush |
| MEM-04 | Writes "count as an external mutation": an active capture "forces a keyframe ... and flags the frame" | API:539-542; RECIPES:129 | none | none | none | UNTESTED. By code the flag lands on the frame after the write's vsync (AgentStore.cpp:741-755); the content of the write is recorded nowhere | Write during a capture; read the frame flags offline |
| MEM-05 | `step_ticks` `hash` is "computed exactly as `hash_regions`"; its reads equal `mem_read` | API:234-239 | `test_bios.py:170` "step_ticks hash = hash_regions at the stop"; `:164` | point equality | BIOS | PROVEN (same code path, same paused state) | |
| MEM-06 | A frame store reconstructs offline to the recorded pages | README.md:15; FORMATS | `test_bios.py:510` "pxfs: reconstructed pages hash to the stored XXH3 (all regions, 7 frames)"; `test_game.py:232` | page hashes, 7 and 5 frames | | PROVEN-WITH-LIMITS: the store against itself, never against a live read; the check passes outright when no XXH3 backend is installed | |
| MEM-07 | v1 `read_memory`: "unreadable bytes read as `00` with no error. EE hardware registers are not reachable this way" | PROTOCOL_V1:67 | `test_bios.py:605` "v1 read_memory agrees with mem_read" (16 ROM bytes) | 16 bytes | BIOS | PROVEN-WITH-LIMITS for the EE. Not stated: EE kernel RAM below 0x80000 also reads as zeros through v1 (`pcsx2/DebugTools/DebugInterface.cpp:602-620`), and v1 **IOP** reads go through `iopMemRead8`, which calls hardware handlers for the IOP register range (`DebugInterface.cpp:717-726`, `:998-1022`) | |
| MEM-08 | "Equal root hashes mean equal machine state" | AGENT_GUIDE:36; MCP_TOOLS:170; RECIPES:419; mcp.py:1020 | none | none | none | CONTRADICTED: "What the instruments cover"; the fork's own divergence finder treats equal roots with different ee_cycle as a divergence (`pxfs.py:506-510`) | |

#### GS output

| ID | Claim | Where stated | Check (source label) | Units, horizon | Configuration | Assessment | Falsifier |
|---|---|---|---|---|---|---|---|
| GS-01 | "Read the GS exactly (displayed field, VRAM, GS dumps)"; "exact GS reads" | README.md:17; AGENTS.md:8; agent/README.md:11-12 | `test_bios.py:582` "gs_field png" (width > 0); `:584` "gs_vram 4 MiB" (a reply field); `:589` "gs_dump writes a .gs dump" (size > 1000); `test_game.py:247` "field has content" (more than 4 colours); `:308` | existence and size | software renderer | CONTRADICTED in wording (these three places carry no renderer qualifier; AGENT_GUIDE:68 and API:485-488 say "exact only with the software renderer") and UNTESTED in substance: no check compares a pixel with a reference, with another run, or with another read of the same frame | Read one frame's field twice and from two instances; byte-compare. Render a GS dump of the test program's colour bars through the GS runner and compare with `gs_field` |
| GS-02 | With the software renderer, fields and `gs_vram` "are the exact pixels in GS memory" | AGENT_GUIDE:68; API:485-488; RECIPES:432 | none beyond GS-01 | none | | UNTESTED (the code supports it: the read flushes the rasteriser and reads local memory, AgentTaps.cpp:313-325) | As GS-01 |
| GS-03 | GS reads are read-only (part of OBS-09) | DETERMINISM "Exact" row 6; API:519 | none | none | | UNTESTED for the software renderer; CONTRADICTED by code for hardware renderers, where the read downloads render targets and writes them into GS local memory (`pcsx2/GS/Renderers/HW/GSRendererHW.cpp:2325-2352`). Replies carry no flag saying which case applied, and the `renderer` they report is the configured one, not the active one (AgentTaps.cpp:436) | REC3 and a second `gs_vram` hash with a read against none |
| GS-04 | A field rectangle is "halved when interlaced in field mode"; one record per enabled circuit | FORMATS:162-166; AgentTaps.cpp:243-245 | `test_bios.py:520` "field size sane" (bounds) | sizes | BIOS | UNTESTED; the code halves when the interlace and frame-mode bits are both set (AgentTaps.cpp:258, :277-278), so the comment's mode name looks reversed. No reply or record carries field parity, although RECIPES:449 says comparisons need "the same field parity" | Capture fields of a frame-mode and a field-mode program and check heights and parity |
| GS-05 | A GS dump is "complete after the frames have run, replayable headless" | API:481 | `test_bios.py:589` (one file over 1000 bytes) | size | BIOS | UNTESTED; a request is dropped silently when a snapshot is already queued, and the reply is `ok` either way (`pcsx2/GS/Renderers/Common/GSRenderer.cpp:911-914`) | Replay the dump and compare frames with captured fields |
| GS-06 | "The software renderer's output ... does not depend on the presentation device" | BUILD:175-179 | none ("not run on the current base") | none | | UNTESTED | Fields from a Metal-presenting and a Vulkan-presenting build, same state |

#### Audio output

| ID | Claim | Where stated | Check (source label) | Units, horizon | Configuration | Assessment | Falsifier |
|---|---|---|---|---|---|---|---|
| AUD-01 | The tap writes "what the SPU2 mixed, sample for sample"; "sample-exact"; "Audio exactly as the game mixed it" | API:483-485; RECIPES:461; FORMATS:286; MCP_TOOLS:146; AGENTS.md:8 | `test_bios.py:571` "audio tap: 800.8 samples per field (48 kHz on the IOP clock)"; `:576`; `test_game.py:302` | sample **counts** (total within 3; 799 to 802 per vsync) | BIOS; a game by hand; silence passes unless `--expect-sound` | WEAK: no check looks at sample values, compares two taps of one span, or compares the tap with any reference. The tap point is after the master volume and clamp and before the host filter (`pcsx2/SPU2/spu2.cpp:516-521`), which supports the claim by reading | Tap the same span twice from one checkpoint in a scene with sound and byte-compare the WAVs; compare with a recording through the output module |
| AUD-02 | "audio lines up with frames exactly"; the marks give "the sample index at every vsync" | AgentTaps.cpp:8-10; API:485; FORMATS:292 | `test_bios.py:573` "audio tap: marks per vsync" (a count) | count | BIOS | WEAK: SPU2 mixing is lazy, so the index at a mark is "samples mixed so far" and can trail the IOP cycle written beside it (AgentTaps.cpp:112-117); deterministic, not frame-exact. The test's own 799 to 802 tolerance shows the slack | Compare each mark's sample index with IOP cycle / 768 |
| AUD-03 | Starting or stopping the tap does not change emulation (part of OBS-09) | DETERMINISM "Exact" row 6 | none | none | | UNTESTED | REC3 with the tap on against off in a scene with sound |

#### Memory cards

| ID | Claim | Where stated | Check (source label) | Units, horizon | Configuration | Assessment | Falsifier |
|---|---|---|---|---|---|---|---|
| CARD-01 | `card_reseat` pulls and re-inserts a card "deterministically", "at an exact vsync", "Recorded, so a replay repeats it" | README.md:21; API:349-378; AGENT_GUIDE:178; MCP_TOOLS:110 | none in `agent/tests/` (CHANGELOG:493-497 quotes a hand run on one game's save screen) | by hand: hashes, ee_cycle, card bytes | one game, by hand | UNTESTED in the repository | A BIOS-browser test: re-seat, record, replay, compare REC3 and the card file |
| CARD-02 | States carry each card's seat (entry version 3) and an exact load restores it | DETERMINISM "Fork fixes"; API:382-386 | none | none | | UNTESTED in the repository | Save between a re-seat and the next card check; load; compare with the live continuation |
| CARD-03 | "The card file is not reopened; nothing else changes" | API:360-366 | none | none | | UNTESTED. Related: a state does not carry the card image and a load does not rewind it, so a replay across a save to the card starts from a different card | Hash the card file before and after a re-seat; replay a take that saves, from a state, and compare the card bytes |

#### Configuration

| ID | Claim | Where stated | Check (source label) | Units, horizon | Configuration | Assessment | Falsifier |
|---|---|---|---|---|---|---|---|
| CFG-01 | MTVU "did not cause divergence in these tests (single-instance repeats and four-process replays were identical with MTVU on and off)" | DETERMINISM "Pitfalls" | the default runs have MTVU off; `--mtvu on` exists on `test_step.py`, `test_restore.py` and one `test_bios.py` instance | as those tests | by hand with `--mtvu on` | WEAK: not a default path, no four-process check exists in the repository, the test program gives VU1 nothing to do, and VU1 state is outside the hash (L5). The code waits for the VU1 thread in field reads, pauses and saves, which changes when VU1 results become visible | Run all four game tests with `--mtvu on` on a VU1-heavy game, with `vu1_*` regions hashed |
| CFG-02 | "the game tests pass on the generated minimal ini with one game" | AGENTS.md:39; agent/README.md:73; SETUP:119-122 | the test reports (by hand) | | minimal ini: see section (d) | PROVEN-WITH-LIMITS: it is a statement about one game; the minimal ini leaves PCSX2's default speed hacks and GameDB fixes on (section (d)) | |
| CFG-03 | Applying a profile "sets the tick PC and loads the symbol sets" | PROFILES:19-20; mcp.py:804 | `test_offline.py` (a stand-in object) | | | CONTRADICTED by code: it can also send `jit_reset {probe_blocks}` and it zeroes the tick counter (`agent/python/pcsx2dbg/profile.py:257-268`) | |
| CFG-04 | "Settings that change emulation (EE/VU rounding and clamping, MTVU, cycle rate) come from the base ini and are part of what 'the same machine' means" | SETUP:131-133; DETERMINISM "Different settings are different machines" | none | none | | UNTESTED, and not enforced: none of these settings is recorded with a state, an input log or (except MTVU and the renderer) a frame store (section (e)) | Change one clamp mode in the base ini and replay a float-heavy take: nothing warns |
| CFG-05 | Only the x86-64 recompilers under Rosetta 2 on one machine were run; Linux, Windows, native x86-64 and arm64 are unverified | README.md:55-68; IMPLEMENTATION:11-14; ROADMAP | n/a | | | An admitted limit, repeated here because every PROVEN row inherits it | |

#### Counters and reported numbers

| ID | Claim | Where stated | Check (source label) | Units, horizon | Configuration | Assessment | Falsifier |
|---|---|---|---|---|---|---|---|
| NUM-01 | `ee_cycle` and `iop_cycle` are 64-bit | AGENT_GUIDE:34; API:102 | none | | | PROVEN by code (`pcsx2/R5900.h:125`, `pcsx2/R3000A.h:97`; AgentCore.cpp:525-526); no test checks monotonicity or width; `test_bios.py`, `test_mcp.py` and `v1_smoke.py` never read iop_cycle | |
| NUM-02 | v1 `status.cycles` is the low 32 bits and wraps about every 14.56 s | AGENT_GUIDE:281; PROTOCOL_V1:63 | `v1_smoke.py:350` "cycles advance" (a `!=`) | | BIOS | PROVEN by code, UNTESTED by a check of width or wrap | |
| NUM-03 | The agent `vsync` counter is "+1 at every vsync start", "not part of a save state and is not rewound by a load" | AGENT_GUIDE:31; API:151 | none after a restore (`test_bios.py:441`, `:508` check +1 inside plain runs) | | | UNTESTED after restores; the code agrees (one writer, AgentCore.cpp:928). It counts fields, and records store it cut to 32 bits | Read `state.vsync` before and after each kind of restore |
| NUM-04 | The tick counter: `set_tick_pc` zeroes it; `state_load {tick}` sets it | API:162, :277; RECIPES:512 | `test_bios.py:318` "resume from a probe halt counts the next hit once" (+1) | | BIOS | UNTESTED for restores, and under-documented: by code `checkpoint_restore` restores the tick of the save (AgentRun.cpp:1979), `restore_frame` sets the keyframe's tick (AgentStore.cpp:1912), and a `state_load` without `tick` keeps counting from the pre-load value (AgentRun.cpp:1858-1859). The tick is not in a state file | Read `state.tick` across each restore |
| NUM-05 | "one vsync ~ 4,920,120 EE cycles (NTSC field)" | `test_bios.py:265` label | the same line | one sample, tolerance 64 | BIOS | PROVEN-WITH-LIMITS: one sample; the cycle at a vsync record is the cycle of the event test that noticed the vsync, not the scheduled vsync cycle | |
| NUM-06 | "800.8 samples per field" | RECIPES:461; FORMATS:292 | `test_bios.py:571` | total within 3 over 120 vsyncs | BIOS | PROVEN-WITH-LIMITS (a count) | |
| NUM-07 | Inline-probe records carry the cycle "at the start of the containing block" | FORMATS:280-281; AgentRun.cpp:519-520 | none | | | An admitted limit, listed because a reader of a call trace or a PC-triggered table row will take `ee_cycle` for the instruction's cycle | |
| NUM-08 | "1,200 armed on function entries: ... speed unchanged (237 vs 238 vsyncs/s)" | DETERMINISM "Exact" row 4; PERFORMANCE:32 | `test_game.py:185` (a metric) | by hand | one game, menu screens | WEAK (a speed metric, by hand) | Re-measure with REC3 on a game, 1,200 probes, MTVU on and off |
| NUM-09 | Historical figures: 0.3.0 "ee_cycle differ by 1 at tick 105", "tick 686 ... tick 688", "frame 366", "frame 179", "4 EE cycles at the first vsync" | DETERMINISM; CHANGELOG | none reproduces them (they describe older builds or hand runs) | | | WEAK (cannot be re-derived from the repository) | Keep the test program's control figures (upstream blocks, split blocks) as required checks, not metrics |
| NUM-10 | "Every statement here comes from a test in `agent/tests/`" | DETERMINISM:3-4 | n/a | | | CONTRADICTED: the page itself cites hand measurements (the 0.7.0 recording replays, the Metal and MTVU runs, the 0.3.0 figures, "four separate processes"), and rows STEP-02, OBS-09, OBS-11, SAVE-04, CARD-01 have no test | |

#### Formats and wording

| ID | Claim | Where stated | Check (source label) | Units, horizon | Configuration | Assessment | Falsifier |
|---|---|---|---|---|---|---|---|
| FMT-01 | v1 is "byte-compatible" | PROTOCOL_V1:9-13; IMPLEMENTATION:22 | `v1_smoke.py --full` (70 checks: keys, order, formats) | structure | BIOS | PROVEN-WITH-LIMITS: structure, not bytes, and not against the original server | |
| FMT-02 | The input log header "carries ... the armed stop-probe set" | CHANGELOG:42-44 | `test_observer.py:280` | header fields | | CONTRADICTED by FORMATS:195-197 and the code: a count and a hash of the set, from which the set cannot be recovered; `replay()` parses the hash and never compares it | |
| FMT-03 | A replay is checked "with the recording's end hash" | mcp.py:466-467; RECIPES:359 | none | | | CONTRADICTED in wording: an input log holds no hash; the user must have noted it | |
| FMT-04 | Frame flags: bits 0-4 and 6 | FORMATS:79 | none | | | CONTRADICTED by `pxfs.py:122-123`, which names bit 7 `mid_frame_halt` | |

### Holes noticed

Grouped; each with where to look.

#### Claims with strong words and no measurement

1. **"read-only taps"** for watch tables, the audio tap, GS reads and memory
   reads: one table cell, no check (`agent/docs/DETERMINISM.md:169`; rows
   OBS-09, GS-03, AUD-03, MEM-01).
2. **"No effect on emulation"** for presentation on/off and **"None of this
   changes emulation"** for the hidden, input-less, silent launch: no instance
   in any test ever runs the other way (`agent/docs/AGENT_GUIDE.md:274-275`,
   `agent/docs/SAFETY.md:69-72`, `pcsx2/DebugTools/AgentCore.cpp:1525-1526`;
   rows OBS-11, OBS-12).
3. **`exact: true`** is hard-coded for every stop kind
   (`pcsx2/DebugTools/AgentRun.cpp:468`, `:540`, `:553`, `:572`;
   `pcsx2/DebugTools/AgentWatch.cpp:604`). It was `true` on 0.7.x too, when an
   armed tick was measurably not neutral. A client that trusts it learns
   nothing (row STEP-08).
4. **"by construction"**: the heading "Perturbing (by construction; known and
   bounded)" (`agent/docs/DETERMINISM.md:174`) promises bounds; none of the
   rows under it has a measured bound (rows OBS-06, OBS-10, OBS-16).
5. **"no longer perturbing"** for state keyframes rests on a metric whose own
   comment says "may drift" (`agent/tests/test_game.py:224-227`; row OBS-08).
6. **"verified"** means root hash only (`pcsx2/DebugTools/AgentStore.cpp:881-912`).
   The store holds ee_cycle and iop_cycle for every frame and the replay does
   not compare them.
7. **Check labels that say more than the code**: "memwatch logs CPU writes
   without halting" reduces to `count > 0` (`agent/tests/test_bios.py:554`);
   "the game reads it after a vsync" reads the emulator's pad object
   (`test_bios.py:175`); "...writer PC logged" checks no PC
   (`agent/tests/test_game.py:274`); "the pad script changes the game" counts
   distinct RAM hashes (`agent/tests/test_step.py:311`); "memcheck log does
   not halt" passes when the memcheck never fires
   (`agent/tests/v1_smoke.py:253`); "write_register round trip" writes back
   the value it read (`v1_smoke.py:159`).

#### Features with no claim and no test either way

8. **`state`, `heartbeat`, `hash_regions`, `mem_read` polled while the VM
   runs.** The client and the MCP bridge do this by themselves (`wait_vm`
   polls `state` every 0.1 s, the bridge sends `heartbeat` every 60 s,
   `agent/python/pcsx2dbg/client.py:408-415`,
   `agent/mcp-server/pcsx2_agent_mcp.py:1206-1219`). `state` on a running VM
   reads the CPU registers from the server thread without synchronisation
   (`pcsx2/DebugTools/AgentCore.cpp:1131-1137`): harmless to the guest, but pc
   and the two cycle counts can come from different instants.
9. **A second client.** All engine state is shared (one v1 hold, one
   timeline, one audio tap), with no ownership
   (`pcsx2/DebugTools/DebugServer.cpp:1762`, `:1803`).
10. **Symbols.** `symbols_load` writes the debugger's symbol database from the
    client thread (`pcsx2/DebugTools/AgentSymbols.cpp:205-242`); a conditional
    set reads guest RAM from the client thread (`AgentSymbols.cpp:51-63`).
    `test_game.py` loads symbols before every compared run, so "symbols
    against none" is never compared.
11. **`card_status`, `card_reseat`**: no test at all (rows CARD-01 to -03).
12. **`gs_dump`**: no neutrality statement, no content check (row GS-05).
13. **Audio tap start/stop**: a count check only (row AUD-01).
14. **Hidden against visible window; presentation on against off**: never
    compared (rows OBS-11, OBS-12).
15. **Agent memory writes and recompiled code**: never tested on code (row
    MEM-03). Register writes (`write_register`, `set_pc`) run on the client
    thread with no hop to the CPU thread and no paused check
    (`pcsx2/DebugTools/DebugServer.cpp:835`, `:846`), unlike `write_memory`
    (`:897`).
16. **Hardware-register reads.** v2 reads the backing arrays, so a value can
    differ from what the guest would read (timer counts, status bits computed
    by handlers); the docs say "raw values, no handlers" but not "may differ
    from a guest read". v1 IOP reads call handlers (row MEM-07), and the v1
    `watch_change` poller does so from its own thread on host time
    (`pcsx2/DebugTools/DebugServer.cpp:1547-1588`), which can advance the SPU2
    mixer (`pcsx2/SPU2/spu2.cpp:440-446`).
17. **Unaligned, partial, cross-page, cross-region reads; unmapped addresses;
    kernel-segment addresses and mirrors**: no test (row MEM-02). kseg2/kseg3
    and TLB-mapped addresses are not translated
    (`pcsx2/DebugTools/AgentCore.cpp:559-609`).
18. **Memwatch**: sees only EE recompiled instructions; `old` for a register
    address is the backing array; its index map goes stale when a v1 memcheck
    is removed and added (`pcsx2/DebugTools/AgentWatch.cpp:496-497`), after
    which a watch halts as a "breakpoint"; a v1 memcheck on the same range is
    captured and deleted with the watch (`AgentWatch.cpp:473`, `:711`).
19. **v1 `step` on a branch** free-runs, times out and still replies `ok`
    with a `new_pc` read while running
    (`pcsx2/DebugTools/DebugServer.cpp:1162-1175`); the temporary breakpoint
    stays armed and splits a block from then on.
20. **Client conveniences that change the instance unasked**: a profile named
    in the environment is applied at every launch; `replay()` and
    `restore_frame` switch the probe-block model and leave it switched; the
    bridge and the Python client have different defaults for the RTC and the
    frame limiter (`agent/mcp-server/pcsx2_agent_mcp.py:149` against
    `agent/python/pcsx2dbg/launcher.py:163`, `:169`); a request is resent once
    after a dropped connection, which can run a non-idempotent command twice
    (`agent/python/pcsx2dbg/client.py:361-366`).

#### What the hashes do not see

21. "What the instruments cover". The two that matter most for a decompilation project: **GS
    memory** (a rendering difference never shows in a hash log) and **the
    cycle counters and event tables** (two runs can have equal root hashes at
    every vsync and still schedule differently; whether that is caught depends
    on whether the particular check also compares ee_cycle and iop_cycle).
22. `pxfs.diverge` and therefore `pcsx2_store {action:"diverge"}` never
    compare iop_cycle (`agent/python/pcsx2dbg/pxfs.py:506`).

#### Engine facts a user would not guess

23. **Counters and restores**: `vsync` never rewinds; `tick` rewinds on
    `checkpoint_restore` and `restore_frame`, not on a plain `state_load`;
    `ee_cycle` and `iop_cycle` are inside the state and always rewind;
    `card_reseat` is scheduled in absolute agent vsyncs, so after a load a
    pending event is marked missed
    (`pcsx2/DebugTools/AgentInput.cpp:890-894`).
24. **Where a running-VM request lands**: after that vsync's frame record and
    hashes, before any guest code of the frame; the capture flags the next
    frame (`pcsx2/VMManager.cpp:2983`, `:3006`;
    `pcsx2/DebugTools/AgentStore.cpp:741-744`).
25. **`Patch::ApplyVsyncPatches` runs after the frame's hashes**
    (`pcsx2/VMManager.cpp:2985`); with patches on, a frame record is the state
    before that vsync's patches.
26. **Analog button pressure is not recorded**: any non-zero value is logged
    as pressed and replayed as full pressure
    (`pcsx2/DebugTools/AgentInput.cpp:321`, `:137`; admitted in
    `agent/docs/FORMATS.md:215-217`).
27. **Stale or inconsistent text**: test counts for the test program differ
    between `README.md:63-65` and `agent/README.md:38-39`;
    `agent/docs/TROUBLESHOOTING.md:94` still lists the pre-load pad as a
    cause; `agent/docs/PROFILES.md:329-331` advises around a defect the
    changelog says is fixed; `agent/docs/PERFORMANCE.md:56-57` says 14 default
    regions.

### Launcher ini settings

Source: `agent/python/pcsx2dbg/launcher.py:133-138` (folders), `:209-237`
(`_rewrite_ini`), `:829-839` (arguments and environment). The base is the
user's `PCSX2_AGENT_INI` or, without one, the two-line minimal ini
(`launcher.py:118`), in which **every key not listed below takes PCSX2's
built-in default**.

Written on every launch:

| Section | Key | Value | Accuracy note |
|---|---|---|---|
| `Folders` | Bios, Snapshots, Savestates, MemoryCards, Logs, Cheats, Patches, UserResources, Cache, Textures, InputProfiles, Videos, DebuggerLayouts, DebuggerSettings, Covers | folders under the instance's scratch | memory cards start empty; the BIOS's NVRAM is a copy |
| `EmuCore` | `EnablePINE` | true | host only |
| `EmuCore` | `PINESlot` | per instance | host only |
| `EmuCore` | `SaveStateOnShutdown`, `BackupSavestate`, `EnableDiscordPresence` | false | host only |
| `EmuCore` | `EnableFastBoot` (and the `-fastboot` argument) | true by default | **changes the boot path**: the BIOS logo and its disc checks are skipped. Not recorded anywhere |
| `EmuCore` | `EnablePatches` | false | turns GameDB patches off, including ones a game needs to run correctly. Does **not** turn off GameDB game fixes (below) |
| `EmuCore/GS` | `Renderer` | 13 (software) by default | recorded in `hello` and `run.json` |
| `SPU2/Output` | `Backend` | Null | host only by intent; untested (row OBS-12) |
| `InputSources` | `Keyboard`, `Mouse`, `SDL` | false | host only |
| `UI` | `StartPaused`, `ConfirmShutdown`, `SetupWizardIncomplete`, `PauseOnFocusLoss`, `InhibitScreensaver` | false | host only |
| `Achievements` | `Enabled` | false | host only |
| `AutoUpdater` | `CheckAtStartup` | false | host only |
| `Hotkeys` | the whole section | dropped | host only |

Written only when asked:

| Option | Keys | Note |
|---|---|---|
| `rtc` | `EmuCore`: `ManuallySetRealTimeClock`, `RtcYear`, `RtcMonth`, `RtcDay`, `RtcHour`, `RtcMinute`, `RtcSecond` | the Python default is **no** fixed clock (cold boots read the host clock); the MCP bridge defaults to a fixed one. Not recorded |
| `mtvu` | `EmuCore/Speedhacks`: `vuThread` | otherwise the base ini's value, or PCSX2's default (off) |
| `pads` | `Pad1`, `Pad2`: `Type` | otherwise the base ini's |
| `ini_overrides` | anything | free-form; not recorded |
| `unlimited` | the `-unlimited` argument | no frame limiter; host timing only by intent |
| `present` | environment `PCSX2_AGENTDBG_NOPRESENT` | row OBS-11 |
| `upstream_blocks`, `split_probe_blocks` | environment | the timing model; recorded as `timing_model` |

**Not written, so left at PCSX2's defaults with the minimal ini, and all of
them trade accuracy for speed or alter emulation:**

| Setting | PCSX2 default | Why it matters |
|---|---|---|
| Speed hacks `WaitLoop`, `IntcStat` | **on** (`pcsx2/Pcsx2Config.cpp:378-387`) | idle-loop and INTC-status fast-forward: they skip emulated cycles. DETERMINISM's own model names the idle-loop fast-forward as timing-relevant. Cycle counts reported by the tool are counts under these hacks |
| Speed hacks `vuFlagHack`, `vu1Instant` | **on** (same lines) | VU flag shortcut; VU1 runs "instantly" rather than cycle-timed |
| `EECycleRate`, `EECycleSkip` | 0, 0 | neutral by default; a base ini can change them, unrecorded |
| `fastCDVD` | off | a base ini can turn it on, unrecorded |
| `EnableGameFixes` (GameDB) | **on** (`pcsx2/Pcsx2Config.cpp:1969`; applied at `pcsx2/VMManager.cpp:761`) | per-game fixes from PCSX2's database stay in force: game-fix flags, EE/VU clamp modes, round modes and per-game speed-hack overrides. Which ones apply to a given game is neither shown by the tool nor recorded |
| EE/FPU and VU clamp modes, round modes | PCSX2's defaults (overflow clamping on, chop/zero rounding) unless GameDB overrides | these are not the console's float behaviour; results of float code can differ from hardware |
| `EnableCheats`, widescreen and no-interlacing patches | off | a base ini can turn them on, unrecorded |
| Recompilers (EE, IOP, VU0, VU1), fastmem | on | probes and ticks exist only in the x86-64 recompilers |
| Interlace/deinterlace mode, software-renderer threads, hardware-renderer hacks | PCSX2's defaults | presentation only for the software renderer by intent; untested |
| Software-renderer options (mipmapping, auto flush) | PCSX2's defaults | can change the pixels `gs_field` returns; unrecorded |

`agent/docs/SETUP.md:113-117` describes the minimal ini as "no patches, ...";
it does not say that the default speed hacks and GameDB game fixes remain on.

### Configuration recorded today

What each artefact records about the configuration it was made under.

| Artefact | Recorded | Source |
|---|---|---|
| `hello` reply (live only, in no file) | emulator: tag, rev, hash, arch, EE/IOP recompiler or interpreter, mtvu, canonical_blocks, probe_blocks, timing_model, renderer (the configured value), save_version, pcsx2_version, upstream base tag and commit. game: kind, serial, crc, current_crc, title, disc_version, disc_elf. instance: pid, port, root, lease, present, PINE, data path | `pcsx2/DebugTools/AgentCore.cpp:969-1065` |
| Frame store `run.json` | emulator: tag, hash, renderer, mtvu, save_version, server_version, canonical_blocks, probe_blocks, timing_model; `stop_probes` armed at capture start; input file format; keyframe_every, state_every, contents, codec, fields; start_vsync, start_unix_ms; tick_pc; the regions captured; caps; and when final, counts, stop reason, stall statistics, state list | `pcsx2/DebugTools/AgentStore.cpp:996-1097` |
| Frame store `index.bin` | per frame: vsync (32 bits), tick, ee_cycle, iop_cycle, root hash, flags (keyframe, state, field, external write, forced key, hash only) | `agent/docs/FORMATS.md:58-82` |
| State keyframe `.json` | frame, vsync, tick, pc, ee_cycle, iop_cycle, region hashes, root hash, save_version | `AgentStore.cpp:928-964` |
| Save state `.p2s` | PCSX2's save version and version string; upstream's own contents; the fork's `AgentDebugExact.bin` (SPU2 decode blocks, pad input of 8 slots, card seats) | `pcsx2/SaveState.cpp:686-701` |
| Input log, every-slot file header | timing model, engine version, tick PC and its CPU, the number of armed stop probes and a hash of their list | `agent/docs/FORMATS.md:191-197` |
| Input log, 32-byte file | no header: per vsync the pad, its source, vsync, tick, frame | `agent/docs/FORMATS.md:222-243` |
| Watch table, audio marks, memwatch log, call trace | stream facts only (trigger, spans, first cycle); the table header holds a host timestamp | `agent/docs/FORMATS.md:249-294` |
| Launcher `session.json`, `instance.json` | session and process facts (ids, pid, port, folders, the Python client's version). The `LaunchConfig` is not written | `agent/python/pcsx2dbg/launcher.py:670-676`, `:901-904` |

**Not recorded in any artefact:**

- **Game identity** in a frame store, an input log or a state (the serial is
  inside a compressed state entry and is not read). Nothing stops a store or a
  log from being replayed on another game or another disc revision.
- **BIOS identity.** Which BIOS image booted (PCSX2 takes the first it finds,
  in file-system order, `agent/docs/SETUP.md:26-30`), its hash, and the NVRAM
  contents. `sources_fingerprint()` computes a hash of the BIOS folder for the
  tests and nothing writes it.
- **GameDB fixes in force**, clamp modes, round modes.
- **Speed hacks**: EE cycle rate and skip, wait loop, INTC stat, VU flag hack,
  instant VU1, fast CDVD. Only MTVU is recorded, and only in `run.json`.
- **Patches, cheats, widescreen/no-interlacing patches**; fast boot.
- **The ini itself** (it is deleted with the instance's scratch) and
  `ini_overrides`.
- **The RTC setting** and whether the boot was cold.
- **Renderer and MTVU** in a save state and in an input log; the **active**
  renderer anywhere (the software/hardware FMV switch can change it).
- **Host facts**: architecture, Rosetta or native, CPU features that select
  the GS code path, the frame limiter, presentation, hidden or visible.
- **Memory-card contents** at the start of a recording.
- **Instrumentation in force during a recording** other than stop probes at
  capture start: inline probes, memwatches, tables, the audio tap, v1
  breakpoints, stop probes armed later, and the content of any external
  write (only a flag on the next frame).
- **Field parity** of a captured field.

A replay is exact only on "the same machine" (`agent/docs/DETERMINISM.md`,
"Different settings are different machines"). Today a recording cannot say
which machine it was made on beyond renderer, MTVU and the timing model.
