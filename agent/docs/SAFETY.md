# Safety: operating rules and how the tools enforce them

These rules hold for every agent and every script that drives the emulator,
whatever the game. Each section states the rule, then what the launcher
(`pcsx2dbg.launcher`, `pcsx2dbg.sessions`), the MCP bridge
(`agent/mcp-server/pcsx2_agent_mcp.py`) and the emulator do to enforce it, and
what remains your responsibility. Set-up is in [SETUP.md](SETUP.md); the legal
side is in [LEGAL.md](LEGAL.md).

Short form:

1. One emulator user at a time (the run lock).
2. Hidden windows unless the human asks.
3. Stop only sessions you started.
4. Never touch the human's own emulator data, save slots or memory cards.
5. Never leave an emulator running.
6. Never delete recordings or reference captures.
7. Big data comes back as file paths and summaries, never inline.
8. No disassembly or dumps of a game's code or data in repositories; nothing
   copyrighted is shipped.

## 1. One emulator user at a time

**Rule.** Emulator runs on one machine are serialised: while one agent or
script has emulators running, the others wait. One user may run several
instances at once (for A/B comparisons).

**Enforcement.**

- A launcher `Session` takes the **run lock** before it starts anything and
  holds it while any of its instances runs. The lock is a directory (created
  with `mkdir`, which is atomic): `PCSX2_AGENT_LOCK`, by default
  `<temp dir>/pcsx2-agent.lock`, one per user and machine.
- The lock holds `owner.json`: the holder's PID and start time, its label, a
  hash of the session token, the session id.
- A second session fails at once with `run lock held: <path> (... holder: pid
  N 'label' (alive))`, or waits up to `lock_wait` seconds
  (`Session(lock_wait=...)`).
- Only the holder removes the lock: `RunLock.release()` refuses a lock that
  another process holds, and a plain `rmdir` by anybody else fails because
  the directory is not empty.
- The MCP bridge is one session: it takes the lock at its first
  `pcsx2_launch` and releases it when its last instance has shut down.
- A helper process whose parent already holds the lock passes
  `Session(lock=None, held_lock=<path>)`: the lock is recorded but never
  released by the helper.

**Your part.** Do not remove a held lock. `python3 -m pcsx2dbg.sessions lock`
shows the holder; if it is alive, wait or ask its owner. A project whose tools
should share a private lock sets `PCSX2_AGENT_LOCK` for all of them; tools with
different lock paths do not exclude each other.

## 2. Hidden windows unless the human asks

**Rule.** Automated runs never put a window in front of the human and never
take keyboard or mouse focus. Show the window only when the human asks for it.

**Enforcement.**

- `visible` is false by default (`pcsx2_launch {visible}`,
  `LaunchConfig.visible`).
- macOS: the app is started with `open -g -j -n` (no activation, hidden, new
  instance) and System Events then hides the process. The emulator runs with
  `-nogui`.
- Windows: the process starts with a hidden start-up window (unverified).
- Linux: a hidden launch needs a virtual X display named by
  `PCSX2_AGENT_DISPLAY` (for example an `Xvfb` server); without it the launch
  is refused unless `visible` is set (unverified).
- The generated ini turns off host input sources (keyboard, mouse, SDL), drops
  the hotkeys, and disables pause on focus loss, the shutdown confirmation,
  the set-up wizard, the updater check, achievements and Discord presence.
  Host audio output is the null backend. None of this changes emulation.
- Presentation (copying frames to the window) is off by default; the picture
  is read with `pcsx2_gs` or from a capture instead.
- Instance options travel as environment variables, so an emulator binary
  that predates an option ignores it instead of showing an "Unknown
  parameter" dialog.

**Your part.** Never use screen control to drive the emulator. Input goes
through the pad tools.

## 3. Stop only sessions you started

**Rule.** Several agents may share a machine, the run lock and the scratch
folders. A PID taken from a process list may be somebody else's emulator.
Never `kill`, `pkill` or `killall` a PCSX2 process; stop sessions by session
id through the tools.

**Enforcement.**

