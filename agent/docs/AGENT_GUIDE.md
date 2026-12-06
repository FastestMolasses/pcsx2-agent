# Agent guide

How an AI agent (or a developer) uses the agent-debug layer of this PCSX2 fork:
the mental model, a first session step by step, which tool to use for what, and
the pitfalls.

**Prerequisites.** Read [SETUP.md](SETUP.md) first (your own BIOS dump and disc
image, the environment variables, registering the MCP server) and
[PROFILES.md](PROFILES.md) (the per-game profile: the tick PC, named memory,
pad latency, symbols). The emulator must be built ([BUILD.md](BUILD.md)). The
overview and quick start are in [../README.md](../README.md).

Other pages: [MCP_TOOLS.md](MCP_TOOLS.md) (every tool and parameter),
[API.md](API.md) (every DebugServer command and reply),
[RECIPES.md](RECIPES.md) (worked workflows), [DETERMINISM.md](DETERMINISM.md)
(what is exact), [FORMATS.md](FORMATS.md) (file layouts),
[SAFETY.md](SAFETY.md) (operating rules), [PERFORMANCE.md](PERFORMANCE.md),
[TROUBLESHOOTING.md](TROUBLESHOOTING.md), [ROADMAP.md](ROADMAP.md).

Nothing about any game is built in. Addresses in the examples of these pages
(`0x00100000` for a tick PC, `0x00200000` and up for data) are placeholders:
the real values for your game come from your profile.

## 1. Mental model

