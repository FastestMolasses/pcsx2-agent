# Troubleshooting

Symptom, cause, fix. Error texts are quoted as the tools print them. Set-up
questions are answered in [SETUP.md](SETUP.md), build problems in
[BUILD.md](BUILD.md).

First checks for any problem:

```sh
python3 -m pcsx2dbg.sessions list     # who runs what; the run lock's holder (needs: pip install -e agent/python)
python3 agent/tests/test_offline.py   # the Python side works (needs no emulator, BIOS or game)
```

and the instance's own logs in the session's keep folder, next to the
instance root: `<instance>.log` (the emulator's log; the `log` path in the
launch reply; `emulator.log` in the tables below means this file) and
`<instance>.stderr.log` (the DebugServer's own lines: listening, bind
failures, why the emulator exited).

## Launching

| Symptom | Cause | Fix |
|---|---|---|
| `no BIOS folder: set PCSX2_AGENT_BIOS_DIR (or pass bios_dir) ...` | no BIOS folder was given; none is included | set `PCSX2_AGENT_BIOS_DIR` to a folder holding the BIOS dumped from your own console, or pass `bios_dir` ([SETUP.md](SETUP.md)) |
| `the BIOS folder ... does not exist or is empty` | the path is wrong or holds no files | fix the path; the folder is only read (the launcher copies it) |
| `no emulator: build it ... and set PCSX2_AGENT_APP ...` | no build output was found in this checkout and `PCSX2_AGENT_APP` is unset | build the emulator ([BUILD.md](BUILD.md)), or set `PCSX2_AGENT_APP` to the `.app` bundle or the executable |
| `no emulator binary at ...` | `PCSX2_AGENT_APP` / `app` points at something that is not the emulator | point it at the `.app` bundle (macOS) or the executable |
| `nothing to boot: give iso (a disc image) or bios_only=True` (MCP: `give iso (a disc image) or bios_only:true`) | neither a disc image nor BIOS-only was requested | pass `iso` (your own dump) or `bios_only` |
| `no disc image at ...` | the `iso` path does not exist | fix the path |
| `run lock held: <path> (another emulator run is active; holder: pid N 'label' (alive))` | another session is running emulators | wait, or ask the holder (`python3 -m pcsx2dbg.sessions lock`); never remove a live holder's lock |
| `run lock held: ... (DEAD)` | a crashed session left its lock | `python3 -m pcsx2dbg.sessions reap --locks` removes it when no recorded emulator is alive |
| `run lock held: ... holder: unknown (an old-style lock without owner.json)` | a lock directory made by something else | find out who made it; remove the empty directory yourself only when you are sure nothing runs |
| `scratch must be outside ~/Documents (macOS privacy prompt): ...` | macOS asks before an app may open files under `~/Documents`, and a hidden app blocks on that prompt | use a scratch base elsewhere (the default `<temp dir>/pcsx2-agent` is fine) |
| `scratch inside protected user data: ...` | the scratch base lies in a PCSX2 data folder or in `PCSX2_AGENT_PROTECTED` | choose another scratch base |
| `the ISO is under ~/Documents; pass clone_iso=True (clone into scratch)` | `clone_iso` was turned off for a disc image under `~/Documents` (macOS) | leave `clone_iso` on, or keep the image elsewhere |
| The DebugServer never listens (`DebugServer did not listen on N within 60 s`) and the emulator process sits idle, on macOS | the hidden app waits for the macOS permission prompt for a file under `~/Documents` that the emulator itself has to open. The launcher copies the BIOS folder, the base ini, a launch-time `statefile` or `elf` and (by default) the disc image into scratch, so those may live there; what it does not copy is a path you hand to the emulator later, for example a `state_load` of a file there | keep such files outside `~/Documents`, or copy them into the instance's scratch folder first; a build signed with a stable identity keeps a grant the human gave once across rebuilds ([BUILD.md](BUILD.md)) |
| `emulator exited before the DebugServer listened` | the emulator crashed or refused its arguments at start | read `emulator.log`; check that the build runs at all ([BUILD.md](BUILD.md)) |
| `emulator process not found after launch` (macOS) | LaunchServices did not start the app (damaged or unsigned bundle, Rosetta missing for an x86_64 build) | start the app once by hand to see the system's message; see [BUILD.md](BUILD.md) |
| `port N is served by pid X, not by our emulator ...` | another emulator already listens on that TCP port (an explicit `port`, or one started by hand) | omit `port` (the launcher takes the first free one from 21512), or stop the other emulator if it is yours |
| `[DebugServer] Failed to bind on port N` in `<instance>.stderr.log` | the port is in use | as above |
| `a hidden launch on Linux needs a virtual display ...` | no `PCSX2_AGENT_DISPLAY` | start a virtual X server (for example `Xvfb :99`) and set `PCSX2_AGENT_DISPLAY=:99`; the Linux path is unverified |
| `process checks on Windows need the psutil package` | Windows has no `ps` | `pip install psutil`; the Windows path is unverified |
| A dialog "Unknown parameter" | an emulator binary was given an `-agentdbg-*` flag it does not know | pass instance options as environment variables (the launcher does), or rebuild |
| `instance names: letters, digits, _ . - (max 40)` / `instance X exists` | a bad or repeated instance name | choose another `name` |

