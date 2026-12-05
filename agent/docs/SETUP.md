# Setup

What you need besides the emulator build ([BUILD.md](BUILD.md)): your own BIOS,
your own game, the Python client, and (for agents) the MCP server registration.
Nothing copyrighted ships with this repository ([LEGAL.md](LEGAL.md)).

## 1. Your BIOS

Dump the BIOS from your own PlayStation 2 (PCSX2's guide:
<https://pcsx2.net/docs/setup/bios>). Put the dump's files in a folder that the
tools only ever read, and name it:

```sh
export PCSX2_AGENT_BIOS_DIR=/path/to/your/bios-folder
```

The launcher copies that folder into each instance's scratch data and never
writes to it. There is no default: without it a launch is refused with a
message naming the variable. It may be the BIOS folder of your normal PCSX2
installation (it is only read), but nothing else of that installation is ever
used.

What belongs in the folder: the BIOS image itself (a file of 4 to 8 MiB,
usually `.bin`) and, when your dump has them, its companion files with the
same name (`.rom1`, `.rom2`, `.nvm`, `.mec`). Every regular file at the top of
the folder is copied; subfolders are not. Which image boots: the one the base
ini names in `[Filenames] BIOS` when that file is in the folder; otherwise (and
always with the generated minimal ini) PCSX2 takes the first file in the
folder that it recognizes as a PS2 BIOS, in the order the file system lists
them. So keep one image per folder, or name it in a base ini. The instance's
`emulator.log` says which one was used (`Using BIOS '...'`). Without an `.nvm`
file each instance starts with the console's settings unset, as PCSX2 creates
a fresh one in scratch.

## 2. Your game

Use a disc image made from a disc you own (PCSX2's guide:
<https://pcsx2.net/docs/setup/dumping>). Pass its path at launch
(`pcsx2_launch {iso}`, `LaunchConfig(iso=...)`, the tests' `--iso` or
`PCSX2_AGENT_ISO`). It is opened read-only. On macOS, an image under
`~/Documents` is cloned into scratch first, because macOS asks before a rebuilt
app may open files there and a hidden app blocks on that question.

Each game needs a small **profile** so the tools know where its main loop is:
[PROFILES.md](PROFILES.md).

## 3. Python client

Python 3.10 or newer (`python3 --version`; macOS's own `/usr/bin/python3` is
3.9, so install a newer one first, for example `brew install python`). From
the repository root, into a virtual environment in `agent/.venv` (a git-ignored
place):

```sh
python3 -m venv agent/.venv
agent/.venv/bin/pip install -e agent/python          # package pcsx2dbg
agent/.venv/bin/python agent/tests/test_offline.py   # needs no emulator, a few seconds
```

Run on the current base with Python 3.13: the install pulls `zstandard` from
PyPI, and `test_offline.py` passed with that interpreter (it is run with Python 3.14 since). Use
`agent/.venv/bin/python` wherever these docs write `python3`, or activate the
environment (`. agent/.venv/bin/activate`) so that `python3` is that one.

Dependencies: none on Python 3.14+. Older Pythons get `zstandard` (frame stores
are zstd-compressed). Optional extras: `pip install -e 'agent/python[numpy]'`
(watch tables as arrays) and `[verify]` (`xxhash`, for re-checking stored page
hashes; the system's libxxhash is used when the package is absent).
On Windows the package also pulls `psutil` (the process ownership checks have
no `ps` there); the `[windows]` extra of earlier instructions still works.

The MCP server and the tests also run straight from a checkout without
installing anything (they add `agent/python` to the import path themselves),
but only with a Python of 3.10 or newer, and on Python older than 3.14
frame-store queries then need the `zstandard` package or the `zstd`
command-line tool. Registering the server with the virtual environment's
interpreter (section 5) avoids both problems.

## 4. Environment

All client-side settings are environment variables (or the matching launch
argument). Only the BIOS folder is required.

| Variable | Meaning | Default |
|---|---|---|
| `PCSX2_AGENT_BIOS_DIR` | folder with your BIOS dump (read-only) | none: required |
| `PCSX2_AGENT_APP` | the emulator: a `.app` bundle (macOS) or the executable | the first usual build output in this checkout (`build-x64/pcsx2-qt/PCSX2.app`, `build/...`) |
| `PCSX2_AGENT_INI` | a base `PCSX2.ini` to start from (read-only) | a minimal generated one (see below) |
| `PCSX2_AGENT_PROFILE` | the per-game profile JSON | none |
| `PCSX2_AGENT_ISO` | disc image for the game tests | none |
| `PCSX2_AGENT_SCRATCH` | scratch base: every instance's disposable data folder (generated ini, BIOS copies), removed when the instance shuts down | `<temp dir>/pcsx2-agent` |
| `PCSX2_AGENT_KEEP` | keep root: what the emulator writes on request (captures, states, tables, pictures, audio) and its log, under `<keep root>/<session id>/<instance>`; never deleted by a tool. Name a durable folder here for recordings that must last (macOS: not under `~/Documents`) | `<scratch base>/keep` |
| `PCSX2_AGENT_RETAIN_SCRATCH` | `1`: keep each instance's data folder after shutdown (minus the BIOS copies), for debugging; `sessions clean` removes it later | off |
| `PCSX2_AGENT_LOCK` | the run lock (a directory) shared by everything that runs the emulator | `<temp dir>/pcsx2-agent.lock` |
| `PCSX2_AGENT_SCRATCH_BASES` | more scratch bases for `sessions list` to scan (`os.pathsep` separated) | none |
| `PCSX2_AGENT_MIN_FREE_GB` | this machine's free-disk floor for captures, in GiB: the Python client and the MCP bridge add it to a `capture_start` that names no `min_free_gb` | the engine's own default, 2 |
| `PCSX2_AGENT_REPLY_SLACK_S` | MCP bridge: how long past a tool's `timeout_s` it waits for the reply before it reports the emulator as busy | 30 |
| `PCSX2_AGENT_OWNER_LABEL` | the name recorded as a session's owner | the script's name |
| `PCSX2_AGENT_PROTECTED` | more folders that must never be used as scratch or keep root and never deleted from (`os.pathsep` separated) | PCSX2's own data folders are always protected |
| `PCSX2_AGENT_DISPLAY` | Linux: X display of a virtual server for hidden runs | none |
| `PCSX2_AGENT_SIGN_IDENTITY` | macOS build: code-signing identity ([BUILD.md](BUILD.md#5-signing)) | ad-hoc |

`<temp dir>` is the per-user temporary folder (`$TMPDIR`, `%TEMP%`). If several
tools or agents of one project run the emulator, give them all the same
`PCSX2_AGENT_LOCK` so they take turns ([SAFETY.md](SAFETY.md)).

The emulator itself reads `PCSX2_MCP_PORT`, `PCSX2_AGENTDBG_ROOT`,
`PCSX2_AGENTDBG_LEASE`, `PCSX2_AGENTDBG_NOPRESENT`,
`PCSX2_AGENTDBG_UPSTREAM_BLOCKS` and `PCSX2_NO_MCP`; the launcher sets them per
instance ([API.md](API.md)).

### The base ini

Every instance runs on its own data folder with a `PCSX2.ini` the launcher
writes: your base ini (or a minimal one) with the folders pointed into scratch
and the settings an unattended run needs (software renderer by default, no
host input devices, no hotkeys, no patches, no updater, no achievements, null
audio output, PINE on its own slot).

Without `PCSX2_AGENT_INI` the base is one line (`[UI] SettingsVersion = 1`) and
every other key takes PCSX2's built-in default. The BIOS-only suite and the
MCP suite pass on that path on the current base (macOS, 131/131 and 22/22),
and so do the game tests with one commercial game. If a game misbehaves
on it, the other path is a full ini: run the built emulator once by hand on a throw-away data
folder, finish the first-run wizard, and use the ini it wrote:

```sh
build-x64/pcsx2-qt/PCSX2.app/Contents/MacOS/PCSX2 -datapath /path/to/throwaway   # opens a window
export PCSX2_AGENT_INI=/path/to/throwaway/PCSX2/inis/PCSX2.ini
```

Settings that change emulation (EE/VU rounding and clamping, MTVU, cycle rate)
come from the base ini and are part of what "the same machine" means for exact
replays ([DETERMINISM.md](DETERMINISM.md)).

## 5. MCP server

The server is one file, standard library only, speaking MCP over stdio.

Claude Code, from the repository root. The server gets its settings from its
own environment, so pass them with `--env`: a variable exported in your shell
does not reach a server the client starts. Use the virtual environment's
interpreter from section 3:

```sh
claude mcp add pcsx2-agent \
  --env PCSX2_AGENT_BIOS_DIR=/path/to/your/bios-folder \
  --env PCSX2_AGENT_LOCK=/path/to/one/shared/pcsx2-agent.lock \
  -- "$PWD/agent/.venv/bin/python" "$PWD/agent/mcp-server/pcsx2_agent_mcp.py"
```

`PCSX2_AGENT_LOCK` is the run lock: everything on the machine that starts an
emulator (this server, your scripts, the tests, other agents) must name the
same path, or two of them will run at once. Leave the line out only if nothing
else sets it either (all then share the default, `<temp dir>/pcsx2-agent.lock`).

(The `claude mcp add` command itself was not run for this page, to leave the
build machine's configuration alone; the same server started with the virtual
environment's interpreter passes the stdio handshake in `test_offline.py`.)

Or a project `.mcp.json` (any MCP client that reads this format). Copy
[`../mcp.example.json`](../mcp.example.json); its paths are relative to the
folder the client starts the server in, so with this checkout as the project
root it works as is, and from another project replace the script path with the
path to your checkout:

```json
{
  "mcpServers": {
    "pcsx2-agent": {
      "command": "agent/.venv/bin/python",
      "args": ["agent/mcp-server/pcsx2_agent_mcp.py"],
      "env": {
        "PCSX2_AGENT_BIOS_DIR": "path/to/your/bios-folder",
        "PCSX2_AGENT_LOCK": "path/to/one/shared/pcsx2-agent.lock",
        "PCSX2_AGENT_PROFILE": "path/to/your/game-profile.json"
      }
    }
  }
}
```

The server's instructions and its `pcsx2_help` tool (also the resources
`pcsx2://docs/<topic>`) carry these docs, so an agent connected to it needs no
other entry point. Tool reference: [MCP_TOOLS.md](MCP_TOOLS.md).

## 6. First-run check

```sh
. agent/.venv/bin/activate                     # so that python3 is the environment's
export PCSX2_AGENT_BIOS_DIR=/path/to/your/bios-folder
python3 agent/tests/test_offline.py            # profile, symbols, launcher refusals, MCP handshake
python3 agent/tests/test_sessions.py --scratch "${TMPDIR:-/tmp}/pcsx2-agent-sessions-test"   # ownership rules, no emulator
python3 -m pcsx2dbg.sessions list              # nothing running, lock free
python3 agent/tests/test_bios.py --scratch "${TMPDIR:-/tmp}/pcsx2-agent-test"   # boots your BIOS hidden, about 80 s
```

All of these were run on the current base on macOS (59/59, 35/35, and the BIOS
test 131/131). The BIOS test prints `SKIPPED: ...` when the emulator build or
`PCSX2_AGENT_BIOS_DIR` is missing. Each `--scratch` folder must not exist yet;
delete them afterwards (next section). A first BIOS-only session by hand:

```python
from pcsx2dbg.launcher import Session, LaunchConfig
with Session() as s:
    c = s.launch("a", LaunchConfig(bios_only=True)).client()
    c.wait_vm(120)
    print(c.call("hello")["server"])                    # pcsx2-agentdebug
    print(c.call("run", until={"vsyncs": 120})["stop"])
```

Next: [PROFILES.md](PROFILES.md) for your game, then [AGENT_GUIDE.md](AGENT_GUIDE.md).

## Disk use and cleaning up

Besides the checkout and the builds ([BUILD.md](BUILD.md)), a session writes
two folders ([SAFETY.md](SAFETY.md#where-a-sessions-files-are)):

- **Scratch** (`PCSX2_AGENT_SCRATCH`, default `<temp dir>/pcsx2-agent`; the
  tests use their `--scratch`): the emulator's data folder with a **copy of
  your BIOS**, about 21 MB per running instance with one BIOS image and the
  software renderer. It is removed when the instance shuts down.
- **Keep** (`PCSX2_AGENT_KEEP`, default `<scratch base>/keep`): what you asked
  the emulator to write, and its log. A frame-store capture added 240 to
  370 KB per frame on the BIOS, and a game adds more. No tool deletes it. A
  session that wrote nothing leaves no folder at all.

The default keep root is in the temp directory, which the operating system
clears by itself after some days or at boot. Point `PCSX2_AGENT_KEEP` at a
durable folder for recordings you rely on.

```sh
python3 -m pcsx2dbg.sessions list              # live sessions and the lock's holder
python3 -m pcsx2dbg.sessions clean --dry-run   # every leftover: owner, age, size, what it holds
python3 -m pcsx2dbg.sessions clean             # removes what is provably disposable (BIOS copies, emulator data)
python3 -m pcsx2dbg.sessions reap              # the same for sessions whose owner died, plus their records
```

`clean` also deals with what earlier versions left behind (one scratch folder
per session, each with a BIOS copy): it removes their data folders and keeps
whatever they recorded. Keepers go only when you say so, one ended session at
a time, after the list of paths and sizes is printed:

```sh
python3 -m pcsx2dbg.sessions clean --session SESSION_ID --delete-keepers --dry-run
python3 -m pcsx2dbg.sessions clean --session SESSION_ID --delete-keepers
```

Do not delete under a scratch base or keep root by hand while any session is
listed as alive, and do not publish either folder (they hold data from your
BIOS and your game, [LEGAL.md](LEGAL.md)).

## Linux and Windows (unverified)

The launcher has code paths for both; nobody has run them.

- **Linux**: the launcher starts the executable directly. A hidden run needs a
  virtual X display that you start yourself, named by `PCSX2_AGENT_DISPLAY`:

  ```sh
  Xvfb :99 -screen 0 1280x1024x24 &
  export PCSX2_AGENT_DISPLAY=:99
  ```

  Without it a hidden launch is refused with a message saying so;
  `visible=True` shows the window instead (only when the human asked for it).
- **Windows**: `pip install -e agent/python` brings `psutil` (process
  ownership checks have no `ps` there); running from a checkout without
  installing needs `pip install psutil`. The emulator-free tests pass there
  in CI ([TESTS.md](TESTS.md#continuous-integration)); launching an emulator
  does not run in CI. The window is started hidden. PINE listens on TCP there, so
  `pine_socket` is reported as none.
- Both: the "outside `~/Documents`" rule is macOS-only. If you try either
  system, open an issue on this fork's repository (not upstream's) saying what
  works and what does not.
