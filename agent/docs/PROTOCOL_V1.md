# DebugServer protocol v1 (and the fork's additions to it)

Behaviour-only reference: commands, replies and formats of the first-generation
debug commands. No emulator internals are needed to use it. The newer AgentDebug
(v2) commands share the same connection and are in [API.md](API.md); prefer them
for new work (`run`, `step_ticks`, `mem_read`, `memwatch_add`, ...).

**Provenance.** The v1 DebugServer was ported from PCSX2-MCP commit `fe9056c`,
which was written against PCSX2 v2.6.3. The fork keeps every v1 command and
reply **byte-compatible** with that server, so a client written for it keeps
working unchanged. Growth is additive: new commands, never changed bytes in an
existing reply. `agent/tests/v1_smoke.py --full` checks the structure of every
reply ([TESTS.md](TESTS.md)).

## Transport

- TCP, `127.0.0.1` only, port **21512** (listen backlog 2).
- `PCSX2_MCP_PORT=<n>` (fork addition) picks another port, for parallel
  instances. `PCSX2_NO_MCP=1` disables the server entirely (A/B speed tests).
- The server starts when the emulator's CPU thread initialises (before any VM
  exists) and stops when it shuts down. Expect a short window after process
  start where connects are refused; retry.
- Newline-delimited JSON. Each request line gets exactly one reply line, in
  order, on the same connection. Nothing is sent unsolicited. Each connection
  has its own thread; pipelining many lines in one send is supported.

## Request parsing (the flat v1 parser)

- One flat object per line. Values: strings, booleans, numbers. Nested arrays
  and objects are not supported.
- Numbers may be bare hex (`"address":0x200010`, not valid JSON; the address is
  a placeholder). A number
  parameter also accepts a string, `"0x..."` or decimal.
- `cpu`: `"ee"` (default), or `"iop"` / `"r3000"` / `"IOP"`.

## Replies

- Success `{"ok":true,...}`, failure `{"ok":false,"error":"..."}`.
- 32-bit values: `"0x%08x"` (lower case). 128-bit register values: 32 lower-case
  hex digits, no prefix, most significant word first.
- Key order is significant and stable.
- Unknown `cmd` (for example `{"cmd":"help"}`):
  `{"ok":false,"error":"Unknown command: help","available_commands":[...]}`.
  The list is exactly the v1 list below (it omits `get_backtrace`, as v1 did).
  Fork commands are discovered with `capabilities`.
- **Timing (fork change, bytes unchanged):** commands that change state
  (`set_/remove_breakpoint`, `set_/remove_memcheck`, `list_breakpoints`,
  `list_memchecks`, `clear_breakpoints`, `pause`, `resume`, `step`,
  `step_over`, `write_memory`) run on the emulator's CPU thread. While the VM
  is paused they answer at once; while it runs, each waits for the next vsync
  (up to about one frame). Arm many breakpoints while paused.
- **No VM (fork change, only reachable before boot or after shutdown):**
  commands that read or change guest state reply `{"ok":false,"error":"no VM"}`:
  `read_registers`, `write_register`, `set_pc`, `read_memory`, `write_memory`,
  `read_string`, `disassemble`, `evaluate`, `pause`, `resume`, `step`,
  `step_over`, `get_threads`, `get_modules`, `get_backtrace`. `status`,
  breakpoint/memcheck, pad and watch commands work without a VM, as before.

## v1 commands

