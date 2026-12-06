# DebugServer API (protocol v2 commands)

Reference for calling the emulator's DebugServer directly: every AgentDebug
(v2) command, its parameters and its reply. The older v1 commands, which share
the same connection, are in [PROTOCOL_V1.md](PROTOCOL_V1.md). File layouts are
in [FORMATS.md](FORMATS.md), exactness rules in [DETERMINISM.md](DETERMINISM.md).

The MCP tools that wrap these commands are listed in
[MCP_TOOLS.md](MCP_TOOLS.md) (generated from the bridge's tool table:
`python3 agent/mcp-server/pcsx2_agent_mcp.py --dump-tools-md`). The Python
client is `pcsx2dbg.client.Client` (`call(cmd, **params)`,
`call_blob(cmd, **params)`).

Every address in an example on this page is a placeholder (`0x00100000` for a
tick PC, `0x00200000` and up for data). The emulator knows nothing about any
game; a project keeps its own addresses in a profile ([PROFILES.md](PROFILES.md)).

## Transport

- TCP `127.0.0.1:<port>` (default 21512; per instance: `-agentdbg-port N` or
  `PCSX2_MCP_PORT`). `PCSX2_NO_MCP=1` disables the server.
- One JSON object per line; one reply line per request, in order. Pipelining is
  fine. Each connection has its own server thread; a long `run` blocks only its
  own connection: `state`, memory reads and `halt` sent on a second connection
  are answered while the first waits for its run (measured on a BIOS run of
  4,000 vsyncs: 455,220 `state` replies during one blocking `run`, the slowest
  after 10 ms; held by `test_exactness.py`). In Python a `Client` is one
  connection and sends one request at a time, and `Instance.client()` returns
  the same `Client` every time: a thread that shares it waits for the other
  thread's `run`. For a second connection use `Instance.new_client()` (0.11.0)
  or `Client(port)`. Otherwise start the run with `async` and wait with
  `run_wait`.
- **v1 commands** keep their flat parser and their exact reply bytes
  ([PROTOCOL_V1.md](PROTOCOL_V1.md)).
- **v2 commands** (everything below) parse full JSON: nested arrays/objects,
  plus bare hex numbers (`0x200010`, which is not valid JSON). Address
  parameters accept numbers, `"0x..."` strings, decimal strings, or loaded
  symbol names (`"name"`, `"name+0x10"`).
- **Blobs:** a reply that contains `"blob": N` is followed on the socket by
  exactly N raw bytes (only when you asked for `as:"blob"` / `format:"blob"`).
- Replies: `{"ok":true,...}` or `{"ok":false,"error":"..."}`.
- **Threading:** state-changing commands run on the emulator's CPU thread: at
  once while the VM is paused, at the next vsync while it runs. Commands that
  must happen at a clean point (state save/load, checkpoints, keyframes) run at
  the next *Execute boundary* (the end of the vsync's event processing). Arm
  many probes or breakpoints while paused.
- Quick test: `printf '{"cmd":"hello"}\n' | nc 127.0.0.1 21512`.
- **A client that stops waiting** closes its connection; the command it sent
  still runs to its end, and its reply is dropped with the connection (since
  0.7.0 without `SIGPIPE`: before, a reply sent in several pieces to a closed
  connection, such as a large blob, could end the emulator). Never reuse a
  connection on which a reply is outstanding: replies carry no request id,
  so the late one would be read as the answer to the next request. The
  Python client does this for you (below).

### No reply: busy or gone

The Python client raises one of two errors when a request gets no reply, and
the MCP bridge returns the same information as the tool's error text (a JSON
object). Both carry `error`, `message`, `cmd` (the request in one line,
without payloads) and `next` (what to do).

| Error | Raised when | Extra keys |
|---|---|---|
| `EmulatorBusy` (a `TimeoutError`), `error: "busy"` | no reply within the client's timeout, and the process is alive or its DebugServer answers on a second connection | `waited_s`, `responding` (the server answered `heartbeat`), `advancing` (the vsync counter moved in 0.25 s), `state` (a subset of the `state` reply), for run commands `run_in_progress` and `run_seq`, `process` {pid, alive} |
| `EmulatorGone` (a `ConnectionError`), `error: "gone"` | nothing listens on the port and the process is not known to be alive | `process` {`pid`, `alive`, `exit` ({code} or {signal} where the launcher started the executable itself; on macOS {unknown}, because LaunchServices reports no status), `cause` (the lease ran out; a shutdown command; a crash report; a signal), `crash_reports`, `log`, `log_tail`} when a launcher instance is behind the client; through the bridge also `bridge` {removed_instances, run_lock_released} |

After a busy error from `run`, `step_ticks` or `restore_frame` the run goes on
inside the emulator: `run_wait {run_seq, timeout_s}` returns its stop and
`halt` ends it at the next vsync boundary. After a busy error from any other
command, check its effect before repeating it. The client's default timeout
is 600 s per request (`Client(timeout=...)`, or `timeout=` per call); the
bridge waits `timeout_s` plus 30 s (`PCSX2_AGENT_REPLY_SLACK_S`) for tools
that run the emulator. A request interrupted in any other way (a signal, a
reply that is not JSON) also closes the connection.

### Instance options

Each has a command-line flag and an environment variable. Prefer the
variables (the launcher does): the Qt host shows a modal error box for a flag
it does not know, and ignores an unknown variable.

| Variable | Flag | Meaning |
|---|---|---|
| `PCSX2_MCP_PORT=N` | `-agentdbg-port N` | DebugServer TCP port (default 21512) |
| `PCSX2_AGENTDBG_ROOT=DIR` | `-agentdbg-root DIR` | the only folder file writes may go to; without it every write is refused |
| `PCSX2_AGENTDBG_LEASE=S` | `-agentdbg-lease S` | exit after S seconds without a request |
| `PCSX2_AGENTDBG_NOPRESENT=1` | `-agentdbg-nopresent` | skip copying frames to the window. The GPU work of each frame is still submitted, every 4 vsyncs, so memory stays flat over any run length. No effect on emulation |
| `PCSX2_AGENTDBG_UPSTREAM_BLOCKS=1` | | A/B only: upstream block shapes instead of canonical ones ([DETERMINISM.md](DETERMINISM.md)) |
| `PCSX2_AGENTDBG_SPLIT_PROBE_BLOCKS=1` | | the 0.4.0 to 0.7.x timing: an armed stop probe (the tick PC) splits the block at its PC. For replaying recordings made by those versions; `jit_reset {probe_blocks}` switches at run time |
| `PCSX2_NO_MCP=1` | | no DebugServer at all |

