# File formats (the fork's own; all little-endian)

Every file below is written by the emulator under the instance's write root
(`PCSX2_AGENTDBG_ROOT`), or by the Python tools. Readers ship in
`agent/python/pcsx2dbg/` (`pxfs.py`, `tables.py`, `audio.py`); they need no
emulator. Hashes are **XXH3-64, seed 0**. Record checks are **zlib CRC-32**.
The commands that write these files are in [API.md](API.md).

Everything these files hold (memory, pictures, audio, save states) comes from
the game that was running. Treat them like the game itself
([LEGAL.md](LEGAL.md)).

## 1. Frame store `pxfs/1` (`capture_start {dir}`)

```
<dir>/run.json                    manifest (written at start, rewritten by capture_stop)
<dir>/index.bin                   64-byte header + one 64-byte record per frame
<dir>/regions/<name>/index.bin    32-byte header + one 32-byte record per frame
<dir>/regions/<name>/NNNNNN.dat   append-only chunks (<= 256 MiB) of sections
<dir>/states/kf_NNNNNNNN.p2s      save state taken right after frame N's vsync
<dir>/states/kf_NNNNNNNN.json     hashes and counters at that clean point
<dir>/fields/index.bin + NNNNNN.dat   displayed field per frame (optional)
<dir>/inputs.bin                  32-byte applied-pad record per frame (one port)
<dir>/inputs_ports.bin            every pad slot per frame (stores made by engine 0.6.0+)
```

A frame is one vsync (one video field; 59.94 Hz for an NTSC game). Frame 0 is
the first vsync after `capture_start`. Records are captured at the **start** of the vsync's
processing (before the vblank interrupt is raised). Writes are ordered payload
first, then region records, then the global record, so a crash leaves at most a
truncated tail; readers count only frames whose records all exist.

### run.json

The manifest. Written at `capture_start` with `"final": false` and rewritten by
`capture_stop` with `"final": true`. Keys: `format` (`"pxfs/1"`), `page_size`
(4096), `emulator` {tag, hash, renderer, mtvu, save_version, server_version
(0.6.0+), canonical_blocks, probe_blocks (`whole` | `split`), timing_model (1
upstream blocks, 2 canonical blocks with split probe blocks, 3 canonical
blocks with whole probe blocks; 0.8.0+: a manifest without it was written
before 0.8.0, which means model 2 unless the instance ran upstream blocks)},
`stop_probes` [{cpu, pc}] (0.8.0+: the stop probes armed when the capture
started, the tick PC among them; `restore_frame` warns when the armed set differs),
`config` (0.10.0+: {`fingerprint`, `keys` {name: value as a string}, `reference` {name, conforms, deviations}}: the
emulation-affecting configuration in force when the capture started, section 9), `game` (0.10.0+: {serial, crc,
external_writes}), `inputs` {format, file, record_bytes, ports_file,
ports_record_bytes} (0.6.0+; a manifest without it means input format 1),
`trigger`
(`"vsync"`), `keyframe_every`, `state_every`, `contents`, `codec`
(`"xor+zstd"`, `"zstd"` or `"hash-only"`), `zstd_level`, `fields`,
`start_vsync`, `start_unix_ms`, `tick_pc`, `regions` [{id, name, size, base,
pages}], `caps` {max_frames, max_bytes, min_free_bytes}. Only when final:
`frames`, `stop_reason`, `bytes`, `keyframes`, `states`, `fields_written`,
`stall_ms` {p50, p90, p99, max, mean}, `queue_wait_ms_total`, `dropped`,
`error`, `states_list` [{frame, path}].

### index.bin

Header (64 bytes):

| Off | Type | Field |
|---|---|---|
| 0 | char[8] | `PXFSIDX1` |
| 8 | u32 | version (1) |
| 12 | u32 | header size (64) |
| 16 | u32 | record size (64) |
| 20 | u32 | number of regions |
| 24 | u32 | page size (4096) |
| 28 | u32 | keyframe_every |
| 32 | u32 | state_every |
| 36 | u32 | flags: bit0 contents, bit1 XOR codec, bit2 fields |
| 40 | u64 | start time (Unix ms) |
| 48 | u32 | tick PC at start |

