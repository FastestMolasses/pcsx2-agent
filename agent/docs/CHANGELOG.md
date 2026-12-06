# Changelog

Version numbers are the DebugServer's `server_version` (`hello`, `version`).
Entries without a number changed only the Python side, the build or the docs.
Numbers quoted in an entry were measured on one machine (Apple M1 Pro, macOS,
x86_64 build under Rosetta 2).

## `pcsx2_sessions` list stays parseable (2026-12-06; Python side, engine unchanged)

The list gave a reply the size cap replaced by `{truncated, head}` on a machine with hundreds of ended sessions. It now returns live sessions and the newest 10 ended ones (`limit:N` changes N), `ended_omitted`, `unowned_folders_omitted` and a `hint`; `all:true` returns everything uncut. `test_offline.py` builds an isolated registry of 40 ended sessions instead of reading the machine's.

## Discovery on a real game: exact counters, the pad chain, `profile verify` (2026-12-05; Python side, engine unchanged)

`profile discover` scored 11 of 15 against the hand-made profile of the one
commercial game available (0.11.0): the tick PC was right, the loop counter
was not among its proposals, the vsync counter was 6th of 30, the pad word
was missing and the pad latency was 2 where the profile says 3. Each miss was
diagnosed by measurement first ([PROFILES.md](PROFILES.md#measured)), then
discovery was changed in general terms, and a variant of the test program now
holds each case without any game. The engine is unchanged, so the version
number stays 0.11.0.

**What was wrong, and the general rule that replaces it.**

- *The loop counter was in the scratchpad.* It was searched and found, but
  write watches were placed on main memory only, and without a writer the
  kind was decided by where in the frame the word changes ("after the vsync
  start, so a vsync counter"). A main loop may wait for the vertical blank
  anywhere, so the phase says nothing: it is evidence now, not a criterion.
  Write watches cover the scratchpad (the engine always could). The kind is
  decided by the writer's stack (the main loop's, or the kernel's in an
  interrupt handler) while every tick takes one vsync, and by counting in a
  state that lags; a word written by another thread is listed under both
  kinds at confidence low instead of being called a vsync counter.
- *Five ticks do not make a counter.* Each candidate is read at every one of
  64 ticks (`counter_ticks`), over one free run of 37 ticks whose length
  predicts the value, and for 40 ticks in every other state given. A word
  that misses one tick is rejected and the evidence carries its count
  (`memory.rejected`: "+1 on 62 of 64 ticks"). On the measured game 4 and 9
  of the 33 and 32 five-tick candidates of two gameplay states were such
  words.
- *The vsync counter was sorted by value.* The order now puts the best
  evidence first (confidence, one write per tick, the kernel's stack).
- *The pad word was thrown out as noise.* The state had been saved with the
  stick held, a loaded state keeps its pad until something sets another, and
  the game's word changed on the third tick after the experiment's first
  neutral pad, inside the two-tick window that measured noise. The pad is now
  neutral for `settle_ticks` (8) before anything is measured, and
  `pad_before` reports what the controller held.
- *"The" pad latency does not exist.* A button passes through a chain: raw
  words (0 = pressed, the pad library's buffer), the game's own word (1 =
  pressed), its copies and edge words, each possibly a tick later. The reply
  lists the chain as links with a latency each ([PROFILES.md](PROFILES.md#the-pad-chain)),
  proposes the first game word as `pad.memory` (the word the game's logic
  reads) with that word's latency, and says what the first link's is. The old
  version, having lost the game's word, proposed a raw one and its latency of
  2 at confidence high; both numbers were true, of different links. A
  raw-only result is now at most confidence medium and says that it is not
  the game's own word.
- *A second, independent run.* Every pad word found is read through another
  pad schedule (one button, both, the other; a tick later) and must show the
  history the first run predicts (`verified`). On the game both raw words
  fail it (they are filled in turn, so they have no single latency) and the
  game's words pass.
- *Not found is said as not found*, with what was searched (`scanned`,
  `not_scanned`, the buttons and ticks of the pad experiment). Discovery also
  refuses, with what to do, while an input timeline or a replay owns the pad.

**`profile verify` (new).** `pcsx2_profile {action:"verify"}`, Python
`pcsx2dbg.discover.verify_profile(client, root, profile)`, command line
`python3 -m pcsx2dbg.discover --port N --verify profile.json`: a finished
profile against the running game, pass or fail per field with what was
measured (the tick PC stops once per pass; the counters count exactly on
every tick and over a free run; the pad word shows each of two buttons in one
bit, `pad.latency_ticks` after the pad was set, and lets go). Memory reads at
tick stops only, so nothing it measures is shifted by measuring; nothing is
applied. For use after editing a draft and again after an emulator update
([PROFILES.md](PROFILES.md#checking-a-profile-profile-verify)).

**The test program's discovery variant (new).** `build.py OUT --discover`
writes a second ELF (`tq.elf`; the plain program keeps its bytes, its CRC and
every number measured on it): a counter reached through `$gp`, a counter in
the scratchpad written after the vertical blank, a word that counts on 31
passes of 32, and a pad chain of five words at three latencies. The program
still has no pad code: the chain's first word is written by the test
(`testprog.build.SimulatedPad`, a proxy around the client), everything after
it is the program's own code ([TESTS.md](TESTS.md#the-discovery-variant)).

**Changed in replies and files.** `evidence.json`: counter rows carry `runs`
(per state: ticks, `plus_one`, `plus_vsyncs`, `lagged`), `free_run`, `counts`,
`region`, `why` (the evidence in words) and no longer `per`; `memory` gains
`scanned`, `not_scanned`, `exact`, `rejected`, `rejected_count`; `pad` gains
`chain`, `link`, `link_kind`, `verified`, `verification`, `pad_before`,
`settle_ticks`, `which_word`, and per word `kind`, `link`, `pulse`, `region`,
`verified`. The proposal is still `pad.words[0]`. The summary reply gains
`with_that_confidence` and `why` on the counters and `link_kind`,
`first_shown_after_ticks`, `verified`, `chain` on the pad. New parameters:
`counter_ticks`, `settle_ticks`, `release_ticks`.

**Tests.** `test_discover.py` runs on the discovery variant (36 checks: the
old ones, the new cases, `profile verify` right and wrong, discovery started
with buttons held, "no pad block found" without the stand-in) and, with a
game, prints ranks, counts and classes (where the profile's word is, how its
row was judged, why it was rejected) and runs `profile verify` on the
hand-made profile. Several words of a game are true counters of passes, so
its counter checks ask that the profile's word is among the proposals that
share the first one's confidence, and print the rank. `test_offline.py` holds
the classification, the chain, the prediction and the choice as pure
functions (112 checks); `test_mcp.py` one refusal of the new action (35).

**Measured** (one machine; the game runs print no addresses). The discovery
variant: 36/36. The plain test program through the same test: 16/16, the
proposals as before. The game, three states (a menu, gameplay, gameplay
saved with the stick held), compared with its hand-made profile: 18/18 in
each; loop counter first of 22 to 28 (1 to 3 at its confidence), vsync
counter first of 20 to 28 and alone at high, pad word first of 7 with
latency 3 and "first link after 2"; `profile verify` passes every field of
that profile in each state. With L1/R1 and with cross/square in place of
L2/R2 (one gameplay state each) the pad result is the same. Through the MCP
server on the plain test program: `verify` on its profile, `discover`, then
`verify` on the loaded draft, all passing. Before, on the two gameplay states: 13/15
and 11/15.

**Not done.** No measured state lagged, so on that game 19 to 27 words
written by another thread stay undecided between the two kinds. Counters
that are not an aligned u32 are not searched. A controller's way through the
BIOS's pad modules has no repository test (the variant's first link is
simulated). One game is one game ([ROADMAP.md](ROADMAP.md)).

## 0.11.0 (2026-12-05): awkward moments, state bytes that compare across processes, pads on several slots

The follow-up to the exactness audit: its first open items measured on a game
from power-on, and the defects that turned up. No timing changed (the timing
model is still 3; recordings of the previous base replay as before:
[UPSTREAM_SYNC.md](UPSTREAM_SYNC.md#what-survives-an-upstream-update-measured)).
The ledger, [EXACTNESS.md](EXACTNESS.md), has the numbers: 111 claims now.

**Saves at awkward moments are exact (measured).** New test
`agent/tests/test_moments.py`: one scripted run from power-on in four kinds
of process; states saved in the middle of a disc read, while the IPU decodes
a movie, while a memory card is addressed and while voices sound; each
restored in the saving process (`state_load`, `checkpoint_restore`) and in a
fresh one, and compared with a process that never restored anything in every
vsync's cycle counts and all-region hashes and in the whole end state; from
the earliest state every vsync to the end of the script (8,475 on one game);
inputs replayed from a log with sticks and two pad slots, also when an input
is due on the first vsync after the load. Everything was equal on a BIOS boot
and on one commercial game ([EXACTNESS.md](EXACTNESS.md#awkward-moments-measured)).

**`activity` (new command).** What the emulated devices are in the middle of:
a disc read in flight, the IPU, DMA channels started, memory cards being
addressed and upstream's write guard, SPU2 voices sounding, scheduled events
([API.md](API.md#discovery-and-instance)). Read-only (measured: asked at every
vsync of a whole run against never). MCP: `pcsx2_state_info {activity:true}`.
It is how the test finds its moments on any game.

**State bytes no longer depend on the process (changed, save path only).** A
save state held host addresses that no load reads back (each GIF path's
buffer, each SPU2 voice's `SBuffer`, the PS1 CD-ROM's `pTransfer`, which only
becomes non-null at the first load) and the GIF paths' `readAmount` counters.
Two states of the same emulated instant therefore differed between two
processes and between a run that had loaded a state and one that had not,
with every cycle count and hash equal: the audit's end-state instrument could
not be used across processes. The fork now saves those fields as zero (three
marked edits in upstream's freeze functions, [UPSTREAM_SYNC.md](UPSTREAM_SYNC.md));
the live state and what a load does are unchanged. Equal machines give equal
state entries, with one field left to the comparing tool (`cpuRegs.code`).

**`step_ticks {pads}` (new).** Holds on several pad slots in one step:
`{"0": {buttons, lx, ly, rx, ry}, "1": {clear:true}}`; the reply lists every
held slot in `pads`. Applied at the same vsync start as an input timeline's
entries (measured against one, BIOS). `pad_set`, `pad_press` and `step_ticks
{pad}` are unchanged. Python: `Client.step_ticks(pads=...)`.

**GS reads say when they are not exact (new reply key).** `gs_field`,
`gs_vram`, `mem_read` and `mem_hash` on space `gs`, and `capture_start` with
`fields`, carry `renderer_warning` when the renderer is not the software
renderer: such a read is approximate and changes the GS entry of a later
save state (measured in 0.10.0).

**Corrected.**

- The audit's "second client" was the first client's connection
  (`Instance.client()` returns one shared `Client`), and its finding that a
  blocking `run` does not answer a second connection was that client's lock,
  not the server: the server answered 455,220 `state` requests during one
  blocking run. `test_exactness.py` now uses a connection of its own, during
  a blocking run and during an `async` one; `Instance.new_client()` is new.
- PROFILES.md's "check exactness" step and `profile discover` checked the
  stop field `exact`, which is a constant. Both now use `set_tick_pc`'s
  `path_may_run_through`; a discovered tick PC that a path runs through gets
  a note and at most `medium` confidence.
- The capture tool's description said state keyframes have an observer effect
  ("0 = no rewind and no observer effect"); 0.10.0 measured that they have
  none.
- `test_cleanup.py --emulator` acted on other sessions' folders when
  `PCSX2_AGENT_KEEP` pointed at a shared keep root, and failed there; its
  emulator part now has a keep root of its own.
- A boot-rooted recording stored only the configuration fingerprint of
  power-on; PCSX2 changes the game-fix set when the game's executable starts.
  It now also stores the fingerprint at `finish` (`engine.fingerprint_end`),
  and regeneration compares it.

- `test_discover.py` was run with a commercial game for the first time
  (11/15): the tick PC is found; its counter and pad proposals are not the
  hand-made profile's there ([PROFILES.md](PROFILES.md#the-automated-way-profile-discover)).
- `test_bios.py` +14 checks (158): `step_ticks {pads}`, `renderer_warning`
  with a hardware renderer. `test_mcp.py` +2 (34). `test_exactness.py` +4 (82). The MCP tool list
  stays within its 34,000 characters (33,984). Three more upstream files
  carry a marked edit (18 in all).
- Not done: a stop probe at a PC a path runs through still ends that path's
  block; [ROADMAP.md](ROADMAP.md#an-exact-stop-probe-inside-a-block-design-note)
  now says what an exact one needs.

## 0.10.0 (2026-12-05): the exactness audit: configuration provenance, cycle-verified restores, a ledger

0.10.0 is the engine after two lanes that both worked as 0.9.0 were merged:
the exactness audit (this entry) and profile discovery with the recordings
that outlive the emulator version (the next two entries). Where this entry's
changes are named elsewhere in the docs they carry 0.10.0.

The audit's ledger is [EXACTNESS.md](EXACTNESS.md): every exactness claim the
fork makes, the test behind it and its units, what was disproved and what is
still untested. No timing changed: the timing model is still 3, and the
reference digests of 0.8.0 recordings are unchanged.

**Configuration provenance (new).** `config` reports the emulation-affecting
configuration in force, after the game database and per-game settings were
applied: speed hacks, clamp modes, the floating-point control words (round
modes), the game fixes by name, patches, the renderer and frame rates, the
timing model and the BIOS identity (checksum, description, an XXH3 of the ROM
image; no content), as flat keys with one fingerprint. `hello.emulator` gains
`config_fingerprint` and `reference_config`. Every recording carries the
object: a frame store's `run.json` (`config`, `game`), `<state>.json` next to
a `state_save`, `<log>.json` next to an input log. `restore_frame` replies
`config_check`, `state_load` replies `config_recorded` / `config_differing` /
`config_warning`, `pcsx2dbg.inputs.replay()` returns `config`, and the new
module `pcsx2dbg.provenance` (`recorded`, `check`, `diff`, `live`) compares
recordings with an instance or with each other, naming the differing keys.
Before 0.10.0 a recording said nothing about speed hacks, clamping, rounding,
game fixes, patches or the BIOS, and nothing warned when a replay ran on a
different machine.

**The reference configuration (new).** `reference-1`: what a ground-truth
capture runs with and why ([EXACTNESS.md](EXACTNESS.md#the-reference-configuration)).
`config` lists every deviation. `LaunchConfig.preset` (`"auto"` | `"reference"`
| `"none"`): with the launcher's generated minimal ini the reference values
are now written into the ini explicitly (they are PCSX2's defaults on this
base, so timing is unchanged) and the clock is fixed at 2026-01-01 00:00:00
unless `rtc` says otherwise; before, the generated ini left all of it to
PCSX2's built-in defaults and a cold boot from Python read the host clock.
With a base ini of your own nothing is forced unless you pass
`preset="reference"`.

**`restore_frame` verifies cycle counts (changed).** `verified` was a
comparison of root hashes only; the cycle counters are in no hashed region,
so a replay that reached the recorded memory at another emulated instant
verified. Now every replayed frame's `ee_cycle` and `iop_cycle` must equal the
recorded ones too (`cycles_verified`, `first_cycle_mismatch_frame`).

**The divergence finder compares `iop_cycle`** and reports both stores'
lengths (`same_length`); before, equal roots and EE cycles over the common
prefix counted as no divergence.

**Stop probes at a PC a path may run through are flagged.** `set_tick_pc`
replies `path_may_run_through` and `probe_add {action:"stop"}` replies
`run_through_pcs`, both with a `timing_note`: the one documented case in which
arming a stop probe is not timing-neutral is no longer silent.

**Corrected claims.** Memory watches do change timing while armed (README
said they had no observer effect; measured: 2 to 5 EE cycles at the first
vsync); "equal root hashes mean equal machine state" is now "equal contents
of the hashed regions"; a frame record is the machine inside the vsync start,
before that vsync's interrupt bits, and differs from a stop at the same vsync
in three register regions ([FORMATS.md](FORMATS.md)); with no client attached
the fork runs its own timing model, not upstream's.

- New test `agent/tests/test_exactness.py`; new engine file
  `pcsx2/DebugTools/AgentConfig.cpp`; new module `pcsx2dbg/provenance.py`.
## Recordings that outlive the emulator version (2026-12-05; Python side, engine unchanged)

**Boot-rooted recordings and regeneration by replay** (`pcsx2dbg.recording`,
command line `python3 -m pcsx2dbg.recording`, MCP `pcsx2_launch
{boot_recording}` and `pcsx2_capture {action: record_start | record_state |
record_take | record_stop | record_info | record_compare | regenerate}`). A
save state loads only in the emulator version that saved it, so every
recording rooted at a state is lost at an upstream update that raises the
save-state version. A recording rooted at power-on is not: the instance is
created paused with a fixed clock, and the recording keeps the launch
settings, the BIOS files' and the disc's identity, the memory-card images,
every pad slot's input from the first vsync, the profile's words at every
tick and cycle counts and hashes at every vsync; its states are accelerators
tagged with their save version. `recording.regenerate(recording, out,
app=...)` replays it from power-on on any build, saves every state again at
its instant and reports, take by take, the first vsync and the first tick
that differ (which words, both sides' cycle counts, the last equal tick), with
inputs applied on the recorded vsync timeline or keyed by game tick. Format
`pcsx2-agent-recording/1` ([FORMATS.md](FORMATS.md)); why and what each
alignment proves: [DETERMINISM.md](DETERMINISM.md#recordings-across-emulator-versions);
measured between PCSX2 v2.9.114 and v2.9.217:
[UPSTREAM_SYNC.md](UPSTREAM_SYNC.md#what-survives-an-upstream-update-measured).

- A recording is a chain of takes; a later take can be recorded in another
  process from the previous take's end state (`Recorder.resume`), and the
  whole chain regenerates from the first take's power-on in one pass.
- `LaunchConfig.cards` {1 | 2: image}: a memory-card image is copied into the
  instance's scratch as that slot's card. Without it a slot starts with a
  fresh, unformatted card, as before.
- `agent/tests/test_regen.py`: the same-build round trip (regular suite), and
  with `--record-app` the check across two builds; `--refs` keeps reference
  recordings for the upstream-update procedure
  ([UPSTREAM_SYNC.md](UPSTREAM_SYNC.md)).
- The MCP tool list's size budget went from 33,000 to 34,000 characters for
  the new actions (33,887 now).

## 0.9.0 (2026-12-05): profile discover

**`profile discover`: a draft profile for a new game.** `pcsx2_profile
{action:"discover"}` (Python `pcsx2dbg.discover.discover(client, root)`,
command line `python3 -m pcsx2dbg.discover`) runs the procedure of
[PROFILES.md](PROFILES.md) against a game that is in a menu or in gameplay
and proposes, each with evidence and a confidence: the tick PC (count probes
on every loop head and function entry, the once-per-frame group, each loop's
back edge and stack pointer, then verification by stepping 300 ticks in the
current state and in every state given); `loop_counter` and `vsync_counter`
(+1 per tick, told apart by the writer's stack and the place in the frame);
the pad word, its role (held or edge-triggered), bit order and
`pad.latency_ticks` (two buttons pressed, held and released from a
checkpoint); and a linear congruential generator. It writes
`profile.draft.json` and `evidence.json` under the instance root and applies
nothing: the machine state, the tick PC, probes and write watches are put
back. The engine is unchanged by this; it uses probes, write watches,
`step_ticks` and checkpoints as they were. Results on the test program and on
one commercial game: [PROFILES.md](PROFILES.md#the-automated-way-profile-discover).

- **A state file says which game it belongs to.** `states.state_info(path)`
  and `pcsx2_state {action:"info"}` report `game` {crc, elf, serial,
  elf_executed, bios}, read from the state's (zstd) internal-structures entry
  with the decompressor the frame-store reader already uses.
  `states.same_game(info, hello)` compares it with the running game, and
  `pcsx2_state {action:"load"}` refuses a state of another game before the
  load (`allow_other_game: true` overrides); `info` adds `same_game`.
- `Profile.summary()` and `pcsx2_profile {action:"load"}` show `draft: true`
  for a profile with `extra.draft`.
- Fixed: a profile with `timing` of the wrong type (`[]`, a string) was
  accepted as if absent; it is refused, naming the key. The example profile
  shows `crc` and `timing`.
- **Windows build.** The whole emulator with the engine compiles and links
  with MSVC 19.52 through CMake in CI (two runs, before 0.8.0 and on the
  0.8.0 engine; upstream's unit tests pass). The emulator was never started
  there.
- Docs: which instant an input-log record belongs to (the vsync at which the
  input was applied; a replay needs no offset), measured on a BIOS boot
  ([RECIPES.md](RECIPES.md#6-exact-replay), [FORMATS.md](FORMATS.md));
  TESTS.md leads with the current results and keeps history below;
  DETERMINISM.md says per section which base and version its numbers come
  from; ROADMAP.md lists only what is open, with what each item would take.
- New test `agent/tests/test_discover.py`; `test_offline.py` checks the pure
  parts (code scan, groups, ranking, generator fit, pad roles, the draft).
- Fixed: reading a watch table that is still armed said "not a watch table";
  it now says to remove the table first. PROFILES.md's step 6 showed that
  order and is corrected.

## 0.8.0 (2026-12-05): arming the tick PC no longer changes timing

**Timing (changed).** Until 0.7.x an armed stop probe (the tick PC, a `stop`
probe, a `run {until:{pc}}` target) was compiled like an upstream breakpoint,
as a block of one instruction, so the block starting there was split and its
cycle rounding moved: a run with the tick armed was not cycle-identical to
the same run without it, even at a pure branch target (the fork's test
program: 4 EE cycles at the first vsync). Now the EE block at an agent stop
probe keeps its extent ("whole probe blocks"), and an agent stop probe on the
IOP starts a block, so a halt there no longer drops the cycles of the block's
earlier instructions. The contract
([DETERMINISM.md](DETERMINISM.md#whole-probe-blocks-080-arming-the-tick-pc-changes-no-timing)):
at a PC every path reaches by a branch or jump, armed equals not armed and
halting equals not halting, cycle for cycle; at a PC a path runs through, that
path's block ends there, the same in every armed run, halting or not. Inline
probes were re-measured with cycle counts: no effect.

**Recordings made before 0.8.0 with a stop probe armed** (every tick-stepped
recording) were timed with split probe blocks and replay exactly only with
them. Nothing is lost: the engine keeps that shape. Select it with
`pcsx2_launch {split_probe_blocks:true}` / `LaunchConfig.split_probe_blocks` /
`PCSX2_AGENTDBG_SPLIT_PROBE_BLOCKS=1`, at run time with `jit_reset
{probe_blocks:"split"}`, or once per game with the profile's
`timing.probe_blocks: "split"`. `restore_frame` reads the store's timing model
and switches by itself; `pcsx2dbg.inputs.replay()` and `pcsx2_input
{action:"replay"}` do the same from the log's header (a recording that does
not say was made before 0.8.0 and gets split blocks). Verified: 300-tick hash
logs recorded with 0.7.0 replay identically on 0.8.0 with split blocks (test
program and one commercial game).

- `hello.emulator.probe_blocks` (`whole` | `split`) and `timing_model` (1
  upstream blocks, 2 canonical + split probe blocks, 3 canonical + whole).
- `jit_reset {probe_blocks}`; reply `probe_blocks`, `timing_model`, `changed`.
- Frame stores: `run.json` gains `emulator.canonical_blocks`, `probe_blocks`,
  `timing_model` and `stop_probes`; the input log's every-slot header carries
  the timing model, the engine version, the tick PC and the armed stop-probe
  set in bytes that were zero before (format version unchanged).
- `restore_frame` reply: `store_timing_model`, `probe_blocks`,
  `probe_blocks_changed`, `timing_warning`?, `store_stop_probes`? /
  `armed_stop_probes`? when they differ.
- New test `agent/tests/test_observer.py` (27 checks on the test program).

**Fixed: a log-only memwatch on kernel RAM stopped the run.** The kernel
reaches its RAM through the kseg0 mirror; a watch given as a physical address
(`0x00001160`) matched such an access in the emitted compare (standardised
addresses) but not in the engine's second test (raw address), which then
handed the hit to upstream's breakpoint path: `run {until:{ticks:2}}` stopped
early with reason `breakpoint` at a kernel PC and the watch logged nothing.
The engine now compares standardised addresses, and a hit on an agent watch
never takes upstream's break path. Regression check in `test_game.py`.

**Build.** `DebugServer.cpp` compiles under MSVC (`NOMINMAX`, no second
`WIN32_LEAN_AND_MEAN`).

## 0.7.0 (2026-12-05): recordings outlive every cleaning command; scratch is removed at shutdown

**Where files go (changed).** A session now writes two trees
([SAFETY.md](SAFETY.md#where-a-sessions-files-are)). The write root of every
instance, `Instance.root`, is `<keep root>/<session id>/<instance>/`, with the
emulator's log next to it as `<instance>.log`. **It was
`<scratch base>/<session id>/<instance>/root/`**, with `emulator.log` beside
it. The keep root is `PCSX2_AGENT_KEEP`, `Session(keep_base=...)` or
`pcsx2_launch {keep}`, by default `<scratch base>/keep`. Code that takes the
root from `Instance.root`, from the launch reply or from `hello.instance.root`
needs no change; code that built the path from the scratch folder does.
`Session.keep_dir` and `Session.keep_path(name)` name the session's keep
folder; the tests write their reports there (`<keep root>/<session
id>/report-bios.json`).

**Scratch is removed when an instance shuts down (changed).** Once the
emulator process is gone, `Session.shutdown`, `Session.close`,
`pcsx2_shutdown` and `sessions stop` remove the instance's data folder, BIOS
copies first, and the session's scratch folder and owner record when nothing
is left in them. The shutdown result has `cleanup` {`freed_bytes`, `kept_in`}.
Until now every session left its scratch folder behind, each with a copy of
the BIOS, and no tool removed it. A session that wrote nothing now leaves
nothing. `Session(retain_scratch=True)` / `PCSX2_AGENT_RETAIN_SCRATCH=1` keeps
the data folder (minus the BIOS copies) for debugging.

**No command deletes a recording (fixed).** `sessions reap` and `sessions stop
--rm-scratch` used to delete a session's whole scratch folder, captures
included. Now every cleaning command classifies first
(`pcsx2dbg/cleanup.py`): BIOS copies, emulator data, a memory card nothing was
written to, disc clones and the launcher's own copies are disposable;
everything else is a keeper and stays, including the write root of sessions
made by older versions, a memory card with data and any file the tools do not
recognise. A session that still has keepers in scratch keeps its record
(state `closed`); `stop --rm-scratch` then exits with status 3.

**`sessions clean` (new).** Lists every leftover with owner, age, size and
contents and removes what is provably disposable: closed and dead sessions,
and scratch folders without a record (one per session of every earlier
version) once no process uses them. `--dry-run` only lists; `--session ID
--delete-keepers` deletes one ended session's keepers after printing each path
and size. MCP: `pcsx2_sessions {clean, dry_run, sessions}`, without a way to
delete keepers. `--only` limits any `sessions` command to the `--scratch`
bases given.

**Guards (new or tightened).** Every deletion is checked against the real path
of its scratch base or keep root; symbolic links are never followed; a record
is followed only when it lies next to the folder it names (a record could
previously name any folder for the reaper to delete); the home folder, the
file-system root and protected folders are refused as scratch base, keep root
and deletion target; instance names may not start with `.` or `-`; the
session id `keep` is reserved.

Tests: `test_cleanup.py` (new; synthetic trees for every refuse and allow
case, and with `--emulator` a BIOS capture that survives `stop`, a crashed
owner, `reap` and `clean`).

**Busy or gone (new).** A request that gets no reply no longer raises a bare
timeout or a connection error. The Python client raises `EmulatorBusy` (a
`TimeoutError`: the emulator is alive; with the command, the time waited, the
VM's state, whether it advances, and for a run its `run_seq` plus how to wait
or interrupt) or `EmulatorGone` (a `ConnectionError`: with the exit status
where the system gives one, the cause, crash reports and the last log lines).
The MCP bridge returns the same as a JSON error (`error: "busy"` / `"gone"`,
`next`), drops an instance that is gone and releases the run lock
([API.md](API.md#no-reply-busy-or-gone)). A failed launch now quotes the
emulator's last log lines.

- **Fixed: a late reply could be read as the answer to the next request.**
  After a client timeout the connection stayed open, so the reply that
  arrived later was returned for whatever was asked next. The client now
  closes the connection after a timeout, a failed read or any interruption.
- **Fixed in the engine: a client that gave up could end the emulator.** A
  reply sent in several pieces (a blob) to a connection the client had closed
  raised `SIGPIPE`. The DebugServer's sockets no longer raise it.
- `state` adds `run_seq` and `last_stop_seq`, so that a client that lost a
  run's reply can `run_wait` for that run.
- The emulator's standard error (the DebugServer's and the agent exit's own
  lines, such as the lease running out) is kept as `<instance>.stderr.log`
  next to `<instance>.log`; the launcher reads the exit cause from it.
- `Instance.process_report()`; `Instance.shutdown()` returns at once for a
  process that is already gone (`already_gone`), and `alive_after` now means
  the recorded process, not a PID that was reused.
- The bridge's wait beyond a tool's `timeout_s` is `PCSX2_AGENT_REPLY_SLACK_S`
  (30 s as before).

Tests: `test_client.py` (new; a fake DebugServer for every case).

**Captures budget the disk (changed).** `capture_start` refused to start with
less than 20 GiB free, whatever the capture's size, so a short capture could
not run on a nearly full disk, and a long one on a disk just above the floor
started and was cut off. Now ([API.md](API.md#the-disk-budget-of-a-capture-070)):

- the floor `min_free_gb` is **2 GiB** by default (it was 20), in the engine,
  so raw-socket callers get it too; `PCSX2_AGENT_MIN_FREE_GB` still sets a
  machine's own;
- a capture that names `max_frames` is estimated (frames, keyframes, states,
  fields) and refused before anything is written unless it fits above the
  floor with a margin of one half; the error gives the free space, the
  estimate, how many frames fit and the ways out;
- the reply has `disk` {free_bytes, floor_bytes, bytes_per_frame_estimate,
  estimate_bytes, need_bytes, room_frames, bounded}, and `dry_run: true`
  returns it without starting;
- a refused start no longer leaves an empty store folder behind.

**MCP tool descriptions rewritten (changed text, same tools and parameters).**
Each of the 59 descriptions now says what the tool does, what it returns (big
data as file paths), what it needs (an instance, a paused VM, a tick PC, the
run lock) and which call usually follows. The served list shrank from 37,812
to 31,553 characters although the descriptions say more: the `instance`
parameter's description (59 copies) and `additionalProperties` left the
schemas, address parameters share a short description, and facts common to
all tools are in the server instructions. `test_offline.py` bounds the list
at 33,000 characters.

**A state file can be inspected before it is loaded (new).**
`pcsx2dbg.states.state_info(path)` reads a `.p2s` file's save-state version
without an emulator, and `loads_in(info, hello)` says whether a build loads
it; MCP: `pcsx2_state {action: "info", path}` (`save_version`, `exact`,
`loads_here`, `why`). The game's serial is not read (it is inside a
compressed entry).

**An engine the client cannot drive is refused (changed).** `Session.launch`
and `pcsx2_launch` shut the instance down again and fail with the reason
when `compatibility()` says the pair is not supported (another MAJOR, or an
engine older than `MIN_ENGINE`); `pcsx2_attach` does not attach. Until now
the reply carried a note and the session went on.
`allow_incompatible_engine` overrides.

**Continuous integration, and a test program so the game tests run for anyone (new).**

This part changes no DebugServer command or reply.

- **A self-contained test program** (`agent/tests/testprog/build.py`): a
  Python script that assembles a small EE program itself and writes a PS2 ELF,
  its profile and its symbols. No SDK, no third-party code, no game data. A
  main loop with a stable top, a loop counter, a vsync counter driven by a
  vertical-blank interrupt handler, a linear congruential generator, a
  checksum computed through two alternating entry points with a read of EE
  timer 0 (so that emulated timing shows up in RAM), and a changing picture.
  It does not read the pad. `test_game.py`, `test_step.py` and
  `test_restore.py` use it when no `--iso` / `--profile` is given (a build and
  a BIOS are still required), and `test_step.py` / `test_restore.py` then make
  their own save state. Results: [TESTS.md](TESTS.md).
- **Tests.** A profile with `"extra": {"reads_pad": false}` makes the game
  tests replace pad-driven differences by a memory write (the divergence check
  in `test_game.py`, the detours in `test_restore.py`). `test_game.py` arms
  the tick PC in its second instance as well: the tick's block is compiled on
  its own, so arming it moves the EE cycle rounding of the code that starts
  there (measured on the test program: 1 cycle per pass), and runs that are
  compared must have the same stop probes ([DETERMINISM.md](DETERMINISM.md)
  already said so; the test relied on a game where it happened not to
  matter). `test_game.py --min-free-gb`. New emulator-free checks:
  `check_mcp_stdio.py`, `check_docs.py`. `test_sessions.py` runs on Windows
  (33 of its 35 checks apply there).
- **CI** ([TESTS.md](TESTS.md#continuous-integration)): `agent-ci.yml` (the
  emulator-free checks on Linux, macOS and Windows, Python 3.10 and 3.15),
  `agent-syntax.yml` (the engine parsed by clang and GCC on Linux, no
  precompiled header), `agent-build.yml` (the emulator built on Linux and
  Windows through upstream's reusable workflows, by hand and weekly).
  Upstream's own push-triggered build workflows are disabled on the fork
  through the GitHub API ([UPSTREAM_SYNC.md](UPSTREAM_SYNC.md#ci-on-this-fork)).
  No emulator is started and no BIOS or game is used in CI.
- **Windows: `psutil` is a regular dependency there** (`pip install -e
  agent/python` is the same command on every system).
- **Engine, portability only** (found by the Linux build, which has no
  precompiled header and uses GCC's standard library): `DebugServer.h`
  includes the header for the integer types it uses; `AgentJson::Value` keeps
  an object's members in a small struct instead of
  `std::pair<std::string, Value>`, which libstdc++ cannot instantiate.
  No behaviour changes. With them the Linux build passes in CI (clang 17: the
  emulator links, upstream's unit tests pass); the Windows build has not
  completed a run yet.

## 0.6.0 (2026-12-05): what runs is reported and checked; input files for every pad; one version number

The first version on the PCSX2 v2.9.217 base (next entry). The game tests were
run on this base with one commercial game, before and after these changes:
`test_game.py`, `test_step.py` and `test_restore.py` pass, so the determinism
properties hold on v2.9.217 ([TESTS.md](TESTS.md) has the counts).

**Versions (changed).** The engine's `server_version`, the Python package's
`pcsx2dbg.__version__` and the MCP server's `serverInfo.version` are now one
number, written once in `agent/python/pcsx2dbg/_version.py` (the emulator
build reads the same file). The package said 0.3.0 while the engine said
0.5.0; both are 0.6.0 now. The compatibility rule is in
[API.md](API.md#versions): `Client.versions()`, and `versions` in the replies
of `pcsx2_launch` and `pcsx2_attach`, say how the pair fits.

**`hello` (additions; one changed value).**

- `emulator.save_version` is the build's real save-state version, as the hex
  string `state_save` reports (`"0x9a5d0000"`). **It was the number 0.** A
  state loads only in a build with the same value.
- `emulator.pcsx2_version` (`"2.9.217"`) and `emulator.base` {`tag`, `commit`}:
  the upstream release this build derives from.
- `game` {`running`, `kind` disc|elf|bios|gsdump|none, `has_disc`, `serial`,
  `crc`, `current_crc`, `title`, `disc_version`, `disc_elf`}: what is running.
- `instance.pid` is also reported on Windows (it was left out there, which
  made the launcher's ownership check fail; unverified on Windows).

**Profiles are checked against the running game.** A profile's `serial` and
the new optional `crc` are compared with `hello.game` before the profile is
applied (`Profile.apply`, `pcsx2_launch {profile}`, `pcsx2_profile` load /
apply; `pcsx2_profile {action:"check"}` only compares). Another game is an
error: nothing is applied, and a launch shuts its instance down again.
`allow_mismatch=True` / `allow_profile_mismatch:true` overrides. A profile
that names neither, a BIOS boot, and an engine older than 0.6.0 are "not
checked", not errors ([PROFILES.md](PROFILES.md)).

**Input files record every pad slot (format 2).** Until now an input log and a
store's `inputs.bin` held one port. Both keep that file unchanged (32-byte
records, one port: every existing reader and every older engine still reads
it) and gain a second file with all eight pad slots behind a versioned header:
`<log>.ports` and `<store>/inputs_ports.bin` ([FORMATS.md](FORMATS.md)).

- `input_timeline` takes `ports` (`{"0": [entries], "1": [entries]}` or
  `[{port, entries}]`): one step function per pad slot on one base. `entries`
  with `port` still means one slot. **Changed:** `mode:"append"` with a `port`
  other than the timeline's now adds a track for that slot (it used to append
  to the existing slot); without `port` it continues the first slot as before.
- `input_log {on}` replies `format` 2 and `ports_path`; `input_status` adds
  `pads` (every slot with a controller) and, for a timeline, `ports`.
- `restore_frame` applies every recorded slot and replies `inputs_all_ports`.
  A store without `inputs_ports.bin` (made before 0.6.0) replays from the
  32-byte records exactly as before.
- `run.json` gains `inputs` {format, file, record_bytes, ports_file,
  ports_record_bytes} and `emulator.server_version`.
- Python: `pcsx2dbg.inputs` (`read_log`, `read_store_inputs`, `InputLog`,
  `replay`); `Store.inputs()` records carry `pads`; `LaunchConfig.pads` (1 or
  2 controllers). MCP: `pcsx2_input {action:"log_info"|"replay"}`,
  `pcsx2_input {action:"timeline", ports}`, `pcsx2_launch {pads}`.
- Proof that old material still works: `test_bios.py` replays
  `agent/tests/fixtures/input_log_v1.inputs`, a one-port log recorded by 0.5.0
  on a BIOS boot (pad records only), and restores a store without the new
  file. On the development machine a log, its start state and a frame store
  made by 0.5.0, for the BIOS and for one game, replay on 0.6.0 to the end
  hash and the cycle counts 0.5.0 recorded, and every `restore_frame` on the
  old stores verifies.
- Not covered: the v1 hold (`pad_set`, `step_ticks {pad}`) still drives one
  port at a time ([ROADMAP.md](ROADMAP.md)).

**Fixes.**

- `pcsx2_table {read|columns}`, `pcsx2_audio {analyze}` and `pcsx2_store` on
  an attached instance: a relative path raised `TypeError`. It now resolves
  against the write root that instance reports in `hello`, and without one
  the error says to give an absolute path.
- `pcsx2_symbols {build}` without an instance wrote the file and silently
  skipped the load. The reply now says so (`loaded: null` and a `note` with
  the call that loads it); on an attached instance it loads. Each source
  reports `skipped_lines` (lines with text that were not understood) and a
  `warning` names sources that gave no symbol.
- `pcsx2_audio {analyze}` promised per-vsync data and returned a summary. It
  now writes one CSV row per vsync (`<path>.vsync.csv`, or `out`), returns
  rows `start..start+max` inline on request, and the summary adds
  `first_sound_vsync`, `last_sound_vsync`, `loudest_vsync`.
- `capture_start` under the free-disk floor answered `not enough free disk
  space (min_free_gb)`. It now gives the free space, the floor and what to do.
  The Python client and the MCP bridge take a machine-wide default floor from
  `PCSX2_AGENT_MIN_FREE_GB` when a request names none.
- Windows, by code reading (not run there): the write-root guard compared
  paths with `/` only, so every write would have been refused; it now follows
  the host's separators and ASCII case rules, also refuses junctions as a final
  component, and its string rules are unit-tested for both conventions
  (`tests/ctest/core/agent_path_tests.cpp`, built by upstream's `unittests`
  target). The free-disk query returned "unlimited" there; it now uses
  `std::filesystem::space` on every host.
- `test_offline.py` left a folder in the temp dir that `sessions list` then
  reported as unowned. It removes its folder, and the folder's name no longer
  looks like a scratch base.
- `v1_smoke.py` launches through the launcher like the other tests (no more
  macOS-only `open`, no required `--ini` / `--lock`; it reads the
  `PCSX2_AGENT_*` variables and skips without a build or a BIOS).
- `pxfs.Store.verify()` also finds XXH3 in the system's libxxhash, so page
  verification no longer depends on the `xxhash` package being installed.
- The compiler warning in `AgentSymbols.cpp` (an ignored `nodiscard` result).

## Upstream update to PCSX2 v2.9.217, first released as 0.6.0 (old save states do not load)

The fork moved from upstream `aa7ab4306e` (PCSX2 v2.9.114, 2026-10-08) to
upstream `ed0665a5cb` (PCSX2 v2.9.217, 2026-12-05): 206 upstream commits. The
fork's commits were replayed on the new base without a conflict; the fifteen
hooked files and every hook were checked against
[UPSTREAM_SYNC.md](UPSTREAM_SYNC.md). `server_version` stayed 0.5.0 through the
update itself: the DebugServer's commands and replies did not change. `version.pcsx2_rev` and
`hello.emulator.rev` (`v2.9.217-<n>-g<hash>`) tell the two bases apart.

- **Save-state version: changed, `0x9A590000` to `0x9A5D0000`** (four upstream
  bumps: the pad type numbering, the PS1 CD-ROM struct, the VU registers, the
  FPU registers; [UPSTREAM_SYNC.md](UPSTREAM_SYNC.md) describes each). **Save
  states, checkpoints on disk, state keyframes in frame stores and recordings
  that start from a state, when made before this update, load only with a
  build of branch `base/v2.9.114`**, which keeps the fork on the old base. The
  new build refuses them with `save state version 0x... is not loadable by
  this build`. Frame stores' page data, fields and inputs stay readable
  offline. `AgentDebugExact.bin` is unchanged (its own version, still 3).
- **Emulation changed upstream** in the same range (EE and VU flag and
  rounding cases, an unaligned load in the EE recompiler, memory breakpoints
  in the IOP recompiler, bounds checks in the CD-ROM, VIF and memory-card
  code, a DualShock 1 pad type). The fork adds nothing to these, but an input
  recording made on the old base is not guaranteed to replay tick for tick on
  the new one. Re-record on the new base, or keep using a build of
  `base/v2.9.114` for old material.
- **Engine adaptation (one place).** Upstream replaced the 32-entry FPU
  control-register array with the single `fcr31`. The EE register block
  (`regs`, frame stores, tables) keeps its layout: the FCR0 slot at 0x330 now
  comes from upstream's `FPU_REVISION` constant (the same value, 0x2E30) and
  the FCR31 slot at 0x334 from `fpuRegs.fcr31`.
- **v1 `read_registers`, category `FCR` (upstream's change, passed through):**
  entries 1 to 15 now read as the revision and 16 to 30 as FCR31; they used to
  read 0. Entries 0 and 31 are as before.
- **Dependencies.** Upstream's macOS script now builds Qt 6.12.1 (was 6.11.2)
  and SDL 3.4.22 (was 3.4.18), and builds MoltenVK with CMake instead of
  `xcodebuild`. `agent/scripts/build_deps_macos_x64.sh` follows: its MoltenVK
  deployment-target workaround is gone with the `xcodebuild` calls it patched,
  and `PCSX2_AGENT_DEPS_JOBS=<n>` limits the compile jobs. A prefix built for
  the old base cannot build the new one, and the other way round
  ([BUILD.md](BUILD.md)).
- **Verified on the new base** (macOS on Apple Silicon, x86_64 build under
  Rosetta 2): the dependency prefix and the emulator built from scratch;
  `test_offline.py` 28/28, `test_sessions.py` 35/35, `test_bios.py` 97/97,
  `test_mcp.py` 22/22 (59 tools), the same counts as on the old base. Not run: the three game tests and `v1_smoke.py`
  ([TESTS.md](TESTS.md)).
- **Docs for a fresh machine.** The clone step names the branch; the Python
  client goes into `agent/.venv` and the MCP registration examples use that
  interpreter and pass the BIOS folder and the run lock with `--env`; the
  quick starts begin with the BIOS-only path the tests cover; SETUP.md says
  which BIOS files are used, how much disk a session takes and how to clean
  up; AGENTS.md says that upstream's contribution policy is about upstream,
  not about work on this fork.
- **Docs.** The root `README.md` is now the fork's own (upstream's text is no
  longer carried). [UPSTREAM_SYNC.md](UPSTREAM_SYNC.md) gained the list of
  bases, the save-state file's layout, a pre-flight check and the "keep the
  old state as a branch" step; [ROADMAP.md](ROADMAP.md) gained "States and
  recordings across emulator versions".

## Unreleased: generalization for public release (breaking)

The fork was written for one project on one machine. This change removes
everything specific to that project and that machine. The DebugServer's
commands and replies are unchanged, apart from the server name; everything
around them was renamed, and there are no aliases for the old names.

- **Layout.** The toolkit folder, which was named after the first project, is
  now `agent/` (Python package, MCP bridge, tests, scripts, profiles, docs).
  `docs/agent-debug/` moved to `agent/docs/` and `tools/agentdebug/` to
  `agent/tests/` and `agent/scripts/`. The entry point is `agent/README.md`;
  the fork branch is `agent-debug`.
- **Environment variables.** Every client-side variable now starts with
  `PCSX2_AGENT_` (`PCSX2_AGENT_APP`, `_BIOS_DIR`, `_INI`, `_SCRATCH`, `_LOCK`,
  `_SCRATCH_BASES`, `_OWNER_LABEL`, `_PROFILE`, `_ISO`, `_PROTECTED`,
  `_DISPLAY`). The earlier client prefix is gone, and so is the variable that
  pointed at a project repository. The CMake options and the signing variable,
  which carried the first project's name, are now
  `PCSX2_AGENT_SKIP_METAL_SHADERS` (compile definition
  `PCSX2_AGENT_NO_METAL_SHADERS`), `PCSX2_AGENT_SIGN_APP` and
  `PCSX2_AGENT_SIGN_IDENTITY`. The emulator-side names are unchanged:
  `PCSX2_MCP_PORT`, `PCSX2_AGENTDBG_ROOT`, `PCSX2_AGENTDBG_LEASE`,
  `PCSX2_AGENTDBG_NOPRESENT`, `PCSX2_AGENTDBG_UPSTREAM_BLOCKS`, `PCSX2_NO_MCP`
  and the `-agentdbg-*` flags.
- **`hello.server` and `version.server` are now `pcsx2-agentdebug`.** A client
  that checked the old name must check the new one.
- **No built-in game or machine defaults.** The BIOS folder must be supplied
  (`PCSX2_AGENT_BIOS_DIR` or the launch argument; none is included and there is
  no default). The base ini is optional (`PCSX2_AGENT_INI`; without it a
  minimal ini is generated). The default scratch base is
  `<temp dir>/pcsx2-agent` and the default run lock is
  `<temp dir>/pcsx2-agent.lock`. The emulator build is `PCSX2_AGENT_APP`, else
  the first usual build output found in the checkout.
- **Per-game profiles.** What the tools need to know about a game (the tick PC,
  named memory ranges, the pad, symbol sets) now comes from a JSON profile the
  user writes: schema `pcsx2-agent-profile/1`, module `pcsx2dbg.profile`
  (`Profile.load(path)`), MCP tool `pcsx2_profile`, `pcsx2_launch {profile}`,
  variable `PCSX2_AGENT_PROFILE`; example with made-up values in
  `agent/profiles/example.json`. It replaces the test profile for one game that
  used to ship with the tests.
- **Tests skip without user inputs.** `test_game.py`, `test_step.py` and
  `test_restore.py` take `--iso` (or `PCSX2_AGENT_ISO`) and `--profile` (or
  `PCSX2_AGENT_PROFILE`; it must name `memory.loop_counter`), the latter two
  also `--state`. `--symbols FILE...` replaces the option that pointed at a
  project repository; `--audio-after-vsyncs N` and `--expect-sound` replace
  the option that timed one game's intro movie. Without their inputs the tests
  print `SKIPPED: ...` and exit 0. New `test_offline.py` needs no emulator, no
  BIOS and no game.
- **Symbols.** `pcsx2dbg.symbols.convert(sources, out)` replaces
  `symbols.build(...)`: it merges any symbol lists (nocash `.sym`, CSV,
  `name = 0xADDR;` assignment lists), lowest priority first, instead of reading
  one project's repository layout. MCP: `pcsx2_symbols {action: "build",
  sources: [...]}` replaces the action that did the same for that layout.
- **Launcher portability.** `launcher.protected_dirs()` (the user's own
  emulator data on macOS, Linux and Windows, plus `PCSX2_AGENT_PROTECTED`)
  replaces the constant `PROTECTED`. `LaunchConfig.visible` shows the window
  when a person asks for it. Besides the macOS path (`open`), there is a direct
  launch path for Linux and Windows (`PCSX2_AGENT_DISPLAY` names an X display
  for hidden runs). **That path is unverified:** the fork has been built and
  run only on macOS on Apple Silicon, as an x86_64 build under Rosetta 2.
- **Signing.** The build signs the app ad hoc. A named identity is used only
  when `PCSX2_AGENT_SIGN_IDENTITY` is set (`agent/scripts/sign_app.sh`).
- **Python packaging.** `agent/python/pyproject.toml`: `pip install -e
  agent/python` installs `pcsx2dbg` (and the `pcsx2-agent-sessions` command).
- **MCP bridge.** 59 tools (new: `pcsx2_profile`). Its docs resources follow
  the new layout.
- **Docs.** Rewritten without the first project's names, addresses and paths.
  Examples use placeholder addresses.
- **One error text.** Loading a save state of another save version now says
  "a state loads only in the PCSX2 version that saved it".

## 0.5.0 (2026-11-17): memory-card re-seat; states carry the cards' seat

- **Why.** In a chain of save states, a game's memory-card check could keep
  answering "same card" with what it had cached from the card the first state
  was made with, whatever card was mounted, so a save could not be written.
  Cause, in upstream: a load ejects the cards only when `FileMcd_GetCRC`
  differs from the value stored in the state, and for an unwritten PS2 card
  that value is only the 8 bytes at file offset 0x210 (page 1), which are FF on
  every freshly created card; and states do not carry the card's terminator
  (`_mcd::term`) or the AutoEject countdown, so the change that an eject in
  the first session produced was gone after the next save and load (terminator
  back to READY, no eject).
- **`card_reseat`** (new): pull a card at an exact vsync start and reinsert it
  `frames` vsyncs later (upstream's force eject: dead air, then NOT_READY), so
  the game's next check sees a changed card. Scheduled by absolute agent vsync;
  the input log marks it (record bytes 16..21; byte 19 = cards out); frame-store
  replays repeat it; input-log timeline replays schedule it per marked record.
  **`card_status`** (new): each card's present / out / terminator / eject ticks /
  checksum, pending and applied re-seats. MCP: `pcsx2_card`.
- **`AgentDebugExact.bin` version 3** carries every card's terminator and
  eject countdown; an exact load restores them (a card the load itself ejects
  keeps that eject). Older states load unchanged. Faithful: the terminator is
  a register of the powered card and an eject in progress is the card's
  physical state at the save; both belong to the machine snapshot.
- **Proof** (one game's save screen, from a state late in a chain): re-seat,
  then the save screen's inputs: the save was written to the card; an
  input-log replay with the re-seat re-scheduled was exact (hashes, ee_cycle,
  card bytes). A version-3 state saved mid-eject restored terminator NOT_READY
  and the countdown after a load.

## 0.4.0 (2026-11-17): canonical block shapes; checkpoints keep the pad hold

- **Restore-then-run now equals the straight run.** Upstream ends a new EE/IOP
  block at the first PC that already has compiled code, so after any cache
  clear (state load, checkpoint save or restore, `jit_reset`, frame-store
  keyframes) blocks came out longer, and the per-block cycle rounding, the
  event tests at block ends and the idle-loop fast-forward changed. Measured on
  0.3.0: a `checkpoint_save` or an EE `jit_reset` at tick 100 put ee_cycle 1
  off at tick 105, then CP0, the IOP registers and IOP RAM; a game event that a
  checkpoint search had produced at tick 686 happened at tick 688, with a
  different outcome, when the same inputs ran straight. The fork's block scans
  now skip that early stop (`AgentDebug::g_canonicalBlocks`), so a block's
  extent depends only on its start PC, the code and the armed stop probes.
  `hello.emulator.canonical_blocks` reports it.
- **Timing differs from earlier builds from the first block.** A recording made
  before 0.4.0 replays exactly only with upstream blocks:
  `LaunchConfig(upstream_blocks=True)`, `pcsx2_launch {upstream_blocks:true}`
  or `PCSX2_AGENTDBG_UPSTREAM_BLOCKS=1` (A/B only). States load as before.
- **`checkpoint_restore` restores the v1 pad hold** (and a `pad_press` in
  progress) that was in force at `checkpoint_save`, instead of leaving the last
  pad sent before the restore held; the reply's new `pad_hold` shows it.
  `state_load` is unchanged (a file carries the controller's pad, not the
  session's hold).
- **Proof** (`agent/tests/test_restore.py`, new): fresh instances from
  one fork state, a pad script with `step_ticks {hash:true}`; detours at three
  ticks (checkpoint + a different pad + restore; `state_save` + detour +
  `state_load`; `jit_reset`; a checkpoint detour whose client does not resend
  the pad; a mix under 10 `yes` processes) leave every later tick's stop, tick,
  ee_cycle, iop_cycle and hashes equal to the straight run. Also run from a
  second gameplay state under the Metal renderer and with MTVU on. A control
  instance with upstream blocks diverges at the first detour.
- The code cache holds a little more duplicated code (a block that starts
  inside another one now runs to the same end instead of linking to it).

## 0.3.0 (2026-11-16): `step_ticks`, the closed-loop tick in one request

- **New v2 command `step_ticks`** (MCP `pcsx2_step_ticks`, Python
  `Client.step_ticks`). One request on the caller's connection: refuses unless
  the VM is paused with no run active; sets the v1 pad hold exactly as
  `pad_set` does (optional; `{clear:true}` releases); runs N ticks (default 1)
  or any `run` `until`, with `run`'s stop semantics; then, still parked,
  returns the stop, `paused`, the hold and the pad the controller holds now,
  memory reads (`[[addr, len(, space)]...]`, hex or base64, 1 MiB) and
  optional region hashes (as `hash_regions`). Contract: [API.md](API.md),
  "step_ticks".
- **Proof** (`agent/tests/test_step.py`, new): 600 ticks of a pad
  script in gameplay from a fork state; 3 runs idle and 3 under 10 `yes`
  processes, plus `pad_set` + `run` idle and under load: all 8 runs identical in
  every per-tick stop, ee_cycle, iop_cycle and region hash.
- **Speed** (gameplay in one game, loaded host): 83.4 ticks/s in one round
  trip against 74.9 for the earlier six-round-trip pattern; bare `run` 84.4
  ([PERFORMANCE.md](PERFORMANCE.md)).
- Refactors with unchanged behaviour: `run`'s `until` parsing and run start are
  shared with `step_ticks`; `hash_regions`' hashing is a shared helper; v1
  `pad_set`'s hold change is a shared helper (its reply bytes are unchanged:
  v1 smoke 70/70).
- `test_bios.py` +15 checks (97), `test_mcp.py` +1 (22).
- Build note: a compiler update invalidates the precompiled headers; delete
  them and rebuild ([BUILD.md](BUILD.md)).

## Session ownership (2026-10-10; Python side only)

- **Never stop what you did not start.** New `pcsx2dbg/sessions.py`. Every
  launcher `Session` writes an owner record (creating PID and start time,
  parent PID, caller label, token hash, emulator PIDs and ports) to
  `<scratch base>/<session id>.session.json`, with a pointer in a sessions
  registry folder in the temp dir (its location can be overridden;
  [SAFETY.md](SAFETY.md)).
  The run lock carries `owner.json`, and only its holder removes it.
  `close()`/`shutdown()` refuse in any process but the creator (a forked
  child). `Instance.shutdown()` sends `shutdown` only to a DebugServer
  reporting the recorded PID and signals only that PID while its start time
  matches. `launch()` also checks that the new port is served by the new PID.
  CLI `python3 -m pcsx2dbg.sessions list | lock | reap [--locks] | stop <id>
  [--token]`; an MCP tool that lists and reaps sessions
  ([MCP_TOOLS.md](MCP_TOOLS.md)); `pcsx2_raw` refuses `shutdown` on an
  instance the bridge did not launch. Session ids gain a random suffix (two
  sessions of one process in the same second).
- `v1_smoke.py` signals only its own emulator (found by its scratch data
  path). Before this, its cleanup terminated every process of the binary,
  including other sessions' emulators.
- Test: `agent/tests/test_sessions.py` (no emulator; 35/35).

## 0.2.2 (2026-10-09): presentation off, shutdown

- **Presentation off no longer leaks GPU work.** The host device submits a
  frame's GPU work when it presents. With presentation off (the launcher
  default) nothing was ever submitted: the footprint grew about 1 MB per vsync
  (3.6 GB after 3,000 vsyncs) until the Metal driver aborted the GS thread
  (about 27,000 vsyncs; seen in long free runs and in a long in-game movie).
  Closed loops hid it, because every pause presents one frame. Now the frame's
  work is submitted every 4 vsyncs; the footprint stays flat (765 MB over
  36,000 BIOS vsyncs). Emulation is unaffected.
- **`shutdown` ends the emulator in about 0.5 s.** It used to exit through
  the host's UI queue: every stop of the run engine queues two UI updates,
  which fell minutes behind in closed loops, so the exit came after the
  launcher's 20 s wait and the launcher killed the emulator every time (a kill
  during the VM's shutdown could also abort it). The exit could also wait on a
  hidden memory-card question. Now the VM is shut down on the emulator's own
  thread, superseded UI updates of hidden instances are skipped, and the lease
  uses the same path. Last resort: the emulator ends itself 10 s after its VM
  has shut down.
- Launcher: `Instance.shutdown()` reports `exit_s`. An `-elf` override is
  passed by its real path (on macOS the temp dir lies under a symbolic link,
  and the emulator accepts only the real path).
- Tests: on a second `test_bios.py` instance without the frame limiter, the
  footprint over 3,000 vsyncs with presentation off and the shutdown time
  after 1,500 stops; `test_bios.py` and `test_game.py` check that every
  shutdown ends within 5 s. The shutdown check fails on a control build
  without the fix (20 s, killed). Suites: 70/70, 82/82, 21/21, 38/38.
- Speed and determinism unchanged (`test_game.py` on one game: free run 282
  vsyncs/s against 271, closed loop 174 ticks/s against 165; the divergence
  frames, functions hit and audio identical to the previous build).

## Metal build (2026-10-09; emulator source unchanged)

- The default build configuration is `-DPCSX2_AGENT_SKIP_METAL_SHADERS=OFF`:
  the Metal shader libraries are built (this needs the Xcode Metal Toolchain),
  Metal is the host presentation device as in upstream, and renderer 17
  (Metal) is available. The option stays for a Mac without the toolchain: ON
  skips the shader libraries and presents through Vulkan (MoltenVK).
- Renderer lists in the bridge's `pcsx2_launch` schema and `LaunchConfig`
  name 17 Metal.
- Suites on the Metal build: v1 smoke 70/70, `test_bios.py` 78/78,
  `test_mcp.py` 21/21, `test_game.py` 37/37; renderers 17 and 13 start hidden
  on scratch data, with the BIOS alone and with a disc.

## Docs and bridge (2026-10-09, after 0.2.1; emulator unchanged)

- One entry-point page for the fork (today `agent/README.md`): build, launch
  options, every MCP tool with an example, byte layouts, performance, tests,
  limits and recipes. Upstream's `AGENTS.md` points at it.
- Bridge: resource `pcsx2://docs/overview` and `pcsx2_help {topic:"overview"}`
  serve it; `pcsx2_help` accepts known topics only (it no longer opens
  arbitrary paths) and reports `truncated`, `chars`, `path` and `resource` for
  pages longer than its 24 KiB inline limit; resource names are file names.
  `test_mcp.py`: 21/21 after the change.

## 0.2.1 (2026-10-09): review fixes

- **Pad input across state loads.** The controller input is not part of an
  upstream save state, so after a load the game read the pre-load pad until the
  next vsync: `restore_frame` failed verification when the pad left over from an
  earlier action differed from the keyframe's (e.g. restore to frame 53 inside a
  press, then to 89 from keyframe 60: mismatch at 61), and two runs with the
  same input after a load could differ from frame 0. Now `AgentDebugExact.bin`
  version 2 carries the pad input of every DualShock 2 slot and exact loads
  restore it (`state_load`, `checkpoint_restore`, `restore_frame`), and
  `restore_frame` also applies the keyframe frame's recorded input
  (`keyframe_input_applied`). Version-1 entries still load.
  [DETERMINISM.md](DETERMINISM.md), cause 4.
- `input_status` reports `pad`: the pad the game reads now (`port` optional).
- `probe_add` lists count/log probes on branch delay slots (`delay_slot_pcs`,
  `warning`): inline probes are not emitted there and never fire. `table_add`
  warns for a delay-slot trigger PC.
- Write-root guard: a path whose final component is an existing symbolic link
  (dangling or not) is refused.
- The `help` reply and the capabilities comment point at `agent/docs/API.md`
  (there is no PROTOCOL_V2.md).
- Build: macdeployqt's own signing step can leave the app unsigned; the app is
  re-signed ad hoc afterwards.
- Tests: `test_bios.py` 78 checks (+ link refusal, delay-slot warning),
  `test_game.py` 37 checks (+ pad across loads: restores inside and after
  presses, state/checkpoint pad, pad before a load irrelevant). A control build
  with the pad restore disabled fails 4 of the 5 new game checks.

## 0.2.0 (2026-10-09): AgentDebug engine, protocol v2, new bridge

- DebugServer: v1 kept byte-compatible; new v2 commands ([API.md](API.md)).
  `version` reports server_version 0.2.0; `hello` reports protocol 2.
- Run control without round trips: `run {until: vsyncs | ticks | pc+hits}`,
  `halt`, `run_wait`, `set_tick_pc`; probes (inline count/log with no observer
  effect, block stop probes), hash-indexed, armed by targeted invalidation;
  `jit_reset`.
- Frame store pxfs/1: per-vsync XXH3 page hashes, XOR+zstd dirty pages, raw
  keyframes, save-state keyframes, field stream, input log, hash-only mode,
  `restore_frame` with per-frame verification; `hash_regions`.
- Watch tables (+ columnar export), logging memwatches, emulated-time audio
  tap, GS field/VRAM reads, GS dumps, bulk memory read/write/search/hash with
  blobs, symbols (nocash, splat, csv; conditional sets), `display {present}`.
- States by path (synchronous), in-memory checkpoints; exact save states
  (SPU2 decode state entry, exact scheduling restore, code-cache
  canonicalisation).
- Instance options: `-agentdbg-port/-root/-lease/-nopresent` (and environment
  variables); write-root guard; lease.
- New Python package `pcsx2dbg` (client, launcher, pxfs/table/audio readers,
  a symbol-list converter) and MCP bridge `pcsx2_agent_mcp.py` (55 tools, docs
  as resources); tests `test_bios.py` (75 checks), `test_game.py` (32 checks),
  `test_mcp.py` (21 checks). What is left: [ROADMAP.md](ROADMAP.md).

## 0.1.0 (2026-10-09): the v1 DebugServer on PCSX2 v2.9.114

- The v1 DebugServer (PCSX2-MCP commit `fe9056c`, written against PCSX2
  v2.6.3) ported to PCSX2 v2.9.114, every v1 command and reply byte-compatible;
  new `version` and `capabilities`; every mutation runs on the CPU thread.