Paths given to commands that write a file are relative to the write root (or
absolute paths inside it). A path whose final component is an existing
symbolic link is refused.

PINE (upstream's own IPC, unchanged): `[EmuCore] EnablePINE` and `PINESlot` in
the ini. On macOS the socket is `$TMPDIR/pcsx2.sock` for slot 28011, else
`$TMPDIR/pcsx2.sock.<slot>`; on Linux the folder is `$XDG_RUNTIME_DIR` (or
`/tmp`); on Windows PINE listens on TCP port `<slot>`.

## Discovery and instance

| Command | Params | Reply |
|---|---|---|
| `hello` | | `server` (`"pcsx2-agentdebug"`), `server_version` (see "Versions"), `protocol` (2), `emulator` {tag, rev, hash, arch, ee, iop (recompiler/interpreter), mtvu, canonical_blocks, `probe_blocks` (`whole` \| `split`) and `timing_model` (1, 2 or 3; 0.8.0, [DETERMINISM.md](DETERMINISM.md)), renderer, `save_version` (the build's save-state version as a hex string, `"0x9a5d0000"`: a state loads only where it is equal; before 0.6.0 this was the number 0), `pcsx2_version` (`"2.9.217"`), `base` {tag, commit}: the upstream release the build derives from}, `game` (below), `instance` {pid, port, root, lease_s, present, pine_enabled, pine_slot, datapath}, `vm`, `commands` [...], `limits` {mem_read_max 64 MiB, hex_reply_max 1 MiB, probes_max 65536, memwatch_max 16, tables_max 32} |
| `capabilities` (fork addition to v1) | | the v1 fields + `fork_commands` (all v2 names) + `features` {ee_breakpoints, probes, frame_store, audio_tap, ...}; see [PROTOCOL_V1.md](PROTOCOL_V1.md) |
| `heartbeat` | | `lease_s`, `vsync` (refreshes the lease; every request does) |
| `shutdown` | | `note`: "exit requested" (or "exit already requested"). About 0.1 s later the VM shuts down (memory cards, captures and open files are closed), then the emulator exits; about 0.5 s in all, also after thousands of stops. Never asks a question, never shows a window. Last resort: the emulator ends itself 10 s after the VM has shut down |
| `state` | | `vm`, `paused`, `pc`, `iop_pc`, `ee_cycle`, `iop_cycle` (64-bit), `vsync` (agent counter: +1 at every vsync start), `tick`, `tick_pc`, `run_seq` and `last_stop_seq` (0.7.0: the last run started and the last stop recorded; a run is in progress while the VM is not paused and `run_seq` is the larger, and `run_wait {run_seq}` waits for it), `capture_active`, `capture_frame`, `external_mutations`, `writer_pending_bytes`, `writer_blocked_us` |
| `activity` (0.11.0) | | what the emulated devices are in the middle of, read from the emulator's own device state (no handler runs, nothing is written): `cdvd` {reading, waiting_dma, spinning, n_command, action, ready, status, sector, seek_to_sector, sectors_left, sectors_buffered}, `ipu` {busy, command_busy, input_fifo, output_fifo, to_ipu_dma, from_ipu_dma}, `dma` {ee_started: bit n = EE channel n has its start bit set; iop_busy: bit n = IOP channel n is busy (3 = CDVD, 4 and 7 = SPU2, 9 and 10 = SIF, 11 and 12 = SIO2)}, `memcard` {busy: upstream's write guard, true for 300 vsyncs after a card write; upstream's state load refuses while it is set (by reading the code, not measured); cards [{port, slot, command, sector, transfer_addr}]}, `spu2` {voices_on: [core 0, core 1]: voices whose envelope is not stopped}, `events` {ee_pending, iop_pending: one bit per scheduled event}, with `paused`, `vsync`, `ee_cycle`, `iop_cycle`. On a paused VM the values belong to the stop; on a running one they are a sample. Use it to find the instants at which a save state has the most to carry ([EXACTNESS.md](EXACTNESS.md#awkward-moments-measured)) |
| `regions` | | named address ranges per space: [{name, space ee\|iop\|spu2\|gs, base, size, note}] (see "Memory") |
| `display` | `present` bool | `present`: copy frames to the hidden window or not (no effect on emulation) |
| `help_v2` | | command list |

**`hello.game`** (0.6.0) says what is running, so that a client can tell
before it applies a profile or loads a state whether they belong to this
program: `running` (a VM exists), `kind`, `has_disc` (`kind` is `disc`),
`serial`, `crc`, `current_crc`, `title`, `disc_version`, `disc_elf`.

| `kind` | `serial` | `crc` |
|---|---|---|
| `disc` | the disc's serial (`SLUS-00000`) | the CRC of the disc's boot executable, as PCSX2's game list and GameDB show it |
| `elf` (an ELF booted directly) | the ELF's file name | the ELF's CRC |
| `bios` (no disc) | the BIOS's own serial | 0 |
| `gsdump`, `none` (no VM yet) | the dump's, or empty | the dump's, or 0 |

`current_crc` is the executable running now; it differs from `crc` while the
BIOS still runs before the game's executable starts. CRCs are hex strings. A
profile's `serial` and `crc` are compared with these values
([PROFILES.md](PROFILES.md#the-profile-is-checked-against-the-running-game)).

### Versions

The engine (`hello.server_version`, v1 `version`), the Python package
(`pcsx2dbg.__version__`) and the MCP server (`serverInfo.version`) share one
version number, MAJOR.MINOR.PATCH. It is written in one place,
`agent/python/pcsx2dbg/_version.py`; the emulator build reads that file, so a
tree always builds a matching set. [CHANGELOG.md](CHANGELOG.md) lists what each
number changed.

| Engine against client | Supported | What to expect |
|---|---|---|
| same MAJOR.MINOR | yes: the tested pair | everything in these docs |
| engine newer, same MAJOR | yes | the engine only adds commands and reply keys within a MAJOR; the client does not know the newer ones |
| engine older, at least `MIN_ENGINE` (0.5) | yes, reduced | commands added since answer `Unknown command`, newer reply keys are absent (`hello.game`, `emulator.save_version` as a string, `input_timeline {ports}`); the client treats a missing key as "unknown" |
| engine older than `MIN_ENGINE`, or another MAJOR | no | rebuild the emulator from the client's tree |

Within a MAJOR, v2 commands and reply keys are only added; a key's meaning or
type changes only with a line in the changelog (0.6.0 changed
`hello.emulator.save_version`). Protocol v1 never changes
([PROTOCOL_V1.md](PROTOCOL_V1.md)). File formats carry their own version
([FORMATS.md](FORMATS.md)). `Client.versions()` returns `{client, engine, same,
compatible, note}` for the connected engine; `pcsx2_launch` and `pcsx2_attach`
include it as `versions`, and refuse a pair that is not supported unless
`allow_incompatible_engine` is given. A state file is tied to
`emulator.save_version`, not to this number: `pcsx2dbg.states.state_info(path)`
(MCP `pcsx2_state {action:"info"}`) reads a file's version without loading it,
and (0.9.0) the game it belongs to: `game` {`crc` of the executable that ran,
`elf` (its name on the disc), `serial` (the one that name spells),
`elf_executed`, `bios`}. `states.same_game(info, hello)` compares that with
what an instance runs; the MCP tool `pcsx2_state {action:"load"}` refuses a
state of another game before it reaches the engine (`allow_other_game`
overrides), because the engine's `state_load` loads it without complaint.

The agent `vsync` counter counts from the emulator's start. It is not part of a
save state and is not rewound by a load.

## Run control

| Command | Params | Reply |
|---|---|---|
| `run` | `until` {`vsyncs`:N} \| {`ticks`:N} \| {`pc`:ADDR, `hits`:N, `cpu`}; `timeout_s` (120); `halt_on_timeout` (true); `async` | `run_seq`, `stop` {reason vsync\|tick\|pc\|probe\|memwatch\|breakpoint\|pause\|timeout, cpu, pc, symbol?, symbol_offset?, vsync, tick, ee_cycle, iop_cycle, exact, run_seq}, `elapsed_s`, `vsyncs_run`, `ticks_run`, `vsyncs_per_s`. With `async`, only `run_seq`. |
| `step_ticks` | `ticks` (1) or `until` (as `run`); `pad` {buttons, lx, ly, rx, ry, port} \| {clear:true}, or `pads` {"0": {buttons, lx, ly, rx, ry} \| {clear:true}, "1": ...} for several pad slots at once (0.11.0); `reads` [[addr, len(, space)], ...]; `read_format` hex\|base64; `hash` true\|[regions]; `timeout_s` (120); `halt_on_timeout` (true) | `run_seq`, `stop`, `elapsed_s`, `vsyncs_run`, `ticks_run`, `vsyncs_per_s`, `paused`, `pad` {holding, port, buttons?, lx?.., owned_by_timeline, now}, `pads` [{port, holding, buttons?, .., now}] (0.11.0: every slot with a hold, when `pads` was given or a slot has a hold of its own), `reads` + `read_format` + `reads_all_mapped`, `hashes` + `root_hash`. One closed-loop step in one request: see "step_ticks" below. |
| `run_wait` | `run_seq`, `timeout_s` | `stopped`, `stop`, `waited_s` |
| `halt` | | `stop` (reason `halt`, or `already_paused`) at the next vsync boundary |
| `set_tick_pc` | `pc` (0 clears), `cpu`, `reset` (true) | `tick_pc`, `tick` |
| `probe_add` | `pc` \| `pcs` [..] \| `names` [..] (at most 65536 per call), `cpu`, `action` count (default)\|log\|stop, `path` (call trace, required for the first `log` probe), `label` | `ids`, `newly_armed`, `arm_ms`, `calltrace`, `delay_slot_pcs`? + `delay_slot_count`? + `warning`? (count/log probes on branch delay slots, see below) |
| `probe_remove` | `id` \| `ids` \| `all` | `removed` |
| `probe_list` | `hit_only`, `symbols` (true), `path` (write the list there instead) | `count`, `tick_pc`, `tick`, `probes` [{id, cpu, pc, symbol?, action, kind inline\|block, label?, hits, first_vsync, first_tick, last_vsync, code_changed}] |
| `probe_reset` | | zeroes hit counts |
| `jit_reset` | `cpu` ee\|iop\|all (default all); `probe_blocks` whole\|split (0.8.0) | drops compiled code (as a state load does); timing-neutral with canonical blocks. With `probe_blocks` it also selects how stop probes are compiled from here on (both caches are dropped). Reply (0.8.0): `probe_blocks`, `timing_model`, `changed`. An engine before 0.8.0 ignores the parameter and replies without those keys |

**The tick.** A tick is one pass of the tick PC, an address the caller picks
with `set_tick_pc`, normally the top of the game's main loop (one tick per game
frame). `run {until:{ticks:N}}`, `step_ticks`, tick-indexed input timelines and
tick-triggered tables all count it. It is a block probe, so stops there are
exact.

Probe kinds: **inline** (count, log, table triggers) = a call in place, no block
split, no observer effect; **block** (stop, tick, run-until) = the PC starts a
block, so a halt there is exact. Since 0.8.0 that block keeps its extent
(whole probe blocks): at a PC every path reaches by a branch, arming a block
probe changes no timing either; at a PC a path runs through, that path's block
ends there ([DETERMINISM.md](DETERMINISM.md)). `code_changed` reports whether the 64 bytes
at the PC changed since arming (code loaded at run time over the same
addresses).

**Delay slots:** the recompilers compile a branch delay slot together with its
branch and emit inline probes only for instructions that are not delay slots,
so a `count`/`log` probe (or a table `trigger {pc}`) on a delay-slot PC **never
fires**. `probe_add` still arms it (the code at that address may change) but
lists such PCs in `delay_slot_pcs` with a `warning`; `table_add` returns a
`warning`. The check decodes the instruction before the PC as it is in memory
at arming time. Probe the branch PC (or the branch target) instead.

## step_ticks: one closed-loop step in one request

For drivers that play a game tick by tick (pad in, a few values out). It
replaces `pad_set` (often sent on a second connection) + `run {until:{ticks:1}}`
+ separate memory reads, which cost 4 to 6 round trips per tick and left the
caller to make sure the VM was paused when the pad was set.

Request (every field optional; the addresses are placeholders):

```json
{"cmd": "step_ticks", "ticks": 1,
 "pad": {"buttons": 16384, "lx": 127, "ly": 0, "rx": 127, "ry": 127, "port": 0},
 "reads": [[2097152, 4], ["0x00200004", 12], [4096, 16, "iop"], {"addr": "0x00200010", "len": 4, "space": "ee"}],
 "read_format": "base64", "hash": ["ee_ram"], "timeout_s": 60}
```

What happens, in order, as one transaction on the emulator's CPU thread:

1. **Refusals** (`ok:false`, nothing changes, nothing runs): the VM is not
   paused (`"the VM is running: step_ticks needs a paused VM (halt first)"`);
   a run is still active (an `async` run: `run_wait` or `halt` first); `pad`
   or `pads` given while an input timeline or a frame-store replay owns the
   pad; `pad` and `pads` together; bad
   arguments (`ticks` 0, `len` 0 or over 1 MiB, more than 1 MiB of reads in
   all, an unknown region, a pad value out of range, no tick PC set).
2. **Pad.** `pad` absent or null keeps the current hold. An object sets the
   v1 hold exactly as `pad_set` does (same fields: `buttons` is the libpad mask
   with 1 = pressed, 0x0001 SELECT ... 0x8000 SQUARE; sticks 0x00..0xFF, 0x7F
   neutral; missing fields take those defaults; `port` 0..7, default 0).
   `{clear: true}` is `pad_set {clear: true}`: one release frame (all up,
   sticks neutral), then the host owns the pad again. Like `pad_set`, the hold
   reaches the controller at the **first vsync start inside the step** and at
   every vsync after it until changed: exactly when a `pad_set` sent while the
   VM was paused would reach it, and where a real controller's state is
   sampled. So a script played through `step_ticks` is byte-identical to the
   same script played as `pad_set` (while paused) + `run`.

   **Several slots (0.11.0).** `pads` sets a hold on each slot it names, all
   at the same vsync start: `{"0": {"buttons": 16384, "lx": 0}, "1":
   {"buttons": 16, "ry": 255}}` (the per-slot states an input timeline's
   `ports` and the input log's every-slot file carry; missing fields take the
   defaults above). `{"1": {"clear": true}}` releases that slot with one
   neutral frame; slots that are not named keep their hold. The slot the v1
   hold is on (the `port` of the last `pad_set` or `pad`, while it holds) stays
   the v1 hold, so `pad_set`, `pad` and `pads` agree about it; every other slot
   gets a hold of its own. A later `pad_set` on a slot takes that slot over,
   and a `pad_press` owns it while the press lasts. `checkpoint_save` and
   `checkpoint_restore` carry all of them. The input log records these holds
   as source `v1`. `pad_set` and `pad_press` themselves still take one slot.
3. **Run** with `run`'s stop semantics: `ticks` N (default 1) stops at the Nth
   hit of the tick PC (exact; set it with `set_tick_pc`), or `until` takes any
   `run` condition (`{vsyncs}`, `{pc, hits}`, `{ticks}`). A stop probe,
   breakpoint or memwatch armed by the caller ends the step early (its
   `reason`). On `timeout_s` the VM is halted at the next vsync boundary
   (`reason: "timeout"`), or with `halt_on_timeout:false` left running
   (`"timeout_running"`, then no reads).
4. **At the stop**, with the VM parked: `reads` (each `[addr, len]`,
   `[addr, len, space]` or `{addr, len, space}`; space ee (default), iop or
   spu2; addresses as everywhere: numbers, `"0x..."`, symbol names), read from
   the backing arrays like `mem_read` (no MMIO handler runs); `hash` (true =
   the default regions, or a list of names) computed exactly as `hash_regions`;
   and the pad the game now reads on the hold's port.

Reply:

| Field | Meaning |
|---|---|
| `stop` | as `run`: reason (tick, vsync, pc, probe, memwatch, breakpoint, timeout), pc, symbol, vsync, tick, ee_cycle, iop_cycle, exact, run_seq |
| `ticks_run`, `vsyncs_run`, `elapsed_s`, `vsyncs_per_s` | as `run` |
| `paused` | true when the VM is parked at the stop (always, unless `timeout_running`) |
| `pad.holding`, `pad.port`, `pad.buttons`.. | the v1 hold after the request (buttons as `"0x0000XXXX"`) |
| `pad.owned_by_timeline` | an input timeline or replay owns the pad (the hold is then not applied) |
| `pad.now` | {buttons, lx, ly, rx, ry}: what the controller holds at the stop. After a step that crossed a vsync it equals the hold: the confirmation that the pad applied |
| `pads` (0.11.0) | one object per slot with a hold, {port, holding, buttons.., now}: present when the request gave `pads` or a slot has a hold of its own |
| `reads`, `read_format`, `reads_all_mapped` | one string per read, in request order (hex, or base64 with `read_format: "base64"`); unmapped bytes read as 0 and clear `reads_all_mapped` |
| `hashes`, `root_hash` | {region: XXH3} and the root over the listed regions, both as `hash_regions` gives them |

Guarantees:

- One request on the caller's connection; replies stay in order with any
  other command on it. No second connection is needed for anything.
- Paused before, paused after: the pad, the run start and the refusal checks
  are one step on the CPU thread, so no host timing (load, scheduling, a slow
  client) can move the pad by a vsync.
- Measured on one machine (Apple M1 Pro, macOS, x86_64 build under Rosetta 2)
  with one commercial game, from a state saved by this fork, 600 ticks with a
  pad script (`agent/tests/test_step.py`): every per-tick ee_cycle, iop_cycle,
  vsync and region hash was identical across `step_ticks` runs idle and under
  artificial load, and identical to `pad_set` + `run` + `hash_regions`.
- Speed: one round trip per tick (see [PERFORMANCE.md](PERFORMANCE.md)).

Python: `Client.step_ticks(ticks=1, pad=None, reads=None, hash=None,
read_format="base64")` decodes the reads into `reply["data"]` (bytes). MCP:
`pcsx2_step_ticks`. The v1 command `step` (one instruction) is unrelated.

## States

| Command | Params | Reply |
|---|---|---|
| `state_save` | `path` (under the root), `compression` zstd1 (default)\|zstd3\|deflate\|store, `exact` (true) | `path`, `bytes`, `pc`, `vsync`, `tick`, `ee_cycle`, `iop_cycle`, `download_ms`, `zip_ms`, `save_version`. Synchronous; the file is complete when it returns. |
| `state_load` | `path` (anywhere), `tick` (set the tick counter) | `pc`, `vsync`, `tick`, cycles, `paused`, `load_ms`, `warning`? (the VM never booted the game's ELF). Refuses other save versions without touching the VM. A state saved by this fork restores the pad it was saved with. |
| `checkpoint_save` | `name` (default `"default"`), `exact` (true) | `bytes`, meta, `stall_ms`, `pack_ms` (in memory, max 16) |
| `checkpoint_restore` | `name` | meta, `restore_ms`, `pad_hold` {holding, port, buttons?, lx?, ly?, rx?, ry?}: the v1 hold in force at the save is restored with the state |
| `checkpoint_list` / `checkpoint_drop` | (`name`) | list / `dropped` |

States are saved to paths, never to the emulator's numbered slots. A save
state is tied to the emulator's save version (`save_version` in the reply):
states from other PCSX2 versions are refused. Load a game state into an
instance that booted with it (`-statefile`) or that already runs that game;
`state_load` returns a `warning` when the VM never booted the game's ELF
([DETERMINISM.md](DETERMINISM.md), "Pitfalls").

**Restore-then-run equals the straight run.** With canonical block shapes
(`hello.emulator.canonical_blocks`, the default since 0.4.0), a block's extent
depends only on its start PC, the code and the armed stop probes, never on what
was compiled before. So `checkpoint_restore`, `state_load`, `restore_frame` and
`jit_reset`, which all drop compiled code, do not move later timing: from the
restored point, the same pad per tick (and the same probes, renderer and MTVU
setting) gives the same stop, tick, ee_cycle, iop_cycle and region hashes as a
run that reached that point and went on without the restore. A search can try
candidates from a checkpoint and the straight take reproduces the one it kept.
Before 0.4.0 a cache clear shifted ee_cycle within a few ticks and could move a
game event by whole ticks. Runs on 0.4.0 and later time differently from runs
on older builds from the first block; replay a recording made before 0.4.0 in
an instance launched with upstream blocks (`PCSX2_AGENTDBG_UPSTREAM_BLOCKS=1`).
Evidence: [DETERMINISM.md](DETERMINISM.md), `agent/tests/test_restore.py`.

`exact:true` (default) clears the saving session's code caches right after the
save, exactly as a load of that state does, so the session and every later load
continue identically. States saved by this fork carry an extra entry
(`AgentDebugExact.bin`) that makes loads restore SPU2 voice decoding, event
scheduling, the controller input (entry version 2) and the memory cards' seat
(version 3) exactly. The pad is not part of an upstream save state: after
loading one (or a fork state whose entry is version 1) the game reads whatever
the pad held before the load until the next vsync.

## Input

| Command | Params | Reply |
|---|---|---|
| `input_timeline` | `entries` [[offset, buttons, lx, ly, rx, ry], ...] or [{at, buttons, lx...}] with `port` (pad slot, default 0), or `ports` {"0": [entries], "1": [entries]} \| [{port, entries}] for several pad slots at once (0.6.0); `mode` replace\|append\|clear, `index` vsync\|tick, `base` (number), `hold_last` (true), `end` | `entries` (all tracks), `index`, `base_vsync`, `base_tick`, `ports` [slots] |
| `input_log` | `on`, `path` | logs the pad state actually applied every vsync: `path` holds 32-byte records of one port, `path`.ports every pad slot ([FORMATS.md](FORMATS.md)). On: `path`, `ports_path`, `format` (2). Off: `records` |
| `input_status` | `port` (default: the timeline's first slot, else 0) | timeline/replay/log state, `pad` {port, buttons, lx, ly, rx, ry}: the pad the game reads now on that slot; `pads` [the same for every slot that holds a controller]; with a timeline `ports` [its slots] |

**Pad slots.** `port` is PCSX2's unified pad slot, 0..7: 0 and 1 are the
console's two controller ports, 2..4 are port 1's multitap slots B..D and 5..7
port 2's. A slot only takes input when it holds a DualShock 2 (`[Pad1]`,
`[Pad2]`, ... `Type` in the ini; the launcher's `pads: 2` sets two). A timeline
has one track per slot; all tracks share `index`, the base, `hold_last` and
`end`, and without `hold_last` the timeline ends one vsync after the last entry
of any track. `mode:"append"` adds entries to the track of `port` (a new track
when the timeline has none for it; without `port`, the first track). The v1
hold (`pad_set`, `pad_press`, `step_ticks {pad}`) drives one slot at a time;
`step_ticks {pads}` (0.11.0) holds several.

A timeline is a step function: entry `[o, ...]` holds from offset `o` until the
next entry. Offsets count vsyncs from the next vsync (index vsync) or ticks from
now (index tick; needs a tick PC). While a timeline or a frame-store replay
owns the pad, v1 `pad_set`/`pad_press` are accepted but not applied.

Every input source applies at a vsync start. Between a state load
(`state_load`, `checkpoint_restore`, `restore_frame`) and the next vsync the
game reads the pad the state was saved with (fork states) and, from that vsync
on, whatever owns the pad then (a timeline, a v1 hold still in force, a
replay). Set new input before you resume.

## Memory cards

| Command | Params | Reply |
|---|---|---|
| `card_reseat` | `port` (0..1; 0 = the console's slot 1), `slot` (0..3; 0 unless a multitap), `frames` (60, 1..3600), `at_vsync` (absolute) or `after_vsyncs` (1); or `cancel` (with port, slot) | `scheduled` {port, slot, at_vsync, frames, reinsert_vsync}, `now_vsync`, `pending`, `applied` (the last 64); with `cancel`: `cancelled` (count), `pending`, `applied` |
| `card_status` | | `vsync`, `cards` [{port, slot, enabled, present, out, eject_ticks, terminator, terminator_name, crc}], `pending`, `applied` |

`card_reseat` pulls a memory card and puts it back, reproducibly, the way a
player would.

- **Why it exists.** Upstream ejects a card on a state load only when the
  card's checksum differs from the one stored in the state, and for an
  unwritten card that checksum covers only 8 bytes at file offset 0x210, which
  are FF on every freshly created card. Upstream states also carry neither the
  card's terminator byte nor the AutoEject countdown. So a game that has cached
  what it knows about a card can keep answering "same card" across a chain of
  save states, whatever card file is mounted. A re-seat makes the game's next
  card check see a changed card.
- **What it does.** At the start of vsync `at_vsync` (an absolute agent vsync,
  `state.vsync`; default the next one), on the CPU thread, before that vsync's
  AutoEject countdown, the card goes out exactly as upstream's force eject
  does: for `frames` vsyncs, [at, at + frames), the slot answers as empty; from
  vsync at + frames it answers again with its terminator at NOT_READY (0x66),
  so the IOP's next card check re-authenticates it and the game sees a changed
  card. The card file is not reopened; nothing else changes.
- **Refused:** no card in that slot; `at_vsync` not after the current vsync;
  `frames` outside 1..3600; a window overlapping a pending re-seat of the same
  card. `{cancel: true, port, slot}` drops pending ones.
- **`card_status`:** per card `enabled`, `present`, `out`, `eject_ticks`,
  `terminator` (0x55 READY, 0x66 NOT_READY, any other value was set by the
  game through the IOP's card driver; `terminator_name` says which), `crc`
  (upstream's change checksum), plus the pending and applied re-seats.
- **Recorded, so a replay repeats it.** The input log record of vsync `at` is
  marked ([FORMATS.md](FORMATS.md), `inputs.bin`). Frame-store replays
  (`restore_frame`) re-apply a marked record at its vsync by themselves. An
  `input_timeline` replay of an input log does not: the driver calls
  `card_reseat {at_vsync: V, port, slot, frames}` for every marked record
  before `run`. Agent vsyncs count from the session's start and are not
  restored by loads, so the recording's V is the replay's V only when the
  replay starts the same way the recording did.
- **States carry the seat** (`AgentDebugExact.bin` version 3): every card's
  terminator and countdown, restored by an exact load (unless the load's own
  checksum test ejects the card; that eject stands). A state saved between a
  re-seat and the game's next card check therefore still shows the change in
  the next session. States from older builds load as before (READY, no eject).

## Frame store

| Command | Params | Reply |
|---|---|---|
| `capture_start` | `dir` (new or empty, under the root), `regions` default\|all\|[names], `keyframe_every` (60), `state_every` (= keyframe_every; 0 none), `contents` (true; false = hash-only), `fields` (false), `codec` xor (default)\|raw, `zstd_level` (1), `max_frames`, `max_bytes` (8 GiB), `min_free_gb` (2; the free-disk floor), `hash_threads` (4), `dry_run` (0.7.0: answer with the disk budget and start nothing) | `dir`, `regions`, `bytes_hashed_per_frame`, ..., `disk` (below). Frame 0 = the next vsync. With `dry_run`: `dry_run`, `would_start`, `refusal`?, `disk`. |
| `capture_status` | | `frames`, `bytes`, `bytes_per_frame`, `keyframes`, `states`, `fields`, `dirty_pages_per_frame`, stall stats, `stop_reason`, `error` |
| `capture_stop` | | `finish_s`, `manifest` (run.json: frames, bytes, stall_ms p50/p90/p99/max, states_list, ...) |
| `restore_frame` | `dir`, `frame`, `verify` (true), `timeout_s` | `keyframe`, `keyframe_state`, `keyframe_input_applied` (the pad was set to the keyframe frame's recorded input after the load), `replayed_frames`, `frames_verified`, `verified`, `first_mismatch_frame`?, `mismatch_regions`?, `stop`, `seconds`. Afterwards the pad holds frame `frame`'s recorded input. |
| `hash_regions` | `regions` [names], `pages` | `root_hash`, per-region hashes (or page vectors), `vsync`, `tick`, `ee_cycle` |

Capture regions (default set in bold): **ee_ram** 32 MiB, **ee_scratch**,
**ee_hw** (EE hardware register array), **gs_priv**, **vu0_code**,
**vu0_data**, vu1_code, vu1_data (VU1 under MTVU needs a sync: opt in),
**iop_ram**, **iop_hw**, **spu2_regs**, **spu2_ram**, **cpu_ee**, **cpu_iop**
(fixed register blocks, [FORMATS.md](FORMATS.md) section 6). Caps stop the
capture cleanly with `stop_reason`.

One capture at a time. `restore_frame` needs a store with state keyframes
(`state_every > 0`) and no active capture; it loads the latest state keyframe
at or before the frame, replays the recorded input and checks every replayed
frame's hashes. A store made with `contents: false` holds every page hash but
no page contents: a compact hash log that still finds divergence down to the
page. The on-disk layout is in [FORMATS.md](FORMATS.md) section 1.

### The disk budget of a capture (0.7.0)

`capture_start` checks the disk before it writes anything, and stops the
capture cleanly (`stop_reason: "min_free_disk"`) when free space on the volume
of the write root falls under the floor.

- **The floor** is `min_free_gb`, 2 GiB unless given (it was 20). The Python
  client and the MCP bridge send `PCSX2_AGENT_MIN_FREE_GB` when a request
  names none. Free space under the floor refuses the start.
- **A capture that names its length must fit.** With `max_frames` the engine
  estimates the capture and refuses the start unless free space covers the
  floor plus the estimate with a margin of one half (at most what `max_bytes`
  allows, plus the states). The error names the free space, the estimate, the
  number of frames that fit and the ways out.
- **A capture without `max_frames`** only needs free space above the floor. It
  runs until `max_bytes` (8 GiB), until the floor stops it, or until
  `capture_stop`.

The estimate uses planning figures, not a measurement of your scene: per
frame 32 KiB of changed pages (2 KiB hash-only) plus 48 KiB with `fields`;
per keyframe a tenth of the regions' size (3.6 MB for the default regions;
hash-only 8 bytes per page); per state keyframe 8 MiB. Static screens measure
well under these, busy scenes with sound nearer to them
([PERFORMANCE.md](PERFORMANCE.md)).

`disk` in the reply: `free_known`, `free_bytes`, `floor_bytes`,
`bytes_per_frame_estimate` (keyframes and states spread over their
intervals), `estimate_bytes` and `need_bytes` (0 without `max_frames`),
`room_frames` (how many frames fit above the floor, with the margin),
`bounded`. Ask first with `dry_run: true`.

## Watch tables

| Command | Params | Reply |
|---|---|---|
| `table_add` | `name`, `path`, `trigger` vsync\|tick\|{pc, cpu}, `every`, `spans` [{name, src ee\|iop\|spu2\|regs_ee\|regs_iop, addr, len}], `max_rows` | `id`, `path`, `schema` (path.json), `row_size`, `header_size`, `warning`? (trigger PC is a delay slot) |
| `table_remove` | `name` \| `all` | `removed`, `rows` (the file is complete when it returns) |
| `table_list` | | tables with row counts |

A table samples memory into fixed-size rows, one row per trigger. Limits: 32
tables; a span is 1..65536 bytes; a row is at most 1 MiB; for `regs_ee` /
`regs_iop`, `addr` is an offset 0..4095 into the fixed register block;
`trigger: "tick"` needs a tick PC. `pcsx2dbg.tables.Table.to_columns(out_dir)`
(MCP: `pcsx2_table {action: "columns"}`) rewrites a table as one raw file per
column plus `columns.json`.

## Memwatches

| Command | Params | Reply |
|---|---|---|
| `memwatch_add` | `start`, `end` (exclusive) \| `len`, `access` w\|r\|rw, `onchange`, `stop`, `path` (96-byte records), `description` | `id`, `start`, `end`, `access` (EE only, max 16) |
| `memwatch_remove` | `id` \| `all` | `removed` |
| `memwatch_list` | | `memwatches` [{id, start, end, access, stop, hits, logged}] |
| `memwatch_log` | `since` (seq), `max` (≤ 5000), `symbols` | `records` [{seq, watch, vsync, tick, ee_cycle, kind, pc, ra, pc_symbol?, addr, size, old, new, partial?, delay_slot?, frame?}], `next_since`, `total_logged` |

A memwatch logs every CPU access to a range (who reads or writes it) and keeps
running, or halts at the access with `stop: true`. `onchange: true` logs only
writes that change the value. Memwatches perturb timing while armed
([DETERMINISM.md](DETERMINISM.md)). A DMA transfer is not a CPU access: a
change that the frame store shows and no memwatch record explains was written
by DMA.

## Taps

| Command | Params | Reply |
|---|---|---|
| `audio_tap` | `action` start {path} \| stop \| status | start: `path`, `marks`; stop: `samples`, `seconds`, `vsync_marks`, `peak` |
| `gs_field` | `path`, `format` png (default)\|rgba\|blob, `circuit` | `circuit`, `width`, `height`, `psm`, `regs` {PMODE, SMODE1, SMODE2, DISPFB1, DISPLAY1, DISPFB2, DISPLAY2, BGCOLOR}, `rgba_xxh3`, `renderer`, `renderer_warning`? (0.11.0), `path` |
| `gs_vram` | `path` (else blob) | `bytes` (4 MiB), `xxh3`, `renderer`, `renderer_warning`? (0.11.0) |
| `gs_dump` | `path` (base, under the root), `frames` (1..3600) | `base`; `<base>.gs.zst` (upstream GS dump format: initial GS state + every GIF transfer and vsync) is complete after the frames have run, replayable headless with `pcsx2-gsrunner` |

The audio tap writes what the SPU2 mixed, sample for sample, in emulated time
(no host audio device, no time stretching); the `.marks` file gives the sample
index at every vsync. `gs_field` returns the picture of the display circuit at
the moment of the call. Only the software renderer (13) keeps rendered pixels
in GS memory, so `gs_field`, captured fields and `gs_vram` are exact only with
it; the hardware renderers start and run but do not give exact pixels here.
With any other renderer a GS read is also **not neutral**: it makes the
renderer download its render targets into GS local memory, and the GS entry
of a save state taken afterwards differs from the run that never read
(measured, [EXACTNESS.md](EXACTNESS.md), GS-03; CPU and memory records were
equal). Since 0.11.0 the replies of `gs_field`, `gs_vram`, `mem_read` and
`mem_hash` on space `gs`, and `capture_start` with `fields`, carry
`renderer_warning` (one sentence) whenever the active renderer is not the
software renderer; `config.reference.deviations` names `gs.renderer` as well.

## Memory

| Command | Params | Reply |
|---|---|---|
| `mem_read` | `space` ee\|iop\|spu2\|gs, `addr`, `len` (default 256, ≤ 64 MiB), `as` hex (≤ 1 MiB)\|blob\|file, `path` | `addr`, `len`, `all_mapped`, `xxh3`, `hex`/`blob`/`path` |
| `mem_write` | `space` (not gs), `addr`, `hex` (≤ 1 MiB) | `written`, `all_mapped` (counts as an external mutation) |
| `mem_search` | `space` (not gs), `start`, `end` (range ≤ 64 MiB), `pattern` hex \| `value`+`size` (1, 2, 4 or 8; default 4), `mask`, `align` (1), `max` (1000) | `total`, `hits`, `truncated` |
| `mem_hash` | `space`, `addr`, `len`, `page` | `xxh3`, `pages`? |

Reads use the backing arrays (RAM, scratchpad, hardware register arrays, GS
privileged registers, VU memory, BIOS ROM): no MMIO handler runs, nothing is
popped from a FIFO. kseg0/kseg1/uncached mirrors fold onto physical addresses.
Unmapped bytes read as 0 and clear `all_mapped`.

Address ranges, as `regions` reports them:

| Name | Space | Base | Size |
|---|---|---|---|
| `ee_ram` | ee | 0x00000000 | 32 MiB |
| `ee_scratch` | ee | 0x70000000 | 16 KiB |
| `ee_hw` | ee | 0x10000000 | 64 KiB (raw values, no handlers) |
| `vu0_code`, `vu0_data` | ee | 0x11000000, 0x11004000 | 4 KiB each |
| `vu1_code`, `vu1_data` | ee | 0x11008000, 0x1100C000 | 16 KiB each |
| `gs_priv` | ee | 0x12000000 | 8 KiB (GS privileged registers as the EE wrote them) |
| `bios` | ee | 0x1FC00000 | 4 MiB |
| `iop_ram` | iop | 0x00000000 | 2 MiB |
| `iop_hw` | iop | 0x1F800000 | 64 KiB |
| `spu2_regs` | iop | 0x1F900000 | 64 KiB (as last written) |
| `spu2_ram` | spu2 | 0x00000000 | 2 MiB |
| `gs_vram` | gs | 0x00000000 | 4 MiB (GS local memory; read on the GS thread, read-only) |

## Symbols

| Command | Params | Reply |
|---|---|---|
| `symbols_load` | `path`, `tag` (default: the path), `base`, `cpu`, `format` auto\|nocash\|splat\|csv, `when` {addr, value, size 1\|2\|4 (4)}, `debugger` (true: also into the emulator's symbol database; not for conditional sets) | `tag`, `format`, `count` |
| `symbols_unload` | `tag` (omit = all) | `removed` |
| `symbols_list` | | sets with `active` (conditional sets check their `when` word) |
| `resolve` | `name` and/or `addr`, `cpu` | `addr` / `name` + `offset` |

A symbol set is a list of names and addresses (file formats:
[FORMATS.md](FORMATS.md) section 7). A set with `when` is active only while the
word at `when.addr` equals `when.value`: use one set per module for code that
is loaded at run time over shared addresses. Loaded names work as address
parameters everywhere and appear as `symbol` in stops, probe lists and
memwatch records.

## Configuration provenance (0.10.0)

PCSX2 changes emulation per setting and per game (the game database's fixes,
clamp and rounding overrides). A capture is reproducible, and comparable with
one made on another machine, only when all of that is known.

| Command | Params | Result |
|---|---|---|
| `config` | `against` (a recorded `config` object, optional) | `config` {`fingerprint`, `keys` {name: value}, `reference` {`name`, `conforms`, `deviations` [{key, value, reference, why}]}}, `external_writes`; with `against`: `config_fingerprint`, `config_recorded`, `config_differing` [{key, recorded, now}], `config_warning`. Read-only; the keys are the effective configuration, after the game database was applied ([FORMATS.md](FORMATS.md#10-provenance-the-configuration-of-a-recording-0100)) |

`hello.emulator` carries `config_fingerprint` and `reference_config` (the
configuration in force is the reference configuration:
[EXACTNESS.md](EXACTNESS.md#the-reference-configuration)). Every recording
carries the full object: a frame store's `run.json`, `<state>.json` next to a
`state_save`, `<log>.json` next to an input log. `restore_frame` replies
`config_check`, `state_load` replies `config_fingerprint`, `config_recorded`
and, when the keys differ, `config_differing` and `config_warning` naming
them; `pcsx2dbg.inputs.replay()` returns `config` (the same check, from
`pcsx2dbg.provenance.check(client, provenance.recorded(path))`), and
`provenance.diff(a, b)` compares two recordings offline. A difference is a
warning, never a refusal: the tool cannot know whether a differing key matters
for the game at hand, so it names it.

## External mutations

`mem_write`, v1 `write_memory`/`write_register`/`set_pc`, `state_load`,
`checkpoint_restore` and `restore_frame` count as external mutations; an active
capture forces a keyframe (and a state keyframe when `state_every > 0`) at the
next vsync and flags the frame. `state.external_mutations`, `config` and every
provenance record (`external_writes`) give the count since the process
started, so a recording says whether the machine had been altered before it
began.

## Limits worth knowing

- **Backends.** Probes, the tick, memwatches and breakpoints are compiled into
  the x86 EE/IOP recompilers. The interpreters check breakpoints only in
  Debug/Devel builds and have no probes, so a build without the x86
  recompilers (any arm64 build of upstream PCSX2) cannot use them. Read
  `capabilities.features.ee_breakpoints` / `probes` before relying on them.
- **Halts are exact only at block starts.** A stop probe makes its PC one (and since 0.8.0 changes nothing else); pick
  loop tops and function entries for `until.pc`, stop probes and the tick PC,
  and arm the same ones in runs you compare.
- **Count/log probes never fire on a branch delay slot** (see "Run control").
- **Memwatches are EE-only**, at most 16, and slow the run while armed.
- **Ticks stop while the game does not pass its tick PC** (for example when it
  plays a movie inside one main-loop pass). Run through such a stretch by
  vsyncs.
- **v1 `status.cycles`** is the low 32 bits of the EE cycle counter. Use
  `state`.
- **While the VM runs, state-changing commands wait** up to one frame each,
  because they run on the CPU thread at the next vsync.
- **PINE does not reach hardware registers** on this base (they read as 0
  through PINE). Read `ee_hw` with `mem_read` instead.
- Not implemented: memory pokes at a PC inside a `step_ticks` step (use `run
  {until:{pc}}` + `mem_write` + `run`), IOP memwatches, probes in the
  interpreters. See [ROADMAP.md](ROADMAP.md).