| Command (params) | Reply (key order) | Notes |
|---|---|---|
| `status` | `{"ok":true,"data":{"alive":B,"paused":B,"pc":"0x..","cycles":N}}` | `cycles` = low 32 bits of the EE cycle counter (wraps about every 14.56 s of emulated time; 294.912 MHz). `paused` is the VM state; see `pause` for when it is exact. |
| `read_registers` (`category` -1 = all, or n) | `{"ok":true,"data":{<Cat>:{"size","count","regs":[{"name","value","display"}]},...,"pc","hi","lo"}}` | EE categories in order: `GPR`, `CP0`, `FPR`, `FCR`, `VU0f`, `VU0i`, `GS`; IOP: `GPR`. |
| `write_register` (`category`, `index`, `value`) | `{"ok":true}` | `value` must be a **string** of up to 32 hex digits (`0x` optional). A number becomes `"0"`. |
| `set_pc` (`value`) | `{"ok":true,"pc":"0x.."}` | |
| `read_memory` (`address`, `length` <= 65536, default 256) | `{"ok":true,"address","length","hex"}` | Byte-wise; unreadable bytes read as `00` with no error. EE hardware registers are not reachable this way. |
| `write_memory` (`address`, `data` hex) | `{"ok":true,"written":n}` | Byte-wise to RAM-backed pages; writes elsewhere are dropped silently but still counted. Fork: the writes run on the emulator's CPU thread, so the reply comes at once while paused but only after the next vsync while running (writing a page that holds recompiled code from the client thread crashed the emulator). |
| `read_string` (`address`, `max_length` <= 4096, default 256) | `{"ok":true,"string","length"}` | |
| `disassemble` (`address`, `count` <= 500, default 20, `simplify` default true) | `{"ok":true,"instructions":[{"address","opcode","disasm"}]}` | For interactive debugging. The output is the running program's code: read [LEGAL.md](LEGAL.md) before storing or publishing it. |
| `evaluate` (`expression`) | `{"ok":true,"result":u64,"hex":"0x.."}` or `{"ok":false,"error"}` | Register names and symbols are accepted. |
| `set_breakpoint` (`address`, `temporary`, `enabled`, `condition`, `description`) | `{"ok":true,"address":"0x.."}` | An invalid condition is ignored silently. |
| `remove_breakpoint` (`address`) | `{"ok":true}` | |
| `set_memcheck` (`address`, `end` = address+4, `type` read/write/readwrite/access/onchange, `action` break/log/both, `condition`, `description`) | `{"ok":true,"start","end"}` | See "Memcheck actions" below. |
| `remove_memcheck` (`address`, `end`) | `{"ok":true}` | |
| `list_breakpoints` | `{"ok":true,"breakpoints":[{"address","enabled","temporary","stepping","has_condition","condition"?,"description"?}]}` | |
| `list_memchecks` | `{"ok":true,"memchecks":[{"start","end","hits","last_pc","last_addr","description"?}]}` | `hits` is monotonic (total hits). |
| `pause` | `{"ok":true,"pc":"0x.."}` | The pause lands at the next vsync start. Fork: the reply waits until it has landed (at most about one frame while running), so `pc` is the halted PC. On this base `status.paused` turns true as soon as a pause is *requested*, so after an asynchronous pause from elsewhere (`watch_change`) it can be true up to a frame early; after a breakpoint hit it is exact. |
| `resume` | `{"ok":true}` | Skips a breakpoint at the current PC once. |
| `step` | `{"ok":true,"old_pc","new_pc","disasm","in_bios","opcode"}` | Temporary breakpoint at pc+4, waits up to 5 s. Not branch-aware. |
| `step_over` | `{"ok":true,"old_pc","new_pc","disasm","in_bios"}` | pc+8 after a call, else pc+4; waits up to 10 s. |
| `get_threads` | `{"ok":true,"threads":[{"id","pc","status","wait_type"}]}` | |
| `get_modules` | `{"ok":true,"modules":[{"name","version"}]}` | IOP modules (`cpu:"iop"`). |
| `get_backtrace` (`max_frames` <= 128, default 32) | `{"ok":true,"frame_count","frames":[{"entry","pc","sp","stack_size","disasm"}]}` | |
| `is_valid_address` (`address`) | `{"ok":true,"valid":B}` | |
| `clear_breakpoints` | `{"ok":true}` | Clears breakpoints **and** memchecks. |
| `pad_set` (`buttons`, `lx`, `ly`, `rx`, `ry` default `0x7f`, `port`, `clear`) | `{"ok":true,"holding":true,"buttons":"0x..","lx","ly","rx","ry","note"}`; with `clear`: `{"ok":true,"holding":false,"note"}` | Applied at every vsync, DualShock 2 only; writes all 16 buttons and both sticks. `clear` sends one neutral release frame, then returns control to host input. |
| `pad_press` (`buttons`, `frames` 1..3600 default 12, sticks, `port`) | `{"ok":true,"buttons","frames","note"}` | ORed over the hold for N vsyncs. |
| `watch_change` (`address`, `size` 1/2/4, `interval_ms` 1..1000 default 5, `description`) | `{"ok":true,"id","address","size","interval_ms","note"}`, or `{"ok":false,"error":"Too many watches (max 64)"}` | Host-thread poller; on change it pauses the VM asynchronously (near the write, not on it). |
| `watch_list` | `{"ok":true,"watches":[{"id","cpu","address","size","interval_ms","armed","value"?,"triggered","change_count","old_value"?,"new_value"?,"cycle"?,"description"?}]}` | |
| `watch_clear` (`id`, omit for all) | `{"ok":true,"removed":n}` | |