| Term | Meaning |
|---|---|
| **Instance** | One emulator process started by the launcher. It has its own DebugServer TCP port (the first free one from 21512), PINE slot, scratch data folder, write root, lease and log. Instances have names; every MCP tool takes `instance` (default: the current one, `pcsx2_use` switches). |
| **Session** | The instances one bridge or one script launched. A session holds the run lock while any of its instances runs and has an owner record, so nobody else stops it ([SAFETY.md](SAFETY.md)). |
| **Root folder** | The instance's write root: the only folder the emulator writes files to (states, captures, tables, audio, fields, dumps). Give paths relative to it; tools return the resulting paths. The launch reply reports it as `root`. |
| **Vsync** | The agent's counter, +1 at every vsync start, counted since the instance started. It is not restored by a state load. One vsync is one video field (59.94 per second for an NTSC game). |
| **Frame** | In a frame store, one vsync. Frame 0 is the first vsync after `capture_start`. |
| **Tick** | One hit of the **tick PC**: the top of the game's main loop, so one tick is one game frame. The tick PC comes from the profile (`tick.pc`) or `pcsx2_tick {pc}`. Every stop, table row and record carries the vsync and the tick. |
| **Stop** | Every run ends with a `stop`: `reason` (vsync, tick, pc, probe, memwatch, breakpoint, pause, timeout), `pc`, `vsync`, `tick`, `ee_cycle`, `iop_cycle` (64-bit), `exact`. |
| **Profile** | A JSON file of your project that holds everything game-specific ([PROFILES.md](PROFILES.md)). With a profile loaded, `pcsx2_step_ticks {reads:"profile"}` and `pcsx2_table {action:"add", spans:"profile"}` use its named memory. |
| **Region** | A named part of the machine state that is hashed and recorded: `ee_ram`, `ee_scratch`, `ee_hw`, `gs_priv`, `iop_ram`, `spu2_ram`, `cpu_ee`, ... ([API.md](API.md), "Frame store"). Equal root hashes mean equal contents of the hashed regions (RAM, scratchpad, hardware-register arrays, VU0, SPU2, CPU registers); they do not cover the cycle counters, GS local memory or device internals, so compare `ee_cycle` and `iop_cycle` too ([EXACTNESS.md](EXACTNESS.md#what-the-instruments-cover)). |

Addresses are numbers, `"0x..."` strings, or loaded symbol names (`"name"`,
`"name+0x10"`). Memory spaces are `ee`, `iop`, `spu2` and `gs`.

### Exactness rules

The full model and the evidence are in [DETERMINISM.md](DETERMINISM.md). The
rules to work by:

1. **Stops at a vsync boundary are exact** (`run {until:{vsyncs}}`, `halt`).
2. **Stops at a PC are exact**, and at a branch target (a loop top, a function
   entry) arming the stop changes no timing at all (0.8.0). Choose such PCs
   for the tick PC, for `until.pc` and for stop probes; at a PC that a path
   runs through, that path's block ends there while the probe is armed.
3. **Count and log probes are inline**: no observer effect, no speed loss.
   They never fire on a branch delay slot.
4. **Stop probes, `until.pc` targets, the tick PC and memwatches change block
   shapes** at their PCs while armed. Runs you compare must have the same ones
   armed from the same point.
5. **Input applies at a vsync start**, whatever its source. The game reads the
   pad later in the frame, so its own pad word changes some ticks after you
   set the pad (the profile's `pad.latency_ticks`).
6. **States saved by this fork replay exactly**, including the pad they were
   saved with. `restore_frame` proves it by comparing hashes on every replayed
   frame.
7. **Restore-then-run equals the straight run.** After `checkpoint_restore`,
   `state_load`, `restore_frame` or `jit_reset`, the same pad per tick gives
   the same ticks, cycles and hashes as a run that never restored (canonical
   block shapes, on by default).
8. **Load a game state into an instance that booted the game**: launch with
   `statefile`, or let the disc reach the game first.
9. **Fields and `gs_vram` are exact only with the software renderer** (13, the
   default): hardware renderers do not keep rendered pixels in GS memory.
   With a hardware renderer a field or VRAM read, and a capture with fields,
   also **changes the GS's state** (measured on one game with Metal: cycle
   counts and memory hashes stay equal, the GS entry of a save state taken
   afterwards differs; the read downloads render targets into GS memory). Take
   ground-truth captures with the software renderer
   ([EXACTNESS.md](EXACTNESS.md#the-reference-configuration)).

## 2. Operating rules (short form)

[SAFETY.md](SAFETY.md) has the full text and how the tools enforce each rule.

1. Start emulators only through `pcsx2_launch` or `pcsx2dbg.launcher`. They
   run the emulator hidden, on scratch data, under the run lock, with a lease.
2. One emulator user at a time: if the run lock is held, wait or ask; do not
   remove it.
3. Stop only what you started. Never `kill` a PCSX2 process picked from a
   process list.
4. Never touch the human's own emulator data, save slots or memory cards.
   Save states go to paths under the root, never to slots.
5. Leave no emulator running: `pcsx2_shutdown {all:true}` when done.
6. Never delete recordings or reference captures. Move what must be kept out
   of scratch.
7. Show a window only when the human asks (`visible`).
8. Do not paste disassembly or dumps of a game's code or data into a
   repository, a document or a commit.

## 3. The first session, step by step

With the MCP server registered and `PCSX2_AGENT_BIOS_DIR` set
([SETUP.md](SETUP.md)):

```text
pcsx2_launch   {iso: "/path/to/game.iso", profile: "/path/to/profile.json"}
               # hidden instance; the reply has port, pid and root; the profile's tick PC and symbols are applied
pcsx2_run      {until: {ticks: 300}}          # one request; returns when the game's main loop has run 300 times
pcsx2_profile  {action: "read"}               # the profile's named memory, now
pcsx2_capture  {action: "start", dir: "first", fields: true}
pcsx2_run      {until: {vsyncs: 600}}
pcsx2_capture  {action: "stop"}               # frames, bytes, stall statistics
pcsx2_store    {action: "diff", store: "first", frame_a: 100, frame_b: 101, region: "ee_ram", bytes: true}
pcsx2_restore_frame {dir: "first", frame: 357}   # live again at frame 357, verified by hashes
pcsx2_shutdown {all: true}
```

Notes on each step:

- **Launch.** Without a profile, bring the game to a menu or to gameplay
  (`pcsx2_run {until:{vsyncs:N}}`, `pcsx2_pad_press`) and call `pcsx2_profile
  {action:"discover"}`: it proposes the tick PC and the rest as a draft
  profile, which you review, load and then check with `pcsx2_profile
  {action:"verify"}` (pass or fail per field, by experiment). Or set a tick PC you already know with
  `pcsx2_tick {pc: "0x00100000"}` (a placeholder). `bios_only: true` boots the
  BIOS with no disc. To start from a save state, pass
  `statefile: "/path/to/state.p2s"` at launch.
- **Run by ticks** only once the game is in its main loop. During a movie or
  a loading loop that runs inside one main-loop pass, ticks stop advancing:
  run through those by vsyncs. A run that never meets its condition ends with
  `reason: "timeout"` (default 300 s through the MCP tool) and the VM halted.
- **After a run the VM is paused.** `pcsx2_step_ticks` needs that; `pcsx2_run`
  resumes by itself.
- **Paths** such as `first` are relative to the instance root.
- **Shut down** when you are done. The bridge also shuts its instances down
  when it exits, and each emulator exits by itself when its lease runs out.

The same from Python (after `pip install -e agent/python`, or with
`PYTHONPATH=agent/python`):

```python
from pcsx2dbg.launcher import Session, LaunchConfig
from pcsx2dbg.profile import Profile
from pcsx2dbg import pxfs

prof = Profile.load("/path/to/profile.json")            # or PCSX2_AGENT_PROFILE
with Session() as s:                                     # takes the run lock
    inst = s.launch("a", LaunchConfig(iso="/path/to/game.iso", unlimited=True,
                                      rtc="2026-01-01 00:00:00"))
    c = inst.client(); c.wait_vm()
    prof.apply(c, inst.root)                             # tick PC + symbol sets
    c.call("run", until={"ticks": 300}, timeout_s=300)
    c.call("capture_start", dir="first", fields=True)
    c.call("run", until={"vsyncs": 600}, timeout_s=600)
    c.call("capture_stop")
    store = pxfs.Store(inst.root / "first")              # offline reader
    region, offset = store.region_for("ee", prof.addr("loop_counter"))
    print(store.history(region, offset, 4)[:5])          # (frame, bytes) at every change
# every instance shut down, the lock released, the scratch folder (BIOS copies) removed;
# the capture stays in the session's keep folder (inst.root is inside it)
```

`Session()` and `LaunchConfig()` read `PCSX2_AGENT_APP`,
`PCSX2_AGENT_BIOS_DIR`, `PCSX2_AGENT_INI`, `PCSX2_AGENT_SCRATCH`,
`PCSX2_AGENT_KEEP` and `PCSX2_AGENT_LOCK` when the package is imported ([SETUP.md](SETUP.md)).

## 4. Which tool for what

| I want to... | Use | Notes |
|---|---|---|
| Start an emulator | `pcsx2_launch` | hidden, scratch data, run lock, lease |
| Start on a game that has no profile | `pcsx2_profile {action:"discover"}` | proposes the tick PC, counters, pad word and latency, RNG as a draft with evidence; applies nothing ([PROFILES.md](PROFILES.md#the-automated-way-profile-discover)) |
| Load the game-specific values | `pcsx2_profile {action:"load", path}` or `pcsx2_launch {profile}` | `read` returns the named memory now |
| Check a profile against the running game (after editing a draft, after an emulator update) | `pcsx2_profile {action:"verify"}` | pass or fail per field: the tick PC stops once per pass, the counters count exactly, the pad word shows a button after `pad.latency_ticks`; applies nothing ([PROFILES.md](PROFILES.md#checking-a-profile-profile-verify)) |
| Run N vsyncs, N ticks, or to the Nth hit of a PC | `pcsx2_run {until}` | one request, exact stop |
| Play tick by tick: pad in, values out | `pcsx2_step_ticks` | one request per tick; refuses a running VM |
| Feed a whole input script | `pcsx2_input {action:"timeline"}` | a step function indexed by vsync or tick |
| Hold or press buttons simply | `pcsx2_pad_set`, `pcsx2_pad_press` | ignored while a timeline or a replay owns the pad |
| Read or write memory now | `pcsx2_mem {action:"read"}`, `{action:"write"}` | no MMIO handler runs; a write counts as an external mutation |
| Find a value in memory | `pcsx2_mem {action:"search"}` | pattern or value + size, with mask and alignment |
| Sample values every tick or vsync into a table | `pcsx2_table` | sampled inside the emulator; numpy-mappable rows |
| Know who writes (or reads) an address | `pcsx2_memwatch` | PC, RA, old and new value per access; EE only; slows the run |
| Know which functions run, how often, with which arguments | `pcsx2_probe {kind:"count"}`, `{kind:"log"}` | inline: no observer effect |
| Halt at a PC | `pcsx2_run {until:{pc}}` or `pcsx2_probe {kind:"stop"}` | the PC becomes a block start |
| Record every frame and rewind | `pcsx2_capture`, `pcsx2_restore_frame` | rewind needs state keyframes (`state_every` > 0, the default) |
| Make a recording that survives an emulator update, and replay it on another build | `pcsx2_launch {boot_recording:true}`, `pcsx2_capture {action:"record_start" ... "record_stop"}`, `pcsx2_capture {action:"regenerate"}` | rooted at power-on; states are accelerators ([RECIPES.md](RECIPES.md#15-a-recording-that-outlives-the-emulator-version)) |
| Query a recording without an emulator | `pcsx2_store` | info, read, diff, history, first_where, field_png, inputs, verify |
| Find where two runs first differ | `pcsx2_store {action:"diverge"}` | frame, then regions, pages, bytes |
| Check that two machine states are equal | `pcsx2_hash_regions` | equal root hashes |
| Keep a point to return to | `pcsx2_state {action:"checkpoint_save"}` | in memory, at most 16 |
| Keep a state across sessions | `pcsx2_state {action:"save", path}` | by path only; load it at launch with `statefile` |
| See the picture | `pcsx2_gs {action:"field"}`, or `fields: true` in a capture | software renderer |
| Get raw GS memory or a GS dump | `pcsx2_gs {action:"vram"}`, `{action:"dump"}` | |
| Record and judge sound | `pcsx2_audio` | emulated time; `analyze` because an agent cannot listen |
| Make the game see a changed memory card | `pcsx2_card {action:"reseat"}` | at an exact vsync; recorded for replays |
| Use names instead of addresses | `pcsx2_symbols`, or the profile's `symbols` list | names and addresses only |
| Read registers, threads, IOP modules, a backtrace | `pcsx2_read_registers`, `pcsx2_get_threads`, `pcsx2_get_modules`, `pcsx2_get_backtrace` | protocol v1 tools |
| Run the same thing in two emulators | `pcsx2_launch {name:"a"}`, `pcsx2_launch {name:"b"}` | own ports, data and roots |
| See who else runs an emulator | `pcsx2_sessions` | read-only for other owners |
| Use an emulator somebody else started | `pcsx2_attach {port}` | the bridge never shuts it down |
| Send a command that has no tool | `pcsx2_raw {cmd, params}` | replies capped at 8 KiB |
| Read these pages from the tool | `pcsx2_help {topic}` | or the resources `pcsx2://docs/<topic>` |
| Stop | `pcsx2_shutdown {all:true}` | only instances this bridge launched |

The v1 tools (`pcsx2_status`, `pcsx2_read_memory`, `pcsx2_set_breakpoint`,
`pcsx2_set_watchpoint`, `pcsx2_pause`, `pcsx2_continue`, `pcsx2_step`, ...)
remain for interactive debugging. Prefer the tools above: `pcsx2_mem` over
`pcsx2_read_memory`, `pcsx2_run {until:{pc}}` over a breakpoint,
`pcsx2_memwatch` over a watchpoint, `pcsx2_state_info` over `pcsx2_status`.

## 5. Launch options

`pcsx2_launch` arguments and the matching `pcsx2dbg.launcher.LaunchConfig`
fields:

| Field | Default | Meaning |
|---|---|---|
| `iso` | none | your own disc image |
| `bios_only` | false | boot the BIOS with no disc |
| `statefile` | none | a `.p2s` saved by this fork, loaded at boot: the right way to start from a state |
| `elf` | none | `-elf` override |
| `profile` (MCP) | `PCSX2_AGENT_PROFILE` | the per-game profile; in Python use `Profile.load(path).apply(client, root)` |
| `bios_dir` | `PCSX2_AGENT_BIOS_DIR` | folder with your own BIOS dump; required, nothing is included |
| `ini` | `PCSX2_AGENT_INI`, else a generated minimal one | base `PCSX2.ini`; only read |
| `app` | `PCSX2_AGENT_APP`, else this checkout's build output | the emulator `.app` bundle or executable |
| `visible` | false | show the window; only when the human asked |
| `renderer` | 13 | 13 software, 14 Vulkan, 12 OpenGL, 17 Metal (macOS), 3 / 15 Direct3D 11 / 12 (Windows); 11 null aborts on this base at the first primitive with coverage alpha. Only 13 gives exact, read-only GS reads (the others add `renderer_warning`) |
| `unlimited` | false (MCP: true) | no frame limiter |
| `present` | false | copy frames to the window; when on, speed is capped at the display's refresh rate |
| `rtc` | none (MCP: `2026-01-01 00:00:00`) | a fixed real-time clock, so cold boots repeat |
| `mtvu` | the ini's value | override the VU1 thread setting |
| `upstream_blocks` | false | A/B only: upstream block shapes, whose timing depends on the code cache's history |
| `lease_s` | 900 | the emulator exits by itself after this many seconds without a request |
| `fastboot` | true | skip the BIOS intro |
| `clone_iso` | true | macOS: clone a disc image that lies under `~/Documents` into scratch |
| `port`, `pine_slot` | automatic | see below |
| `scratch`, `keep`, `lock` (MCP) | `PCSX2_AGENT_SCRATCH`, `PCSX2_AGENT_KEEP`, `PCSX2_AGENT_LOCK` | scratch base (disposable), keep root (instance roots; never deleted by a tool) and run lock of the bridge's session; taken from its first launch |
| `wait_vm` (MCP) | true | return once the VM runs |
| `ini_overrides`, `extra_args` (Python) | empty | `{section: {key: value}}` and extra command-line arguments |

A visible window shows the picture only with `present: true` as well.

**Ports and parallel instances.** Instance k of a session gets the first free
TCP port from `21512 + k`. Its PINE slot is 28011 for the first instance and
`28100 + k` for the others. The PINE socket is `pcsx2.sock` (slot 28011) or
`pcsx2.sock.<slot>` in `$TMPDIR` on macOS and in `$XDG_RUNTIME_DIR` (else
`/tmp`) on Linux; on Windows PINE listens on the TCP port with the slot's
number. Each instance has its own data folder, root, lease and log. Instances
launched the same way from the same statefile replay identically in parallel.

**Platforms.** Built and run only on macOS on Apple Silicon, as an x86_64
build under Rosetta 2. The launcher's Linux and Windows paths exist but are
unverified, and so is a native arm64 build ([BUILD.md](BUILD.md),
[ROADMAP.md](ROADMAP.md)).

## 6. Pitfalls and limits

- **Load game states into an instance that booted the game.** Launch with
  `statefile` (best), or let the disc boot to the game first. A game state
  loaded into an instance halted in the BIOS replays differently; `state_load`
  then returns a `warning`.
- **Save states from other PCSX2 versions do not load.** `state_load` refuses
  a state whose save version differs and leaves the VM untouched. Regenerate
  states with this build.
- **Halts are exact only at block starts.** Pick tick PCs, `until.pc` targets
  and stop probes that are branch targets (loop tops, function entries): there
  an armed probe costs nothing (0.8.0). Elsewhere arm the same ones in runs
  you compare. Recordings made before 0.8.0 with the tick armed need
  `split_probe_blocks` ([DETERMINISM.md](DETERMINISM.md)).
- **Count and log probes never fire on a branch delay slot.** `pcsx2_probe`
  returns `delay_slot_pcs` and a `warning`; probe the branch or its target.
- **Ticks stop advancing during nested loops** (a movie or a loader that runs
  inside one main-loop pass). Run through them by vsyncs.
- **Set new input before you resume after a load.** After `state_load`,
  `checkpoint_restore` or `restore_frame` the game reads the pad the state was
  saved with until the next vsync, then whatever owns the pad (a timeline, a
  hold still in force, a replay). `checkpoint_restore` also restores the pad
  hold that was in force at the save; `state_load` does not.
  `pcsx2_input {action:"status"}` shows the pad the game reads now.
- **Memwatches slow the emulator and can move event timing while armed** (every
  memory instruction compiles as its own block). EE only, at most 16. Arm them
  for short windows.
- **DMA writes are not CPU accesses.** A change that the frame store shows but
  no memwatch record explains was written by DMA.
- **State keyframes cost speed, not exactness.** Each one clears the code
  caches, so code is recompiled. For long observation-only captures use
  `state_every: 0` (no `restore_frame` then) and raise `keyframe_every`:
  keyframes dominate disk use.
- **Hardware renderers** start and run, but fields and `gs_vram` are exact
  only with the software renderer (13).
- **Presentation on caps the speed** at the display's refresh rate. It is off
  by default and has no effect on emulation.
- **Memory cards and save states.** A state load ejects the cards only when
  upstream's card checksum differs, and that checksum cannot tell most
  unwritten cards apart. States saved by this fork carry each card's seat;
  use `pcsx2_card {action:"reseat"}` when the game must see a card change
  ([RECIPES.md](RECIPES.md)).
- **`pcsx2_status` reports only the low 32 bits** of the EE cycle counter
  (`cycles`; it wraps about every 14.56 s of emulated time). Use
  `pcsx2_state_info` (`ee_cycle`, 64 bits).
- **PINE refuses MMIO reads** in this PCSX2 base (hardware registers read as
  0). Read the register arrays with `pcsx2_mem` (regions `ee_hw`, `gs_priv`,
  `iop_hw`): no handler runs.
- **While the VM runs, state-changing commands wait** for the next vsync,
  because they run on the emulator's CPU thread. Arm many probes or
  breakpoints while the VM is paused.
- **Big replies go to files.** Tools return paths and short summaries; inline
  payloads are capped (8 KiB for most replies, 4 KiB for an inline memory
  read).
- **Probes, ticks and memwatches exist only in the x86-64 recompilers.** An
  interpreter run or a native arm64 build does not have them.
- **The lease.** A Python script that sends no request for `lease_s` seconds
  loses its emulator (send `heartbeat`, or raise `lease_s`). The MCP bridge
  sends a heartbeat every minute for the instances it launched.