- **Owner records.** Every `Session` writes
  `<scratch base>/<session id>.session.json` when it opens: the creating
  process (PID, start time, parent PID, a label, the command line), a hash of
  the session's token, the lock it holds, and every emulator it starts (PID,
  start time, DebugServer port, PINE slot). The record is removed at close. A
  pointer in `<temp dir>/pcsx2-sessions-registry` (`PCSX2_SESSIONS_REGISTRY`)
  lets `list` find records in any scratch base. The label is the script name,
  `PCSX2_AGENT_OWNER_LABEL`, or `Session(label=...)`.
- **Stops check ownership.** `Session.close()` and `Session.shutdown()` run
  only in the process that opened the session; a forked child is refused. A
  stop from another process needs the session id plus either the owner's
  process tree (the owner itself or a descendant) or the session's token
  (`Session.token`).
- **Targets are recorded, never guessed.** A stop signals only the PIDs
  recorded at launch, and only while their start time still matches, so a
  reused PID is safe. The `shutdown` command is sent only when the DebugServer
  on the recorded port reports the recorded PID.
- **The bridge.** `pcsx2_shutdown` acts only on instances this bridge
  launched. `pcsx2_attach` never shuts an attached emulator down, and
  `pcsx2_raw` refuses `shutdown` on one. `pcsx2_sessions` lists everybody's
  sessions but offers no way to stop another owner's.
- **The reaper is conservative.** It removes a session only when its owner
  process is dead and every emulator it recorded is gone, and then only the
  session's record and the disposable part of its scratch (section 6). An
  orphan (owner dead, emulator alive) stays: its lease ends it. `reap --locks`
  also removes a run lock whose holder is dead, but only while no recorded
  emulator is alive.

Commands (no emulator or game needed; run after `pip install -e agent/python`,
or prefix with `PYTHONPATH=agent/python`):

```sh
python3 -m pcsx2dbg.sessions list            # owner, age, emulator PIDs, alive; the lock's holder
python3 -m pcsx2dbg.sessions lock            # who holds the run lock
python3 -m pcsx2dbg.sessions reap --dry-run  # what the reaper would remove
python3 -m pcsx2dbg.sessions reap --locks    # dead owner and emulators gone only; also a dead holder's lock
python3 -m pcsx2dbg.sessions stop SESSION_ID --token TOKEN   # a session you own
python3 -m pcsx2dbg.sessions clean --dry-run # every leftover folder: owner, age, size, what it holds
python3 -m pcsx2dbg.sessions clean           # removes what is provably disposable, nothing else
```

MCP: `pcsx2_sessions {}` lists, `pcsx2_sessions {reap: true, dry_run: true}`
reports what a reap would remove, and `pcsx2_sessions {clean: true, dry_run:
true}` reports the leftovers. What these commands may delete is section 6.

**Your part.** If the emulator you need is not yours, ask its owner (the
label says who) or the human, or wait for its lease.

## 4. The human's own emulator data, save slots and memory cards

**Rule.** The human's PCSX2 data folders, save-state slots, memory cards and
BIOS files are never written. Everything an instance writes goes to one of
two trees of its own session: scratch (disposable: BIOS copies, the emulator's
data folder) or keep (the instance root: states, captures and other results,
which no tool deletes).

**Enforcement.**

- **Scratch data per instance.** Every launch builds a fresh data folder
  (passed as `-datapath`) under the scratch base: a copy of the BIOS folder
  (the BIOS writes its NVRAM files next to the image, so even the BIOS must
  be a copy), an ini whose every `[Folders]` entry points into the scratch
  tree, and empty save-state, memory-card, cache and log folders.
- **Sources are only read.** `PCSX2_AGENT_BIOS_DIR` and `PCSX2_AGENT_INI` are
  read, never written. The tests hash them before and after.