## Profiles and ticks

| Symptom | Cause | Fix |
|---|---|---|
| `no profile: give a path or set PCSX2_AGENT_PROFILE ...` | a profile was asked for but none was named | pass `profile` / `--profile`, or set `PCSX2_AGENT_PROFILE` ([PROFILES.md](PROFILES.md)) |
| `no profile loaded: pcsx2_profile {action:'load', path} ...` | `reads: "profile"`, `spans: "profile"` or `pcsx2_profile {action: "read"}` without a loaded profile | `pcsx2_profile {action: "load", path}` or `pcsx2_launch {profile}` |
| `schema must be "pcsx2-agent-profile/1"`, `tick.pc is required ...`, `memory.X: needs addr (and len)` | the profile file does not follow the schema | fix the file; `agent/profiles/example.json` is a template |
| `symbols` in the apply reply has `error: "no file ..."` | a symbol path in the profile does not exist (relative paths resolve against the profile's folder) | fix the path |
| `step_ticks` or a tick-indexed timeline refuses: no tick PC | the tick PC was never set | load a profile, or `pcsx2_tick {pc}` |
| `the VM is running: step_ticks needs a paused VM (halt first)` | `step_ticks` was called on a running VM | `pcsx2_halt`, or stop with a `pcsx2_run` first |
| Ticks stop advancing; `run {until:{ticks}}` ends with `reason: "timeout"` | the game is not in its main loop (still booting), runs a movie or a loader inside one main-loop pass, or the tick PC is wrong | `pcsx2_state_info` (is `tick` moving?); run by vsyncs through that stretch; check `tick.pc` with the procedure in [PROFILES.md](PROFILES.md) |
| The game's own pad word changes later than the pad you set | input applies at a vsync start and the game reads it later | expected; record the delay as `pad.latency_ticks` in the profile |
| `the profile ... is for another game: serial X (profile) is not Y (running)` (`ProfileMismatch`) | the profile's `serial` or `crc` names another disc than the one running; nothing was applied, and a `pcsx2_launch` shut its instance down again | use the running game's profile; fix the profile's `serial` / `crc` (copy `game.serial`, `game.crc` from the `pcsx2_launch` reply); for another pressing of the same program pass `allow_profile_mismatch: true` (Python `allow_mismatch=True`) ([PROFILES.md](PROFILES.md#the-profile-is-checked-against-the-running-game)) |
| The profile reply has `game.checked: false` | nothing could be compared: the profile names no `serial` and no `crc`, the BIOS runs without a disc, or the engine is older than 0.6.0 | add `serial` (and `crc`) to the profile; `game.why` says which case it is |

## Files and states

Before loading a state from elsewhere, ask what it is: `pcsx2_state {action: "info", path}` reads the file's
save-state version without loading it and says whether this build loads it.

| Symptom | Cause | Fix |
|---|---|---|
| `file writes are disabled: the emulator was started without a write root` | the emulator was started by hand without `PCSX2_AGENTDBG_ROOT` | launch through the bridge or the launcher, or set the variable |
| `path is outside the write root (...)`, `path escapes the write root through a link`, `path is an existing symbolic link` | an absolute path elsewhere, `..`, or a link | use paths relative to the instance root |
| `dir exists and is not empty` on `capture_start` | a capture never writes into an existing recording | choose a new `dir` |
| `slot-based saves are refused ...` | `pcsx2_state` was called with `slot` | save by `path` |
| `save state version 0x... is not loadable by this build (0x...)` | the state was saved by another PCSX2 version | regenerate the state with this build, or load it with a build of the base that saved it: states made before the move to PCSX2 v2.9.217 need branch `base/v2.9.114` ([UPSTREAM_SYNC.md](UPSTREAM_SYNC.md), "Bases so far") |
| `state_load` reply has `warning` | the VM never booted the game (halted in the BIOS) | launch with `statefile`, or let the game start before loading |
| A state load hangs on macOS | the state file is under `~/Documents` (only the launch-time `statefile` is copied into scratch) | copy the file outside `~/Documents` first |
| `restore_frame` replies `verified: false` | the store was captured with an external write that the replay cannot repeat, by a different build or different launch options, or the instance loaded the keyframe without having booted the game | check `first_mismatch_frame` and `mismatch_regions`; capture and restore in instances launched the same way |
| `stop the active capture before restoring a frame` | a capture is running | `pcsx2_capture {action: "stop"}` first |
| `reads over 4096 bytes need path` | an inline memory read is capped | pass `path`; the data is written under the root |
| A `RuntimeError` from the offline store reader (`pxfs`, `pcsx2_store`) that no zstd backend is available | the Python in use has no zstd | `pip install -e agent/python` (pulls `zstandard` on older Pythons), or use Python 3.14+ |
| `the relative path '...' needs an instance root to resolve against, and ...: give an absolute path` | a bridge-side file tool (`pcsx2_table` read / columns, `pcsx2_audio` analyze, `pcsx2_store`, `pcsx2_input` log_info / replay) got a relative path while no instance runs, or on an attached instance that reports no write root | give an absolute path; relative paths resolve against the instance root of a launched instance, or the root an attached one reports in `hello` |
| `not enough free disk space: X GiB free on the volume of the write root, and the capture's floor (min_free_gb) is Y GiB` | `capture_start` keeps a free-space floor (2 GiB unless given; 20 GiB before 0.7.0) so a capture cannot fill the disk | free space; or pass a lower `min_free_gb` for this capture; or set `PCSX2_AGENT_MIN_FREE_GB` for the Python client and the MCP bridge ([SETUP.md](SETUP.md)) |
| `not enough free disk space for this capture: ... N frames are estimated at ... About M frames fit` | the capture names `max_frames`, and its estimated size plus a margin does not fit above the floor | lower `max_frames` to what fits, raise `keyframe_every` / `state_every` (keyframes and states dominate), turn `fields` or `contents` off, or leave `max_frames` out to capture until the floor stops it; `capture_start {dry_run: true}` shows the numbers without starting ([API.md](API.md#the-disk-budget-of-a-capture-070)) |
| `pcsx2_symbols {action: "build"}` replies `loaded: null` with a `note` | no instance was running, so the set was written but not loaded | launch or attach, then `pcsx2_symbols {action: "load", path, tag}` (the note has the call) |
| `pcsx2_symbols` build replies a `warning: no symbol was read from ...`, or a source has `skipped_lines` | the source is in a format the converter does not read, or some of its lines are | formats go by suffix: `.sym` nocash, `.csv` with an address and a name column, anything else `name = 0xADDR;` lists; `first_skipped` has the line numbers |
| `versions.compatible: false`, or a `versions.note`, in the reply of `pcsx2_launch` / `pcsx2_attach` | the engine and the client come from different versions of the fork | rebuild the emulator from the tree the client comes from (or `pip install -e agent/python` from the engine's tree); the rule is in [API.md](API.md#versions) |
| `... records pad slots [0, 1]; this engine (0.5.0) replays one port only` | a two-controller input log is being replayed on an engine older than 0.6.0 | use a 0.6.0+ build; the log's 32-byte file still replays its one port on the old engine |
| A second controller's timeline or replay has no effect | the slot holds no controller: PCSX2's default is one DualShock 2, in port 1 | launch with `pads: 2` (`LaunchConfig.pads`), or set `[Pad2] Type = DualShock2` in the base ini; `pcsx2_input {action: "status"}` lists the slots that hold one in `pads` |

## Runs and exactness

| Symptom | Cause | Fix |
|---|---|---|
| `run` returns `reason: "timeout"` | the condition was never met (wrong PC, ticks not advancing, VM blocked) | `pcsx2_state_info`; use `until: {vsyncs}`; raise `timeout_s` |
| Two runs that should be equal differ | different stop probes, `until.pc` targets or memwatches armed, or armed at different points; a stop in the middle of a block; different launch options (renderer, MTVU, `upstream_blocks`); a cold boot without a fixed RTC | arm the same ones from the same checkpoint; pick block-start PCs; see [DETERMINISM.md](DETERMINISM.md) and [RECIPES.md](RECIPES.md), section 7 |
| A replay differs from frame 0 after a load | new input was set after resuming, or the pad left from before the load | set input before you resume; `pcsx2_input {action: "status"}` shows the pad the game reads |
| A count or log probe never fires | its PC is a branch delay slot (`delay_slot_pcs` in the `add` reply), or the code at that address was replaced (`code_changed`) | probe the branch or its target; arm probes on run-time-loaded code while the right module is in memory |
| `memwatch` log is empty although the memory changed | the change came from DMA, not a CPU store (or from the IOP: memwatches are EE-only) | compare frames in a frame store: changes without a memwatch record are DMA |
| `pad_set` / `pad_press` has no effect | an input timeline or a frame-store replay owns the pad | `pcsx2_input {action: "clear"}` |
| `gs` field is black or stale | a hardware renderer: GS local memory has no rendered pixels | launch with `renderer: 13` (the default) |
| A GS read's reply carries `renderer_warning` | the renderer is not the software renderer: the read is approximate, and it changes the GS entry of a save state taken afterwards | launch with `renderer: 13` for exact, read-only GS reads |
| The emulator exits at once with `renderer: 11` (Null): the log ends with `IsCoverageAlphaSupported(): Not implemented` | an assertion of upstream's on this base, at the first primitive that asks for coverage alpha | use the software renderer; for speed turn presentation off (the default) |
| A request from a second Python thread waits until the first thread's `run` returns | both use `Instance.client()`, which is one `Client`: one connection, one request at a time | `Instance.new_client()` (or `Client(port)`) for a connection of its own: the server answers it during the other's run; or start the run with `async` and wait with `run_wait` |
| `state_load` fails with "The memory card is busy" | upstream refuses a load for 300 vsyncs after the game wrote to a memory card (by reading the code; not reproduced here: no measured run writes a card). `activity` shows it as `memcard.busy` | run on until `busy` is false, then load; remember that a state does not carry the card image |
| The audio WAV is silent | usually the game is silent there | `pcsx2_audio {action: "analyze"}` over a longer window |
| v1 `status.cycles` jumps backwards | it is the low 32 bits of the EE cycle counter | use `pcsx2_state_info` (`ee_cycle`, 64 bits) |
| The emulator is slow | presentation is on (capped at the display's refresh rate), the frame limiter is on (`unlimited: false`), memwatches are armed, or state keyframes are frequent | `pcsx2_display {present: false}`; `unlimited: true`; remove memwatches; raise `state_every` or set it to 0 ([PERFORMANCE.md](PERFORMANCE.md)) |

## Processes

| Symptom | Cause | Fix |
|---|---|---|
| A tool or `Client.call` fails with `error: "busy"` (`EmulatorBusy`) | no reply within the timeout, but the emulator is alive: a long run, a big save, a loaded host | read `next` in the error: for a run, `pcsx2_run_wait {run_seq}` waits for it and `pcsx2_halt` interrupts it; for other commands check the effect before repeating. Give long runs a larger `timeout_s`, or `async: true` plus `pcsx2_run_wait`. The late reply is discarded: later requests are not affected |
| `error: "busy"` with `responding: false` | the process is alive but its DebugServer does not answer either: the host is overloaded, or the emulator is stuck | wait and ask again (`pcsx2_state_info`); if it stays silent, `pcsx2_shutdown` (signals only the recorded PID) and launch again; keep the log (`<instance>.log`, `<instance>.stderr.log` in the keep folder) |
| `error: "gone"` (`EmulatorGone`) | nothing answers on the port: the emulator exited, crashed or was killed. `process.cause` says which when the launcher started it: the lease ran out, a shutdown command, a crash report, a signal | read `process.log_tail`; launch again. The bridge has already dropped the instance and released the run lock (`bridge` in the error); what the instance wrote is still in its root |
| The emulator exited by itself | its lease ran out (no request for `lease_s` seconds) | send requests (`heartbeat`), or raise `lease_s` |
| `session X: owned by pid N ...` / `refused: ...` from `sessions stop` | the session is somebody else's | ask its owner, or wait for the lease; with the owner's consent use its `--token` |
| `refused: 'shutdown' through pcsx2_raw ...` | the instance was attached, not launched by this bridge | whoever started it stops it |
| `no instance: call pcsx2_launch (or pcsx2_attach) first` | no instance is current | launch one, or `pcsx2_use {instance}` |
| An emulator is still alive after its owner died | an orphan | its lease ends it; `python3 -m pcsx2dbg.sessions list` shows it; do not kill it by PID |
| `sessions list` shows a "folder without an owner record" | a scratch folder left by a session of a version before 0.7.0 (they were never removed), or one whose record was lost | `python3 -m pcsx2dbg.sessions clean --dry-run` says what it holds; `clean` removes its BIOS copies and emulator data and keeps what it recorded |
| `sessions stop --rm-scratch` exits with status 3, or a session is listed as `closed` | its scratch folder still holds keepers (a memory card with data, files of an older layout) | they are never removed for you: move them, or `sessions clean --session ID --delete-keepers` when the human said so ([SAFETY.md](SAFETY.md#6-recordings-and-reference-captures-are-never-deleted)) |
| A recording is gone from the default keep root after some days or a reboot | the default keep root is in the temp directory, which the operating system clears by itself | set `PCSX2_AGENT_KEEP` to a durable folder |
| Exit report has `clean_exit: false` | the emulator did not exit within 20 s of the `shutdown` command and was signalled | read `emulator.log`; if it repeats, open an issue on this fork's repository with the log (remove game data from it first) |

## Build

Compile and link errors, precompiled-header (PCH) errors after a compiler
update, dependency builds and signing are covered in [BUILD.md](BUILD.md).

## Debugging the launcher by hand (macOS)

When the launcher itself is in doubt, start one instance by hand. You then
own every rule in [SAFETY.md](SAFETY.md): check that the run lock is free,
use only a scratch instance folder, and stop the emulator yourself. The
simplest scratch folder is one that the launcher made: run one session with
`PCSX2_AGENT_RETAIN_SCRATCH=1`, and its data folder
(`<scratch base>/<session id>/<instance>/data`) stays after the session
closes. Its generated ini already points into that folder; the BIOS copies
were removed, so copy your BIOS files into `data/PCSX2/bios/` again.

```sh
S=/path/to/scratch-base/SESSION_ID/INSTANCE      # has data/PCSX2/{inis,bios,...}
mkdir -p "$S/root"
open -g -j -n --env PCSX2_MCP_PORT=21512 --env PCSX2_AGENTDBG_ROOT="$S/root" \
     --env PCSX2_AGENTDBG_LEASE=600 --env PCSX2_AGENTDBG_NOPRESENT=1 \
     -a "$PCSX2_AGENT_APP" --args -datapath "$S/data" -nogui -logfile "$S/emulator.log" -fastboot -bios
printf '{"cmd":"hello"}\n' | nc 127.0.0.1 21512        # server: "pcsx2-agentdebug"
printf '{"cmd":"shutdown"}\n' | nc 127.0.0.1 21512
```

`PCSX2_AGENT_APP` must name the built `.app` bundle here. The `hello` reply
shows the server version, the instance (pid, port, root, lease) and the
command list. Afterwards `python3 -m pcsx2dbg.sessions clean` removes the
retained data folder; files you wrote into `root/` are keepers and stay.