Frame record (64 bytes):

| Off | Type | Field |
|---|---|---|
| 0 | u32 | frame |
| 4 | u32 | vsync (agent counter, low 32 bits) |
| 8 | u32 | tick |
| 12 | u32 | flags: bit0 keyframe (all pages stored), bit1 state keyframe, bit2 field, bit3 external write before this frame, bit4 forced keyframe, bit6 hash only |
| 16 | u64 | EE cycle |
| 24 | u64 | IOP cycle |
| 32 | u64 | root hash = XXH3 of the region hashes (u64 array, region-id order) |
| 40 | u32 | frame of the last keyframe |
| 44 | u32 | EE-thread stall for this frame (µs) |
| 48 | u32 | queue wait (µs; non-zero = backpressure) |
| 52 | u32 | dirty pages (all regions) |
| 56 | u32 | bytes written for this frame |
| 60 | u32 | CRC-32 of bytes 0..59 |

### regions/<name>/index.bin

Header (32 bytes): `PXRGIDX1`, u32 region id, u32 size, u32 base address,
u32 pages, u32 record size (32), u32 reserved.

Record (32 bytes): u32 frame; u16 codec (0 none/hash-only, 1 zstd of raw pages,
2 zstd of pages XORed with their previous contents); u16 flags (bit0 keyframe,
bit1 unchanged: no section); u32 chunk; u32 length; u64 offset; u64 region hash
(XXH3 of the region's whole page-hash vector).

### Section (at `offset` in `NNNNNN.dat`)

| Off | Type | Field |
|---|---|---|
| 0 | char[4] | `PXSC` |
| 4 | u32 | frame |
| 8 | u32 | n pages |
| 12 | u32 | raw length (n × 4096, 0 when hash-only) |
| 16 | u32 | compressed length |
| 20 | u32 | region id |
| 24 | u32 | bit0 keyframe; bits 8..15 codec |
| 28 | u32 | reserved |
| 32 | u32[n] | page indices (deltas only; keyframes store all pages 0..n-1) |
| .. | u64[n] | new page hashes |
| .. | bytes | zstd frame of n pages |

Reconstruction of region R at frame F: decompress the latest keyframe K ≤ F,
then for K+1..F apply each delta (codec 2: XOR the page; codec 1: replace it).
The page-hash vector at F is the keyframe's vector updated by each delta's
hashes, so hash-only stores still diverge down to pages.

Regions (id, name, size, base): 0 `ee_ram` 32 MiB 0x00000000; 1 `ee_scratch`
16 KiB 0x70000000; 2 `ee_hw` 64 KiB 0x10000000; 3 `gs_priv` 8 KiB 0x12000000;
4 `vu0_code` 4 KiB; 5 `vu0_data` 4 KiB; 6 `vu1_code` 16 KiB; 7 `vu1_data`
16 KiB; 8 `iop_ram` 2 MiB; 9 `iop_hw` 64 KiB 0x1F800000; 10 `spu2_regs` 64 KiB
0x1F900000; 11 `spu2_ram` 2 MiB; 12 `cpu_ee` 4 KiB; 13 `cpu_iop` 4 KiB.

### states/kf_NNNNNNNN.{p2s,json}

The `.p2s` is a normal save state of this build (zip, zstd level 1 entries, no
screenshot), taken at the clean point right after frame N's vsync processing,
so `restore_frame` replays frames N+1.. from it. It contains the fork's
`AgentDebugExact.bin` entry ([DETERMINISM.md](DETERMINISM.md); version 2 also
carries the pad input, version 3 the memory cards' seat; layout in
[IMPLEMENTATION.md](IMPLEMENTATION.md)). The pad applied at frame N is also
record N of `inputs.bin`; `restore_frame` sets it after loading. The `.json`
holds `frame`, `vsync`, `tick`, `pc`, `ee_cycle`, `iop_cycle`, `region_hashes`,
`root_hash` at that clean point (used to verify a restore to exactly frame N)
and `save_version`. Like every save state, the `.p2s` loads only in an emulator
with the same save version.

### fields/

Header (64 bytes): `PXFLDIX1`, u32 version (1), u32 record size (128).
Record (128 bytes):

| Off | Type | Field |
|---|---|---|
| 0 | u32 | frame |
| 4 | u32 | vsync |
| 8 | u32 | tick |
| 12 | u32 | circuit (1 or 2) |
| 16 | u16, u16 | width, height |
| 20 | u16 | PSM (0 CT32, 1 CT24, 2 CT16, 10 CT16S) |
| 22 | u16 | circuit |
| 24 | u64[8] | PMODE, SMODE1, SMODE2, DISPFB1, DISPLAY1, DISPFB2, DISPLAY2, BGCOLOR (as the EE wrote them) |
| 88 | u32 | chunk |
| 92 | u32 | length |
| 96 | u64 | offset |
| 104 | u64 | XXH3 of the raw RGBA |
| 112 | u32 | raw length |

Payload: zstd of width × height RGBA8 (bytes R, G, B, A). Alpha: the stored
value for CT32, 0xFF for CT24, 0x80 or 0 for CT16. The rectangle is the CRTC
read rectangle: DISPFB (FBP, FBW, PSM, DBX, DBY) with width (DW+1)/(MAGH+1) and
height (DH+1)/(MAGV+1), halved when interlaced in field mode. One record per
enabled circuit.

### Input records: `inputs.bin` and `inputs_ports.bin` (also the `input_log` files)

The pad state actually applied at each vsync, whatever set it: record k
(from 0) is what the controller held from the (k+1)-th vsync start after the
log or the capture began, so it is stamped with the instant the input was
applied, not with the tick on which a client sent it or the tick at which the
game read it. A replay puts record k back at the (k+1)-th vsync start after
it is installed ([RECIPES.md](RECIPES.md#6-exact-replay)). Two formats:

| Format | Files | Written by |
|---|---|---|
| 1 | one file of 32-byte records: one port | every engine before 0.6.0 |
| 2 | the same file, unchanged, plus a second file with every pad slot | 0.6.0 and later |

| | the 32-byte records | the every-slot file |
|---|---|---|
| frame store | `<dir>/inputs.bin` | `<dir>/inputs_ports.bin` |
| `input_log {path}` | `path` | `path` + `.ports` |

Nothing in the first file changed, so a tool or an engine that knows format 1
reads a format-2 recording as a one-port recording. A reader tells the formats
apart by the presence of the second file (`run.json` also says: `inputs.format`).
`pcsx2dbg.inputs.read_log()` and `read_store_inputs()` read both and return the
same records (`pads` holds one slot for format 1, every recorded slot for
format 2); `pcsx2dbg.inputs.replay()` and `restore_frame` replay both. The
record of the first file names one port: the timeline's first slot, else 0.

**The every-slot file** (format 2). Header, 64 bytes: `PXPADS01`, u32 version
(1), u32 header size (64), u32 record size (80), u32 slots (8); then, written
by 0.8.0+ and zero in older files (the version stays 1: older readers ignore
these bytes): at 24 u32 timing model (as in `run.json`; 0 = not recorded), at
28 u32 engine version (major << 16 | minor << 8 | patch), at 32 u32 tick PC (0
= none), at 36 u32 flags (bit 0: the tick is on the IOP), at 40 u32 number of
armed stop probes (the tick included), at 44 u32 0, at 48 u64 XXH3 of the
sorted list of (cpu << 32 | pc) as u64 (0 for none); zeros to 64.
`pcsx2dbg.inputs.read_log(path).timing` returns them (None for an older file). A
reader uses the header's sizes, refuses a version it does not know, and ignores
record bytes beyond those it knows. Record, 80 bytes, one per vsync, in step
with the first file:

| Off | Type | Field |
|---|---|---|
| 0 | u32 | vsync |
| 4 | u32 | tick |
| 8 | u32 | frame (0xFFFFFFFF outside a capture) |
| 12 | u8 | slots that hold a controller (bit = slot) |
| 13 | u8 | the port of this vsync's 32-byte record |
| 14 | u16 | 0 |
| 16 + 8·slot | u16, u8 × 4, u8, u8 | buttons, lx, ly, rx, ry, source (as below), flags (bit 0 = this slot holds a controller) |

Slots are PCSX2's unified pad slots: 0 and 1 are the console's two controller
ports, 2..4 port 1's multitap slots B..D, 5..7 port 2's. A slot without a
DualShock 2 has flags 0 and neutral values; a replay leaves it alone. Buttons
are a pressed/released mask: analog button pressure is not recorded (a replay
presses fully), as in format 1.

**The 32-byte records** (both formats): u32 vsync; u32 tick; u16 buttons (libpad mask, 1 = pressed:
SELECT 0x1, L3 0x2, R3 0x4, START 0x8, UP 0x10, RIGHT 0x20, DOWN 0x40, LEFT
0x80, L2 0x100, R2 0x200, L1 0x400, R1 0x800, TRIANGLE 0x1000, CIRCLE 0x2000,
CROSS 0x4000, SQUARE 0x8000); u8 lx, ly, rx, ry; u8 port; u8 source (0 host, 1
v1 pad_set/pad_press, 2 timeline, 3 replay); card events (since 0.5.0): u8
flags (bit 0 = a `card_reseat` began at this vsync), u8 its port, u8 its slot,
u8 the cards out in the coming frame (bit port * 4 + slot, any eject), u16 its
frames; 6 reserved bytes; u32 frame (0xFFFFFFFF outside a capture). It is the
pad state actually applied at that vsync.

| Off | Type | Field |
|---|---|---|
| 0 | u32 | vsync |
| 4 | u32 | tick |
| 8 | u16 | buttons |
| 10 | u8 × 4 | lx, ly, rx, ry |
| 14 | u8 | port |
| 15 | u8 | source |
| 16 | u8 | card flags |
| 17 | u8 | re-seat port |
| 18 | u8 | re-seat slot |
| 19 | u8 | cards out in the coming frame |
| 20 | u16 | re-seat frames |
| 22 | u8[6] | reserved |
| 28 | u32 | frame |

**The instant of a frame record.** A frame's hashes, pages and cycle counts
are taken inside the vsync start, before the emulator raises that vsync's
interrupt bits; a `run {vsyncs}` stop is parked after it. At the same vsync
and the same `ee_cycle` and `iop_cycle`, a frame record therefore differs from
`hash_regions` / `step_ticks {hash}` at the stop in `ee_hw` (the INTC status
word at 0x1000F000: the vertical-blank bits are not set yet), `iop_hw` (the
IOP interrupt status word at 0x1F801070) and `cpu_ee`; RAM, scratchpad, VU and
SPU2 regions are equal (`test_exactness.py`). Compare a store with a store and
a stop with a stop; `restore_frame` verifies at the frame record's instant.

## 2. Watch tables (`table_add`)

`<path>`: 256-byte header, then fixed-size rows. `<path>.json`: the schema.

Header: `PXTBL001`; u32 version (1); u32 row size; u32 spans; u32 schema length;
u32 trigger (0 vsync, 1 probe PC); u32 every; u64 created (Unix ms); u32
trigger PC; u32 CPU (0 EE, 1 IOP); u64 row count (at offset 48, written when the
table is removed).

Row: u32 seq; u32 vsync; u32 tick; u32 flags; u64 EE cycle; then each span's
bytes in declaration order; padded to 8 bytes. The schema lists `spans`
[{name, src, addr, len, offset}] so `numpy.memmap(path, dtype, offset=256)`
gives every column (`Table.numpy()` builds the dtype).

## 3. Memwatch records (`memwatch_add {path}`, 96 bytes)

| Off | Type | Field |
|---|---|---|
| 0 | u32 | seq |
| 4 | u32 | vsync |
| 8 | u32 | tick |
| 12 | u16 | watch id |
| 14 | u8 | access size |
| 15 | u8 | bit0 store, bit1 old valid, bit2 new valid, bit3 partial (LWL/SWR-type), bit4 in a delay slot |
| 16 | u64 | EE cycle |
| 24 | u32 | PC of the memory instruction |
| 28 | u32 | RA |
| 32 | u32 | effective address |
| 36 | u32 | SP |
| 40 | u8[16] | old value (memory before the access) |
| 56 | u8[16] | new value (stores: the source register) |
| 72 | u32 | capture frame (0xFFFFFFFF outside a capture) |

## 4. Call traces (`probe_add {action:"log", path}`, 64 bytes)

u32 seq; u32 vsync; u32 tick; u32 CPU; u64 cycle (at the start of the
containing block for inline probes); u32 PC; u32 RA; u32 SP; u32 a0..a3; u32 v0;
u32 probe id; u32 reserved.

## 5. Audio (`audio_tap`)

`<path>`: RIFF WAV, PCM s16, 2 channels, 48,000 Hz, exactly as the SPU2 mixed
each sample (after master volume, before the host's DC filter and time
stretching). Sample 0 is at the first mark.

`<path>.marks`: 32-byte header (`PXAUDMK1`, u32 version, u32 record size, u64
IOP cycle of sample 0 at offset 16, u32 rate at 24), then one 32-byte record per
vsync: u32 vsync; u32 tick; u64 EE cycle; u64 IOP cycle; u64 sample index
(samples written before this vsync). The SPU2 makes one sample per 768 IOP
cycles, 800.8 per NTSC field (59.94 Hz).

## 6. Fixed register blocks (`cpu_ee`, `cpu_iop`; table sources `regs_ee`, `regs_iop`)

`cpu_ee` (4096 bytes): 0x000 GPR[32] × 16 bytes (128-bit, low word first);
0x200 HI (16); 0x210 LO (16); 0x220 COP0[32] × 4 (index 9 = Count, 12 = Status,
14 = EPC); 0x2A0 SA; 0x2A4 PC; 0x2A8 in-delay-slot flag; 0x2B0 FPR[32] × 4;
0x330 FCR0; 0x334 FCR31; 0x338 FPU ACC; 0x33C ACC flag; 0x340 VU0 VF[32] × 16
(x, y, z, w floats); 0x540 VU0 VI[32] × 4; 0x5C0 VU0 ACC (16); 0x5D0 Q; 0x5D4 P;
the rest zero.

`cpu_iop` (4096 bytes): 0x000 GPR r0..r31, HI, LO (34 × 4); 0x088 PC; 0x090
COP0[32] × 4; 0x110 GTE data[32] × 4; 0x190 GTE control[32] × 4; the rest zero.

## 7. Symbol files (`symbols_load`)

nocash `.sym`: `0012abcd name` or `0012abcd name,size` (size in hex). Also read:
assignment lists as splitters and linkers write them (splat `symbol_addrs`:
`name = 0xADDR; // size:0x..`) and CSV with `vram` (or `address`) and `name`
columns (optional `size_bytes`). A symbol file holds names and addresses only.

`pcsx2dbg.symbols.convert(sources, out)` (command line: `python3 -m
pcsx2dbg.symbols --out OUT.sym SOURCE...`) merges a project's own symbol lists
in any of these formats into one nocash file. Sources are merged lowest
priority first: a later file's name wins at the same address. One output file
is one symbol set; for code that is loaded at run time, write one set per
module and load each with a `when` condition ([API.md](API.md), "Symbols").

## 8. Per-game profile (`pcsx2-agent-profile/1`)

A JSON file a project writes to tell the tools about one game; the emulator
never reads it. Read by `pcsx2dbg.profile.Profile.load(path)`, the MCP tool
`pcsx2_profile`, `pcsx2_launch {profile}`, the game tests' `--profile` and the
variable `PCSX2_AGENT_PROFILE`. The meaning of each value and how to find it
for a game are in [PROFILES.md](PROFILES.md); an example with made-up values is
`agent/profiles/example.json`.

| Key | Required | Value |
|---|---|---|
| `schema` | yes | `"pcsx2-agent-profile/1"` |
| `name` | no | free text |
| `serial`, `crc` | no | the disc's serial (`"SLUS-00000"`; punctuation and case are ignored) and its CRC (`hello.game.crc`); compared with the running game before the profile is applied ([PROFILES.md](PROFILES.md#the-profile-is-checked-against-the-running-game)) |
| `tick` | yes | {`pc` (the tick PC, 4-byte aligned), `cpu` ee\|iop} |
| `memory` | no | {name: {`addr`, `len` (default 4; 1 to 1 MiB), `space` ee\|iop\|spu2\|gs (default ee), `note`}}: named ranges. `loop_counter`, `vsync_counter`, `pad` and `rng` have documented meanings; any other name is allowed |
| `pad` | no | {`port`, `latency_ticks`, `memory` (a name from `memory`)} |
| `symbols` | no | [{`path`, `tag` (default: the file name without its suffix), `base`, `cpu`, `format`, `when` {addr, value, size}}]: symbol sets to load (`symbols_load` parameters); relative paths resolve against the profile's folder |
| `extra` | no | the project's own keys; the tools ignore them |

Addresses are JSON numbers or `"0x..."` strings.

## 9. Boot-rooted recording `pcsx2-agent-recording/1` (`pcsx2dbg.recording`)

A recording that starts at **power-on** and carries what a replay on another
emulator build needs: how the instance was launched, every pad slot's input
from the first vsync, the memory-card images it started with, and what the
program computed (the profile's words at every tick, cycle counts and hashes
at every vsync). Save states inside it are accelerators, never its root: a
state loads only in the emulator version that saved it, the rest of the
recording does not depend on one ([DETERMINISM.md](DETERMINISM.md#recordings-across-emulator-versions)).
Written by `pcsx2dbg.recording.Recorder` (MCP: `pcsx2_capture {action:
"record_start"}` after `pcsx2_launch {boot_recording: true}`), read by
`recording.Recording`, replayed by `recording.regenerate`
([RECIPES.md](RECIPES.md#15-a-recording-that-outlives-the-emulator-version)).

```
<rec>/recording.json              manifest
<rec>/profile.json                the per-game profile that was used (a copy)
<rec>/cards/slot1.ps2, slot2.ps2  the memory-card images the instance started with (when given)
<rec>/<take>/take.json            one folder per take, in the manifest's order
<rec>/<take>/inputs.bin           the applied pad at every vsync of the take (section 1, "Input records")
<rec>/<take>/inputs.bin.ports     every pad slot (engine 0.6.0+)
<rec>/<take>/ticks.tbl (+ .json)  a watch table (section 2), one row per tick: vsync, tick, EE cycle, the profile's words
<rec>/<take>/vsyncs.bin           one record per vsync: tick, EE and IOP cycle, root hash, every region's hash
<rec>/<take>/vsyncs.store/        the hash-only frame store it was condensed from (page hashes; only with page_hashes)
<rec>/<take>/states/<name>.p2s    save states of the build that recorded (accelerators)
```

A recording is a **chain of takes**: the first starts at power-on, each later
one at the instant the previous one ended (in the same process, or in another
one launched from the previous take's end state). A recording of one take is
the common case.

**recording.json**: `format` (`"pcsx2-agent-recording/1"`), `final`,
`client_version`, `created_unix`; `root` {`kind`: `boot` (a `state` root is
representable and cannot be regenerated), `vsync` 0, `ee_cycle`, `iop_cycle`};
`engine` {`server_version`, `protocol`, `emulator` (the `hello.emulator` object
as given: PCSX2 version, base, architecture, recompilers, renderer, MTVU,
block models, save version), `timing_model`, `fingerprint` (whatever `hello`
reports under `fingerprint` or `config`, stored as given and compared key by
key at regeneration: since 0.10.0 `config_fingerprint` and `reference_config`,
taken at `begin`, that is at power-on), `fingerprint_end` (0.11.0: the same
two keys at `finish`. PCSX2 applies a game's own fixes when its executable
starts, so this is the configuration the game ran under and the first is the
BIOS phase's; regeneration compares both)}; `launch`
{`renderer`, `bios_only`, `fastboot`, `rtc`, `mtvu`, `pads`,
`upstream_blocks`, `split_probe_blocks`, `ini` {`base` minimal\|file,
`sha256`, `overrides`}, `bios` {file name: SHA-256 of every file in the BIOS
folder: the ROM and its NVRAM; identity only, never content}, `cards` {slot:
{bytes, sha256}}, `iso` / `elf` {bytes, sha256 (a file over 64 MiB is named by
its size and by `game`)}}; `game` (`hello.game` at the end: kind, serial, CRC);
`profile` {`file`, `sha256`, `tick_pc`, `tick_cpu`, `game_check`}; `cards`
{slot: {file, bytes, sha256}}; `takes` [names]. No path of the recording
machine is stored.

**take.json**: `name`; `root` {`kind`: `boot` \| `take`, `previous`}; `start`
and `end`, each an instant {`kind` (`vsync`: a vsync boundary, or power-on;
`tick`: a tick stop), `vsync`, `tick`, `pc`, `ee_cycle`, `iop_cycle`,
`root_hash`, `regions` {name: hash}, `words` {name: hex}}; `states` [{`name`,
`file`, `kind`, `vsync`, `tick`, `ee_cycle`, `iop_cycle`, `save_version`,
`bytes`, `sha256`}] (the take's end state is named `end`); `inputs` {`file`,
`every_slot` (false: an engine before 0.6.0 logged one slot per vsync, and a
replay releases the others), `records`}; `ticks` {`file`, `words` [names],
`rows`} or null without a tick PC; `vsyncs` {`file`, `rows`, `regions`
[names, in the order of the record's hashes], `store`?}; `warning` when
memory or registers were written from outside during the take (inputs alone
then do not reproduce it). The `vsync` and `tick` counters belong to a
process: readers compare them relative to the take's `start`.

**vsyncs.bin**: header, 64 bytes: `PXRVS001`, u32 version (1), u32 header size
(64), u32 record size (32 + 8 per region), u32 regions; zeros. Record, one per
vsync, taken at the start of that vsync's processing like a frame-store record:

| Off | Type | Field |
|---|---|---|
| 0 | u32 | vsync |
| 4 | u32 | tick |
| 8 | u64 | EE cycle |
| 16 | u64 | IOP cycle |
| 24 | u64 | root hash (as in a frame store) |
| 32 | u64[n] | each region's hash, in `vsyncs.regions` order |

With the fourteen default regions a record is 144 bytes: 31 MiB per hour of
emulated time; the every-slot input log adds 112 bytes per vsync and the tick
table 24 bytes plus the words per tick. States dominate a short recording (a
BIOS state is about 3.5 MiB, a game state 10 to 20 MiB).

**A regeneration** (`recording.regenerate(recording, out, app=...)`) writes
into a new folder and only reads the original:

```
<out>/recording/         the regenerated recording: the same format, made by the build that replayed,
                         with every state saved again at its recorded instant
<out>/regeneration.json  the report (`pcsx2-agent-regeneration/1`)
<out>/REPORT.txt         the same in a few lines
```

`regeneration.json`: `alignment` (`vsync` \| `tick`), `original` and `build`
{engine, PCSX2 version, timing model, save versions}, `input_differences`
(BIOS files, ini, disc or ELF that are not the recording's),
`fingerprint_differences`, `warnings`, `verdict` and `meaning`, `states`
[{take, name, file, save_version, recorded_save_version, kind, tick_in_take
and vsync_in_take as [recorded, replayed], cycles_equal}], `comparison`
{`takes` [{`per_vsync` {compared, equal, `first_difference` {row, differs,
regions, recorded and replayed {vsync, tick, ee_cycle, iop_cycle, root_hash},
last_equal_row, first_cycle_difference_row, first_hash_difference_row,
cycle_delta, pages_at_first_hash_difference?}}, `per_tick` {compared,
words_equal, timing_equal, `first_timing_difference`, `first_word_difference`
{tick_in_take, last_equal_tick_in_take, words {name: {recorded, replayed}},
recorded and replayed {vsync_in_take, ee_cycle, iop_cycle_at_vsync_start}}},
`inputs`, `end`, `verdict`}], `boundaries` [{after, next, equal, differs}]}.

| Verdict | Meaning |
|---|---|
| `identical` | every vsync's cycle counts and hashes, every tick's words and timing, and each take's end equal the recording |
| `identical-words` | the same for a recording without hashes: every tick's words and timing |
| `timing-only` | every tick computed the recording's words, but emulated time passed differently (cycle counts, or the vsync a tick ran in) |
| `game-visible` | a tick's words differ |
| `differs` | cycle counts or hashes differ and the recording has no per-tick words (no profile) to tell timing from values |

## 10. Provenance: the configuration of a recording (0.10.0)

The same object in three places: a frame store's `run.json` (`config`,
`game`), `<path>.json` next to a state written by `state_save`, and
`<path>.json` next to an input log (`input_log {on, path}`). The two side
files are `pcsx2-agent-provenance/1`:

```json
{"format": "pcsx2-agent-provenance/1", "kind": "state",
 "server_version": "0.10.0", "pcsx2_rev": "v2.9.217-...", "save_version": "0x9a5d0000",
 "game": {"serial": "...", "crc": "0x........", "external_writes": 0},
 "config": {"fingerprint": "0x................",
            "keys": {"speedhack.wait_loop": "true", "clamp.fpu_overflow": "true", "gamefixes": "", "...": "..."},
            "reference": {"name": "reference-1", "conforms": true, "deviations": []}}}
```

`keys` is the effective configuration at the moment the file was written,
every value a string. PCSX2 applies the game database's fixes when the
game's executable starts and forces one fix of its own on while the BIOS
runs, so a file written at power-on (an input log started there) names the
BIOS phase's `gamefixes`, and one written later the game's
([EXACTNESS.md](EXACTNESS.md#the-reference-configuration)). The keys: `timing.model`; `cpu.*`
(recompiler or interpreter per unit, fastmem, EE cache, extra memory); `fp.*`
(the host floating-point control word each unit runs under: round mode and
denormal handling); `clamp.*`; `speedhack.*` (EE cycle rate and skip, fast
CDVD, INTC status and wait-loop fast-forward, VU flag hack, MTVU, instant
VU1); `gamefixes` (the names of the game fixes in force, comma-separated);
`core.*` (game fixes, patches, cheats, widescreen and no-interlacing patches,
host file system, fast boot); `patches.active` (a count); `rtc.manual`,
`rtc.start`; `gs.*` (renderer, frame rates, software mipmapping and auto
flush, the hardware upscale); `bios.*` (PCSX2's checksum, description and
zone of the BIOS, and an XXH3 of the ROM image: identity only, no content).
`fingerprint` is the XXH3-64 of the lines `key=value\n` in key order.
`external_writes` counts the agent's writes to the machine since the process
started (`mem_write`, v1 writes, state loads, restores): 0 means the machine
was never altered from outside. Read them with `pcsx2dbg.provenance`
([API.md](API.md#configuration-provenance-0100)). A recording made before
0.10.0 has none of this.
