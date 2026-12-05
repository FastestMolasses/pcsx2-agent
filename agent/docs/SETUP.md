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

Python 3.10 or newer. From the repository root:

```sh
python3 -m venv .venv && . .venv/bin/activate
pip install -e agent/python          # package pcsx2dbg; verified in a fresh virtualenv
python3 agent/tests/test_offline.py  # needs no emulator, a few seconds
```

Dependencies: none on Python 3.14+. Older Pythons get `zstandard` (frame stores
are zstd-compressed). Optional extras: `pip install -e 'agent/python[numpy]'`
(watch tables as arrays), `[verify]` (`xxhash`, re-checking stored page hashes),
`[windows]` (`psutil`, required on Windows).

The MCP server and the tests also run straight from a checkout without
installing anything (they add `agent/python` to the import path themselves).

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
| `PCSX2_AGENT_SCRATCH` | scratch base: every instance's data, logs and outputs | `<temp dir>/pcsx2-agent` |
| `PCSX2_AGENT_LOCK` | the run lock (a directory) shared by everything that runs the emulator | `<temp dir>/pcsx2-agent.lock` |
| `PCSX2_AGENT_SCRATCH_BASES` | more scratch bases for `sessions list` to scan (`os.pathsep` separated) | none |
| `PCSX2_AGENT_OWNER_LABEL` | the name recorded as a session's owner | the script's name |
| `PCSX2_AGENT_PROTECTED` | more folders that must never be used as scratch (`os.pathsep` separated) | PCSX2's own data folders are always protected |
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
every other key takes PCSX2's built-in default. That path is new in this
release and **unverified with an emulator** (the release machine had no BIOS
configured). The verified path is a full ini: run the built emulator once by
hand on a throw-away data folder, finish the first-run wizard, and use the ini
it wrote:

```sh
build-x64/pcsx2-qt/PCSX2.app/Contents/MacOS/PCSX2 -datapath /path/to/throwaway   # opens a window
export PCSX2_AGENT_INI=/path/to/throwaway/PCSX2/inis/PCSX2.ini
```

Settings that change emulation (EE/VU rounding and clamping, MTVU, cycle rate)
come from the base ini and are part of what "the same machine" means for exact
replays ([DETERMINISM.md](DETERMINISM.md)).

## 5. MCP server

The server is one file, standard library only, speaking MCP over stdio.

Claude Code, from the repository root (not run for this release, to leave the
release machine's configuration alone; the server's stdio handshake itself is
covered by `test_offline.py`):

```sh
claude mcp add pcsx2-agent \
  --env PCSX2_AGENT_BIOS_DIR=/path/to/your/bios-folder \
  -- python3 "$PWD/agent/mcp-server/pcsx2_agent_mcp.py"
```

Or a project `.mcp.json` (any MCP client that reads this format). Copy
[`../mcp.example.json`](../mcp.example.json); its paths are relative to the
folder the client starts the server in, so with this checkout as the project
root it works as is, and from another project replace the script path with the
path to your checkout:

```json
{
  "mcpServers": {
    "pcsx2-agent": {
      "command": "python3",
      "args": ["agent/mcp-server/pcsx2_agent_mcp.py"],
      "env": {
        "PCSX2_AGENT_BIOS_DIR": "path/to/your/bios-folder",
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
python3 agent/tests/test_offline.py            # profile, symbols, launcher refusals, MCP handshake
python3 agent/tests/test_sessions.py           # ownership rules, no emulator
python3 -m pcsx2dbg.sessions list              # nothing running, lock free
python3 agent/tests/test_bios.py --scratch "${TMPDIR:-/tmp}/pcsx2-agent-test"   # boots your BIOS hidden
```

The first three were run for this release (28/28 and 35/35 checks). The BIOS
test passed during development on macOS and was not re-run for the release; it
prints `SKIPPED: ...` when the emulator build or `PCSX2_AGENT_BIOS_DIR` is
missing. A first BIOS-only session by hand:

```python
from pcsx2dbg.launcher import Session, LaunchConfig
with Session() as s:
    c = s.launch("a", LaunchConfig(bios_only=True)).client()
    c.wait_vm(120)
    print(c.call("hello")["server"])                    # pcsx2-agentdebug
    print(c.call("run", until={"vsyncs": 120})["stop"])
```

Next: [PROFILES.md](PROFILES.md) for your game, then [AGENT_GUIDE.md](AGENT_GUIDE.md).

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
- **Windows**: `pip install psutil` (process ownership checks have no `ps`
  there). The window is started hidden. PINE listens on TCP there, so
  `pine_socket` is reported as none.
- Both: the "outside `~/Documents`" rule is macOS-only. Please report what
  works and what does not.
