# Building

The fork builds like upstream PCSX2; the agent layer adds no dependency. This
page gives the steps for a fresh machine and says, per platform, what was
actually built and run.

## Platform status

| Platform | Build | Run with the agent layer | Notes |
|---|---|---|---|
| macOS on Apple Silicon, x86_64 build under Rosetta 2 | **built** (this page's commands) | **run** (all test suites, during development) | the only verified platform |
| macOS on Intel, x86_64 | expected to work, unverified | unverified | same commands |
| Linux x86_64 | **builds in CI** (2026-12-05, Ubuntu 22.04, clang 17, GCC's standard library, no precompiled header): the whole emulator with the engine compiles and links, and upstream's unit tests pass, the fork's `agent_path_tests` among them. The engine's sources are also parsed by GCC 12 on every engine change. Nobody has built it by hand with these docs ([TESTS.md](TESTS.md#continuous-integration)) | **never run.** CI passes the emulator-free tests there (Python client, sessions, MCP handshake) but starts no emulator; the launcher starts the executable directly and needs a virtual X display for hidden runs | [SETUP.md](SETUP.md#linux-and-windows-unverified) |
| Windows x86_64 | **builds in CI** (2026-12-05, runner image windows-2025-vs2026, MSVC 19.52.37029.0 through CMake): the whole emulator with the engine compiles and links (946 build steps) and upstream's unit tests pass ("100% tests passed out of 2", the fork's `agent_path_tests` among them); two runs, on the commit before 0.8.0 and on the 0.8.0 engine ([TESTS.md](TESTS.md#continuous-integration)). Only the CMake build compiles the engine: the Visual Studio project files do not list its sources | **never run.** CI passes the emulator-free tests there; the launcher's hidden start-up window and the engine have not been run on Windows | [SETUP.md](SETUP.md#linux-and-windows-unverified) |
| Native arm64 (any OS) | not attempted | not available | the probes, ticks and memory watches live in the x86-64 recompilers |

"Run during development" means: the test suites in [TESTS.md](TESTS.md) passed
on that platform before the fork was generalized for release. On the current
base (PCSX2 v2.9.217) the dependencies and the tree were built from scratch
with the commands below, and the emulator-free tests, the BIOS-only suite and
the MCP suite were run on that build, and so were the game tests, with
one commercial game ([TESTS.md](TESTS.md) has the counts). If you verify another platform,
add a row and say what you ran ([CONTRIBUTING.md](CONTRIBUTING.md)).

All build products go into git-ignored folders (`/build*` is in the root
`.gitignore`): `build-deps-x64/`, `build-depswork/`, `build-x64/`. Nothing is
installed system-wide.

Disk space, as measured on the verified platform: the source tree about 130 MB
plus the repository history, the dependency prefix 142 MB (its build trees are
larger while the script runs, not measured, and are deleted at the end), the
emulator build folder about 400 MB (the app inside it 106 MB). Each session
adds a scratch folder: [SETUP.md](SETUP.md#disk-use-and-cleaning-up).

## macOS (x86_64, also on Apple Silicon)

On Apple Silicon everything runs natively on the arm64 host; the compiler
cross-builds x86_64 objects and the resulting app runs under Rosetta 2.

### 1. Prerequisites

- Xcode with the command-line tools (Xcode 27.2 was used), and git.
- CMake, Ninja, pkg-config, `nasm` (FFmpeg's x86 assembly) and Python 3.10 or
  newer, for example with Homebrew:
  `brew install cmake ninja pkg-config nasm python`. The machine these steps
  were run on already had the tools, so this line itself was never run there:
  CMake 4.4.0, Ninja 1.11.1 and Python 3.13 were used. macOS's own
  `/usr/bin/python3` is 3.9 and too old for the client.
- Apple Silicon: Rosetta 2 (`softwareupdate --install-rosetta`; it was
  already installed on that machine, so the command was not run).
- The **Metal Toolchain**: Xcode 26 and later ship the Metal shader compiler as
  a separate download.

  ```sh
  xcodebuild -showComponent MetalToolchain      # Status: installed?
  xcodebuild -downloadComponent MetalToolchain  # about 840 MB (run during development)
  ```

  After an Xcode update the component may need downloading again. Without it
  the build stops at the `.metal` files; see "Without the Metal Toolchain".

### 2. Clone

```sh
git clone https://github.com/FastestMolasses/pcsx2-agent.git pcsx2-agent
cd pcsx2-agent
git switch agent-debug                            # the fork's branch; `master` mirrors upstream PCSX2 and has no agent/ folder
```

`git switch` does nothing harmful when the clone already starts on
`agent-debug`. Do you have save states or recordings made with an earlier
base? Build that base's branch instead (`base/v2.9.114`; "Building an earlier
base" below).

### 3. Dependencies (about half an hour, once per base)

```sh
mkdir -p build-depswork
agent/scripts/build_deps_macos_x64.sh "$PWD/build-deps-x64" > build-depswork/deps.log 2>&1
# to leave cores free: PCSX2_AGENT_DEPS_JOBS=4 nice agent/scripts/build_deps_macos_x64.sh ...
```

The wrapper runs upstream's own
`.github/workflows/scripts/macos/build-dependencies.sh` (the script upstream's
CI uses for the x86_64 release) with two adjustments, and prints the exact diff
against upstream's script at the top of its output:

1. A clean `PATH` (Homebrew and the system only), so that stray tools elsewhere
   on the path cannot change the build.
2. Optional: `PCSX2_AGENT_DEPS_JOBS=<n>` sets the number of parallel compile
   jobs (upstream's script uses every core).

It downloads about 170 MiB of source archives from the projects' official
hosts (checked against upstream's SHA-256 list) and installs about 140 MB of
x86_64 libraries into `build-deps-x64/`: Qt 6.12.1, SDL 3.4.22, FFmpeg 9.0.1,
MoltenVK 1.4.1, shaderc and the rest of upstream's list. MoltenVK is built
with CMake, which fetches MoltenVK's own dependencies through CPM and keeps a
download cache in `~/.cache/CPM` (the one thing the script writes outside the
checkout). The archives and build trees under `build-depswork/` are deleted at
the end.

Run for the current base on an Apple M1 Pro (Xcode 27.2, macOS 27.3): 27
minutes with 4 jobs under `nice`, exit 0. With every core it is quicker
(about 21 minutes was measured for the previous base's list).

The prefix belongs to the base: upstream raises library versions now and then
(v2.9.114 used Qt 6.11.2 and SDL 3.4.18), and the emulator's Qt code follows.
After an upstream update, rebuild the prefix when upstream's script changed
([UPSTREAM_SYNC.md](UPSTREAM_SYNC.md)).

### 4. Configure and build (a few minutes)

These are the commands the current base was built with (CMake 4.4.0, Ninja
1.11.1, Xcode 27.2 on macOS 27.3; 1055 build steps, 4.3 minutes with
`nice ninja -C build-x64 -j4` on an Apple M1 Pro):

```sh
cmake -G Ninja -B build-x64 \
  -DCMAKE_PREFIX_PATH="$PWD/build-deps-x64" \
  -DCMAKE_BUILD_TYPE=Release \
  -DCMAKE_OSX_ARCHITECTURES=x86_64 \
  -DDISABLE_ADVANCE_SIMD=ON \
  -DCMAKE_INTERPROCEDURAL_OPTIMIZATION=OFF \
  -DUSE_LINKED_FFMPEG=ON .
ninja -C build-x64            # add -j4 to leave cores free
```

- Output: `build-x64/pcsx2-qt/PCSX2.app` (a `Mach-O 64-bit executable x86_64`
  inside). The Python launcher finds it there by itself; anywhere else, set
  `PCSX2_AGENT_APP`.
- The flags follow upstream's macOS x86-64 CI job, except Ninja instead of
  Make, precompiled headers on, and link-time optimization off (it makes every
  relink slow; turn it on with `-DCMAKE_INTERPROCEDURAL_OPTIMIZATION=ON` for a
  measured build).
- `DISABLE_ADVANCE_SIMD=ON` builds the multi-ISA variant (SSE4 baseline, AVX
  and AVX2 GS paths chosen at run time), like the official release.
- The last step runs `macdeployqt`, which prints `Codesign signing error ...`;
  that is expected (next section) and the build still exits 0.
- Upstream's game patches archive (`patches.zip`, downloaded by upstream's CI)
  is not fetched; the emulator logs that it is missing and runs without
  built-in patches. The launcher turns patches off anyway.

### 5. Signing

The build signs the bundle right after `macdeployqt` with
`agent/scripts/sign_app.sh` (CMake option `PCSX2_AGENT_SIGN_APP`, ON by
default): **ad-hoc** unless you set `PCSX2_AGENT_SIGN_IDENTITY`. Seen in the
current base's build: `sign_app: signed ad-hoc (attempt 1)`, and `codesign -dv` shows
`Signature=adhoc`. The script never fails the build.

Every ad-hoc signature is a new code identity, so macOS asks again for folder
permissions (for example `~/Documents`) after each rebuild; hidden, that
question blocks the emulator. Either keep scratch data and disc images outside
such folders (the launcher enforces this for scratch and copies a disc image
into scratch), or sign every build with one identity of your own:

```sh
export PCSX2_AGENT_SIGN_IDENTITY="<name of a code-signing certificate in your keychain>"
ninja -C build-x64            # or by hand: sh agent/scripts/sign_app.sh build-x64/pcsx2-qt/PCSX2.app
```

(The identity path was used during development. It was not run on the
current base: the builds recorded on this page are ad-hoc signed. A
self-signed code-signing certificate created in Keychain Access is enough;
signing does not need it to be trusted.)

Do not re-sign while an emulator from this bundle runs: macOS may kill a
process whose signature changed. Take the run lock for rebuilds
([SAFETY.md](SAFETY.md)).

### Without the Metal Toolchain

Configure with `-DPCSX2_AGENT_SKIP_METAL_SHADERS=ON` (a fork option, OFF by
default). It skips the `.metallib` files and makes Automatic, Software and Null
present through Vulkan (MoltenVK); the Metal renderer cannot start. The
software renderer's output (the pixels in GS memory, which the agent tools
read) does not depend on the presentation device. Used during development
before the toolchain was installed; not run on the current base, whose build
used the Metal Toolchain.

### Rebuilding

- After an Xcode update every precompiled-header user can fail with
  `PCH file ... built from a different branch`. Delete the `cmake_pch.hxx.pch`
  files under `build-x64` (`find build-x64 -name '*.pch'`) and build again.
- The revision the build reports (`hello.emulator.rev`, `version.pcsx2_rev`,
  for example `v2.9.217-8-g4a851add8`) is written when CMake configures, not
  on every build: after new commits run `cmake -B build-x64 .` and then
  `ninja -C build-x64` if you want it current. `pcsx2_tag` is empty in fork
  builds, because the fork's commits sit on top of the upstream tag.
- While another agent's emulator runs from the bundle, do not relink: the last
  steps (link, `macdeployqt`, signing) write into `PCSX2.app`.

## Building an earlier base

A save state loads only in a build of the base that wrote it
([UPSTREAM_SYNC.md](UPSTREAM_SYNC.md), "Bases so far"), so each earlier base
is kept as a branch, for example `base/v2.9.114`. To build one next to the
current tree, use a second working tree and that branch's own copy of this
page (its dependency list differs):

```sh
git worktree add ../pcsx2-agent-v2.9.114 base/v2.9.114
cd ../pcsx2-agent-v2.9.114
# then steps 3 and 4 as agent/docs/BUILD.md in that tree says
```

Point `PCSX2_AGENT_APP` at the resulting `PCSX2.app` when you need the old
base. These commands were not run in this form: the build of `base/v2.9.114`
that exists was made in the main tree before the update and its build folder
was moved aside ([UPSTREAM_SYNC.md](UPSTREAM_SYNC.md), section 6).

## Linux and Windows (unverified)

Nobody has run this fork on Linux or Windows yet. CI
([TESTS.md](TESTS.md#continuous-integration)) builds the whole emulator on
Linux with clang through upstream's own build workflow (green on 2026-12-05)
and on Windows with MSVC through CMake (green on 2026-12-05; the emulator
was still never started on either); check the repository's Actions tab for
the latest result before you start. The
agent layer changes a handful of upstream files and adds portable C++ (BSD
sockets / Winsock, standard library), so upstream's instructions are the
starting point (on Windows use the CMake build: the Visual Studio projects do
not include the engine's sources):

- Linux: <https://github.com/PCSX2/pcsx2/wiki/10-Building-on-Linux>
- Windows: <https://github.com/PCSX2/pcsx2/wiki/12-Building-on-Windows>

Then point `PCSX2_AGENT_APP` at the built `pcsx2-qt` executable and read
[SETUP.md](SETUP.md#linux-and-windows-unverified). Known gaps from reading the
code, not from running it, are listed in [ROADMAP.md](ROADMAP.md). If the build
fails in `pcsx2/DebugTools/Agent*.cpp` or `DebugServer.cpp`, that is a bug in
this fork: open an issue on this fork's repository (not upstream's) with the
compiler output.

## Check the build

```sh
file build-x64/pcsx2-qt/PCSX2.app/Contents/MacOS/PCSX2     # Mach-O 64-bit executable x86_64
codesign -dv build-x64/pcsx2-qt/PCSX2.app 2>&1 | grep Signature
python3 agent/tests/test_offline.py                        # no emulator needed
```

Then supply your BIOS and run the BIOS tests: [SETUP.md](SETUP.md), [TESTS.md](TESTS.md).
