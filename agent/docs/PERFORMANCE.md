# Performance

All numbers on this page were **measured on one machine with one game**: Apple
M1 Pro (10 cores), macOS, the emulator as an x86_64 build under Rosetta 2,
EE/IOP/VU recompilers, software renderer (13), presentation off, no frame
limiter. The game was one commercial NTSC title; unless a row says otherwise
it was measured on mostly static menu screens, from a checkpoint about 700
vsyncs after a cold boot with a fixed RTC. Expect other absolute numbers on
other machines and in other games; the ratios between modes are what carries
over.

Re-measure with the tests, which write these metrics into their JSON reports
([TESTS.md](TESTS.md)):

```sh
python3 agent/tests/test_game.py --scratch /path/to/scratch \
    --iso /path/to/game.iso --profile /path/to/profile.json
python3 agent/tests/test_step.py --scratch /path/to/scratch \
    --iso /path/to/game.iso --profile /path/to/profile.json --state /path/to/state.p2s
```

(`PCSX2_AGENT_BIOS_DIR` set; on macOS the scratch folder must be outside
`~/Documents`; without `--iso` and `--profile` the tests print SKIPPED.)

## Speed

| Mode | vsyncs/s | x real time | Notes |
|---|---|---|---|
| Free run (no capture) | 278 | 4.6 | |
| Free run, presentation **on** | 120 | 2.0 | the window presents at the display's refresh rate (120 Hz here) |
| Hash-only capture (14 regions, 36 MiB hashed per frame) | 236 | 3.9 | `contents: false` |
| 1,200 inline count probes armed | 237 | 4.0 | hash log identical to the free run |
| Capture, contents + fields, no state keyframes | 233 | 3.9 | |
| Capture, contents, state keyframe every 60 frames | 151 | 2.5 | each state clears the code caches (recompilation) |
| Capture, contents + fields, state every 60 | 152 | 2.5 | |
| Closed loop: `run {ticks:1}` + one memory read | 197 ticks/s | | |
| Closed loop: `run {ticks:1}` only | 212 ticks/s | | |

For scale: halting at a breakpoint every frame and reading through PINE (the
method without this layer) measured about 8.7 ticks/s on the same machine.

### Closed loop in gameplay: `step_ticks`

From a gameplay save state (the player moving, a 600-tick pad script), with
the host under heavy load from other work (load average 19 to 38):

| Pattern per tick | ticks/s | round trips |
|---|---|---|
| `pad_set` on a new TCP connection, PINE read, `run {ticks:1}`, PINE read, two more PINE reads | 74.9 | 6 |
| `step_ticks {pad, reads: 3 spans}` | 83.4 | 1 |
| bare `run {ticks:1}` (the ceiling for this scene and load) | 84.4 | 1 |

The client overhead per tick fell from about 1.5 ms to about 0.14 ms. In
gameplay under this load, emulation itself (about 12 ms per tick here)
dominates, so the gain is 11 %; on light scenes (about 200 ticks/s) the same
1.4 ms is about a quarter of each tick. With `hash: true` (the 14 default
regions, 36 MiB per tick) 600 ticks took 8.5 to 8.7 s (about 70 ticks/s), the
same as `run` + `hash_regions`.

## Frame store size and stalls

| Item | Value |
|---|---|
| Bytes per frame, contents, average | 58.6 KB with `keyframe_every: 60` |
| ... of which delta frames | 4.8 KB each (EE RAM about 15 dirty pages of 8,192; IOP RAM about 11 of 512) |
| ... of which keyframes (all regions, raw, zstd level 1) | 3.2 MB each = 53 KB/frame at K=60, about 11 KB/frame at K=300 |
| Fields (512x224, 32-bit, one circuit, zstd level 1) | about 8 KB per frame on static screens (66.5 KB/frame in total) |
| State keyframe (.p2s, zstd level 1) | 3.7 MB |
| EE-thread stall per frame (contents) | p50 0.5-0.57 ms, p90 0.6 ms, p99 3.0-3.1 ms, max 4-13 ms (keyframe frames copy all pages) |
| EE-thread stall per frame (hash-only) | p50 0.54 ms, p99 0.59 ms, max 1.2 ms |
| Queue backpressure waits, dropped data | 0 and 0 in every run (`run.json`: `queue_wait_ms_total`, `dropped`) |

`capture_start` plans with higher figures than these (32 KiB per frame, 48 KiB
per field, a tenth of the regions per keyframe, 8 MiB per state) and a margin
of one half, because busy scenes write more ([API.md](API.md#the-disk-budget-of-a-capture-070)).

A 600-frame capture with fields and a state every 60 frames was about 40 MB
plus 10 states of about 3.7 MB. Scenes with more memory traffic and with
sound write more per frame.

## Rewind and access

| Operation | Time |
|---|---|
| `restore_frame` (load keyframe + replay up to 59 frames + verify each) | 0.16-0.25 s (keyframes every 60) |
| `restore_frame` to a keyframe exactly | 0.07 s (BIOS only) |
| Offline: one frame's 32 MiB EE RAM image (`pxfs`, Python 3.14) | 35-40 ms cold, about 5 ms for the next frame |
| `state_save` (download + zstd level 1 zip, synchronous) | about 150 ms, about 3.9 MB (BIOS only) |
| `state_load` | about 76 ms |
| `checkpoint_save` (in memory) | stall about 60-67 ms (includes the code-cache clear) + about 28 ms packing |
| `checkpoint_restore` | about 63-67 ms |
| `mem_read` 32 MiB as a blob over TCP | 45-53 ms |
| Arming 1,200 probes | 3.9 ms |
| Arming 2 probes (targeted invalidation) | 0.02 ms |
| `shutdown` (command to process exit) | about 0.5 s |

## Notes and advice

- **The emulator runs as x86_64 under Rosetta 2** in these numbers: the EE,
  IOP and VU recompilers are x86-64 code generators, and hashing uses the x86
  SIMD path translated by Rosetta. A native x86-64 host was not measured.
- **Presentation off** is the default and removes the display-refresh cap.
  GPU work is still submitted every 4 vsyncs, so memory stays flat over long
  runs.
- **Use the frame limiter only when you need real time.** The BIOS test runs
  with the limiter, so its capture rate (about 44 vsyncs/s) is not comparable
  with the table above.
- **State keyframes are the expensive part of a capture** (recompilation
  after each). For observation without rewind use `state_every: 0`; for long
  captures raise `keyframe_every` and `state_every` (random access stays
  cheap: each further frame from a cached image costs about 5 ms in Python).
- **Disk use is dominated by keyframes.**
- **Hash threads:** 4 by default (`hash_threads`). The compressor and the
  writer are one thread each; neither blocked the EE thread in these runs.
- **Closed loops:** one `step_ticks` per tick instead of separate pad, run
  and read requests; ask for `hash` only on the ticks you compare.
- **Memwatches** make every memory instruction its own block while armed:
  arm them for short windows.
- **SPU2 RAM** showed no dirty pages on silent screens; expect more during
  sound playback.