- **Protected folders.** The launcher refuses a scratch base inside the usual
  PCSX2 data folders (macOS `~/Library/Application Support/PCSX2`, Linux
  `$XDG_CONFIG_HOME/PCSX2` or `~/.config/PCSX2`, on Windows the `PCSX2` folder
  in the user's documents folder) and inside any folder listed in
  `PCSX2_AGENT_PROTECTED` (separated like `PATH`).
- **The write root.** The emulator refuses every file write (states,
  captures, tables, audio, call traces, fields, memory dumps) outside its
  instance root (`PCSX2_AGENTDBG_ROOT`, set by the launcher: a folder in the
  session's keep folder, section 6). Paths are
  normalised; `..`, a link that leads out, and a final component that is an
  existing symbolic link are rejected. Without a root, every write is
  refused.
- **Save states by path only.** The bridge refuses slot-based saves
  (`pcsx2_state` with `slot`). The generated ini turns off "save state on
  shutdown" and state backups, and removes the hotkeys.
- **Memory cards.** The instance's memory-card folder is in scratch and
  starts empty. `pcsx2_card` re-seats a card that the instance already has;
  it does not open any other card file.
- **macOS: scratch outside `~/Documents`.** macOS asks before an app may open
  files under `~/Documents`, and a hidden emulator blocks on that prompt. The
  launcher refuses a scratch base there. A disc image under `~/Documents` is
  cloned into the session folder (`clone_iso`; copy-on-write on APFS, removed
  when the session closes); a statefile or ELF there is copied into the
  instance's scratch folder. Other systems have no such rule.

**Your part.** Never point `bios_dir`, `ini`, `scratch` or an ini override at
a folder you are not allowed to change, never copy scratch files over the
human's cards or saves, and give a game a memory card only as a copy.

### Where a session's files are

A session writes two trees. They are separate so that everything the tools
may delete is in one and everything worth keeping is in the other.

```
<scratch base>/<session id>.session.json   the owner record (section 3)
<scratch base>/<session id>/               DISPOSABLE: one per Session (date-time-pid-random)
  iso-<name>                               a cloned disc image (macOS)
  <instance>/
    data/PCSX2/                            -datapath: inis/PCSX2.ini (generated), bios/ (copies),
                                           sstates/, memcards/, logs/, cache/, ...
    instance.json                          port, pid, PINE slot and socket, paths
    <copy of a statefile or ELF>           macOS only, when the original is under ~/Documents

<keep root>/<session id>/                  KEEPERS: never deleted by a tool (section 6)
  session.json                             who made this folder, when, with which instances
  <instance>/                              the write root: every file the emulator writes
  <instance>.log                           the emulator's log
  <instance>.stderr.log                    its standard error: the DebugServer's and the agent exit's own lines
  <instance>.json                          a copy of instance.json
```

The scratch base is `PCSX2_AGENT_SCRATCH`, by default `<temp dir>/pcsx2-agent`.
The keep root is `PCSX2_AGENT_KEEP` (`Session(keep_base=...)`, `pcsx2_launch
{keep}`), by default `<scratch base>/keep`. Both follow the same rules: outside
the protected folders, and on macOS outside `~/Documents`. Sessions made
before 0.7.0 have the write root inside the scratch folder
(`<session id>/<instance>/root/`, with `emulator.log` next to it); the
cleaning commands know that layout too.

## 5. Never leave an emulator running

**Rule.** When the work is done, or when the agent or script ends for any
reason, no emulator stays behind.

**Enforcement.**

- **Lease.** Each emulator exits by itself after `lease_s` seconds without a
  request (default 900), the same way as after the `shutdown` command. An
  orphaned emulator therefore ends without anybody killing it.
- **The bridge** shuts down every instance it launched when its input closes,
  when it receives SIGTERM, and at interpreter exit. While it lives it sends a
  heartbeat every minute, so the lease only matters once the bridge is gone.
- **Python.** `with Session() as s:` shuts every instance down and releases
  the lock when the block ends, also on an exception.
- **Shutdown sequence.** The `shutdown` command first (the VM shuts down,
  memory cards, captures and open files are closed, then the emulator exits,
  about 0.5 s; it shows no window and asks no question, and the emulator ends
  itself 10 s after the VM has shut down if the host has not exited). If the
  process is still alive after 20 s the launcher sends SIGTERM, then SIGKILL
  after 10 s more, to the recorded PID only. The command must come first: a
  SIGTERM during the VM's own shutdown can abort the emulator.
- **After a crash.** `python3 -m pcsx2dbg.sessions reap` clears the records
  and the disposable scratch of sessions whose owner is dead and whose
  emulators are gone; an emulator that outlived its owner is left to its
  lease.
- **Evidence.** The exit report of each instance has `clean_exit` and
  `alive_after`; `python3 -m pcsx2dbg.sessions list` shows what is alive.

**Your part.** Call `pcsx2_shutdown {all: true}` when you finish, and check
`pcsx2_sessions` if you are unsure.

## 6. Recordings and reference captures are never deleted

**Rule.** Captures, save states, input logs, tables, audio and pictures are
kept. No tool deletes them unless a human asked for exactly that, and no agent
does either. What a session needs only while it runs (the emulator's data
folder, the BIOS copies) is removed when the session ends.

### The design

**Two classes of files.**

| Class | What | Where |
|---|---|---|
| Disposable | the emulator's data folder (`data/`: the generated ini, the **BIOS copies** and their NVRAM, caches, logs, a memory card nothing was ever written to), `instance.json`, cloned disc images, the launcher's copies of a statefile or ELF | `<scratch base>/<session id>/` |
| Keeper | everything the emulator wrote because somebody asked: frame stores, save states, input logs, tables, call traces, pictures, GS dumps, audio, memory dumps; the emulator's log and `instance.json` of an instance that wrote any of these; reports a script put there | `<keep root>/<session id>/` |
| Keeper found in scratch | a memory card that holds data; anything in the emulator's own `sstates/`, `snaps/`, `videos/` or `textures/` folders; the write root of a session made before 0.7.0; any file the tools do not recognise | stays where it is |

**Keepers are written outside the disposable tree from the start.** The write
root of every instance is a folder under the keep root, so a capture is never
inside a folder that a cleaning command removes. The alternative, moving
keepers out when a session ends, was rejected because it has more ways to
lose data: a session that crashes never runs the move, so the reaper would
have to do it for a dead owner; a move across file systems is a copy and a
delete that can stop half-way or run out of disk; and until the move a
recording sits where `rm -r` of a scratch folder takes it. With keepers
outside from the start there is no step that can fail: ending a session
deletes only what was never worth keeping.

**Name the keep root for anything that must last.** The default keep root is
under the scratch base, which is in the temp directory by default, and an
operating system clears old files there by itself (macOS after about three
days without access; many Linux systems at every boot). Set `PCSX2_AGENT_KEEP`
to a durable folder of your project (on macOS not under `~/Documents`;
outside any repository that must stay free of game data), and the emulator
writes recordings straight into it.

**What deletes what.**

| Command | Removes | Never removes |
|---|---|---|
| `Session.close()`, `pcsx2_shutdown`, `sessions stop` | once the emulator is gone: the instance's disposable files (BIOS copies first), the session's disc-image clones, the owner record, and a keep folder nothing was written to | keepers, in the keep folder or in scratch |
| `sessions reap` | the same, for sessions whose owner is dead and whose emulators are gone | keepers; anything of a live or orphaned session |
| `sessions clean` | the same, for every leftover: closed and dead sessions, and scratch folders without a record (older versions left one per session) that no process uses and that are at least a minute old | keepers; anything of a live or orphaned session; a folder it does not recognise as a session |
| `sessions clean --session ID --delete-keepers` | that one ended session's keepers too, after printing each path and its size | anything of a live session; anything it cannot prove this fork made |

- **A session that still holds keepers in scratch is refused, not emptied.**
  The disposable files go; the keepers stay where they are with their record
  (`closed`), `sessions stop --rm-scratch` exits with status 3 and lists them,
  and `reap` and `clean` report them under `keepers`. Move them somewhere
  durable, or delete them with `--delete-keepers` if the human said so.
- **Deleting keepers takes an explicit flag and shows the list first.**
  `--delete-keepers` needs `--session` (one ended session at a time), prints
  every path with its size and the total before anything is deleted, and has
  no MCP equivalent. `--dry-run` prints the same list and deletes nothing.
- **Nothing is followed and nothing outside is touched.** Every deletion is
  checked against the real path of the scratch base or keep root it belongs
  to. A symbolic link is never followed: a link among disposable files is
  removed as a link, and a session folder or data folder that is itself a
  link is refused. A record is trusted only when it lies next to the folder
  it names; a keep folder only when it holds the `session.json` this fork
  wrote. Folders under `PCSX2_AGENT_PROTECTED`, the usual PCSX2 data folders,
  the home folder and the file-system root are always refused, as a scratch
  base, as a keep root and as a place to delete from.
- **A folder in use is left alone.** A scratch folder without a record is
  cleaned only when the process its `instance.json` names is gone (PID and
  start time), no running process was started with its data folder, and
  nothing in it changed during the last minute.
- **The emulator** has no command that deletes or truncates a recording:
  `capture_start` refuses a folder that exists and is not empty.

`sessions clean --dry-run` is also the answer to "what is on this disk": for
each leftover it prints the owner's label and PID, the age, the size and what
it holds (BIOS copies, emulator data, disc clones, keepers by kind), and for
each keep folder its size and contents.

### Disk footprint of a session

Measured on one machine (macOS, a BIOS boot; a game's data folder is about
the same size):

| What | Size | Lifetime |
|---|---|---|
| The BIOS copies (`data/PCSX2/bios/`) | the size of your BIOS folder (4 MB for one image; more with several) | removed when the instance shuts down |
| The rest of the data folder: two blank memory cards (8.3 MiB each), the generated ini, and a shader cache when a hardware renderer is used | 17 MB with the software renderer | removed when the instance shuts down |
| A cloned disc image | no extra space on APFS (a clone); the image's full size where the file system cannot clone | removed when the session closes |
| The emulator's log, `instance.json`, `session.json` | under 1 MB | removed at close when the instance wrote nothing else; kept with its keepers otherwise |
| Keepers | what you asked for: about 240 to 370 KB per captured frame on the BIOS and more with a game ([PERFORMANCE.md](PERFORMANCE.md)), a save state 5 to 30 MB, a field picture under 1 MB | until you move or delete them |

A session that is closed cleanly and wrote nothing therefore leaves nothing
behind. After a crash, `sessions reap` or `sessions clean` removes the same
files.

**Your part.** Tell the launcher where recordings belong (`PCSX2_AGENT_KEEP`)
or copy a recording that must last out of the default keep root, and write
new captures to new folders instead of clearing old ones. A single file
written to an existing path (a state, a table, a WAV) may be overwritten: use
new names. Keep folders hold data derived from the BIOS and the disc: never
commit or publish one. Do not delete under a scratch base or keep root by
hand while a session is listed as alive; use `sessions clean`.

## 7. Big data comes back as paths

**Rule.** Memory images, captures, tables, pictures and audio never travel
inline through the model's context.

**Enforcement.** Tools write such data to files under the instance root and
return the path with a short summary (sizes, hashes, counts). Inline payloads
are capped: 8 KiB per reply for most tools, 4 KiB for an inline memory read
(larger reads need `path`), 2 KiB for an inline frame-store read. Long lists
(probe lists, memwatch logs) take `path`, `since` and `max`.

## 8. Game code and data stay out of repositories

**Rule.** A game's code and data are its publisher's copyright. Do not paste
disassembly, memory dumps, frame-store contents, pictures or audio taken from
a game into a repository, a document, a commit message or an issue. Record
addresses, names and descriptions of behaviour instead.

**Enforcement and scope.**

- This repository ships no BIOS, no game, no game-derived data and no game
  knowledge: the human supplies their own BIOS dump and disc image, and a
  project supplies its own profile ([PROFILES.md](PROFILES.md)).
- `pcsx2_disassemble` exists for live debugging only; its description says
  so. Symbol tools read names and addresses only.
- Scratch folders hold copies of the BIOS and data derived from the disc
  (captures, states, fields, audio, dumps). Never commit a scratch folder.
- Licences and what may be redistributed: [LEGAL.md](LEGAL.md).

## Disk limits

A capture stops cleanly, recording its `stop_reason`, at `max_bytes` (8 GiB by
default), at `max_frames`, or when free disk space falls under the floor,
`min_free_gb` (2 GiB by default; `PCSX2_AGENT_MIN_FREE_GB` sets this machine's).
Before it starts, a capture that names `max_frames` is estimated and refused
if it would not fit above the floor with a margin; `capture_start {dry_run:
true}` reports the estimate and how many frames fit
([API.md](API.md#the-disk-budget-of-a-capture-070)). Typical sizes are in
[PERFORMANCE.md](PERFORMANCE.md).