Button mask (libpad order): SELECT `0x0001`, L3 `0x0002`, R3 `0x0004`,
START `0x0008`, UP `0x0010`, RIGHT `0x0020`, DOWN `0x0040`, LEFT `0x0080`,
L2 `0x0100`, R2 `0x0200`, L1 `0x0400`, R1 `0x0800`, TRIANGLE `0x1000`,
CIRCLE `0x2000`, CROSS `0x4000`, SQUARE `0x8000`.

### Memcheck actions

| `action` | Original v1 server (PCSX2 v2.6.3) | This fork |
|---|---|---|
| `break` (default) | halt on hit | halt on hit (unchanged) |
| `log` | **did nothing** (the x86 recompiler never called log-only checks) | counts and logs every hit to the emulator log, **never halts** |
| `both` | halt on hit | logs the hit and halts |

## Fork additions

The AgentDebug (v2) commands share this connection; they are documented in
[API.md](API.md). A v1 command's reply never changes. While an input
timeline or a frame-store replay owns the pad, `pad_set`/`pad_press` reply as
before but are not applied.

The v2 command `step_ticks` ([API.md](API.md)) sets the same hold that `pad_set`
sets, in the same request as the run that follows, and refuses a running VM:
a closed-loop driver needs no `pad_set` on a second connection any more. It is
unrelated to the v1 `step` (one instruction).

### `version`

```
{"cmd":"version"}
{"ok":true,"server":"pcsx2-agentdebug","server_version":"0.5.0","protocol":1,
 "pcsx2_tag":"v2.9.114","pcsx2_rev":"...","pcsx2_hash":"...","pcsx2_date":"...",
 "arch":"x86_64","build_type":"Release"}
```

`arch` is the emulator binary's architecture (an `x86_64` build runs under
Rosetta 2 on Apple Silicon). `protocol` is 1 here; the v2 `hello` reports 2.
Check `server` to recognise this fork: the original v1 server has no `version`
command and answers it with the unknown-command reply.

### `capabilities`

The `version` fields, then:

- `port`, `vm` (whether a VM exists now);
- `commands` (everything this build answers), `v1_commands`, `fork_commands`
  (the fork's additions, including every AgentDebug v2 command:
  [API.md](API.md));
- `cpu`: `ee`, `iop`, `vu0`, `vu1` = `"recompiler"` or `"interpreter"`, `mtvu`;
- `features`: `ee_breakpoints` / `iop_breakpoints` (whether breakpoints and
  memchecks actually fire on the current backend; see below), `memcheck_log`,
  `pad_inject`, `watch_change`, `cycles_bits` (32), `protocol_v2`, `probes`,
  `frame_store`, `audio_tap`;
- `pine`: `enabled`, `slot`.

**Breakpoints need a backend that checks them.** The x86 recompilers compile
the checks in. The interpreters check them only in Debug/Devel builds, so a
Release build running the interpreter (any arm64 build of upstream PCSX2, or an
x86_64 build with the recompiler switched off) silently ignores breakpoints,
memchecks and `step`. Read `features.ee_breakpoints` before relying on them.

## PINE (unchanged upstream component)

Enabled by `[EmuCore] EnablePINE = true`. macOS: Unix socket
`$TMPDIR/pcsx2.sock` for the default slot 28011, else
`$TMPDIR/pcsx2.sock.<slot>`; Linux: the same names under `$XDG_RUNTIME_DIR` (or
`/tmp`); Windows: TCP port `<slot>`. On this base, PINE memory reads and writes
reach RAM-backed pages only; hardware registers (DMAC, GIF) read as 0 through
PINE (they did not in PCSX2 v2.6.3). Use the v2 `mem_read` on `ee_hw` instead.
