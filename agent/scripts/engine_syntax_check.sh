#!/bin/sh
# SPDX-FileCopyrightText: 2026 PCSX2 agent-debug fork contributors
# SPDX-License-Identifier: GPL-3.0+
#
# Parse (no code generation, no link) every translation unit of the fork's
# engine and every upstream file that carries a fork hook, with one compiler
# and without precompiled headers. Run from the repository root:
#
#   agent/scripts/engine_syntax_check.sh clang++-15            # Linux: all files
#   agent/scripts/engine_syntax_check.sh g++-12 pcsx2/DebugTools/AgentCore.cpp
#
# Needs only system headers for zstd, zlib, libzip, lz4, X11 and Wayland; every
# other header comes from the checkout. The flags are the ones upstream's Linux
# job compiles pcsx2/ with (minus optimisation). Exit status 1 when any file
# fails; every file is tried, so one run lists all errors.
#
# Environment: ENGINE_SYNTAX_FLAGS adds compiler options (for example
# "-isystem /path/to/deps/include" where the libraries are not system-wide).
set -u

cxx="${1:?usage: $0 COMPILER [files...]}"
shift
if [ "$#" -gt 0 ]; then
  files="$*"
else
  # the engine, then the upstream files with a hook (they carry the marker)
  files="$(ls pcsx2/DebugTools/Agent*.cpp pcsx2/DebugTools/DebugServer.cpp)
$(grep -rl --include='*.cpp' 'agent-debug fork' pcsx2 | grep -v '^pcsx2/DebugTools/' | sort)"
fi

inc=""
for d in 3rdparty/xbyak pcsx2 3rdparty/glad/include 3rdparty/vulkan/include \
         3rdparty/zydis/dependencies/zycore/include 3rdparty/zydis/include 3rdparty/include . \
         3rdparty/fast_float/include 3rdparty/imgui/include 3rdparty/libchdr/include \
         3rdparty/rcheevos/include 3rdparty/discord-rpc/include 3rdparty/rapidjson/include \
         3rdparty/simpleini/include 3rdparty/freesurround/include 3rdparty/soundtouch/soundtouch \
         3rdparty/lzma/include 3rdparty/demangler/include 3rdparty/ccc/src 3rdparty/fmt/include \
         3rdparty/cpuinfo/include 3rdparty/cubeb/include; do
  inc="$inc -I$d"
done
defs="-DCPUINFO_SUPPORTED_PLATFORM=1 -DENABLE_OPENGL -DENABLE_VULKAN -DMULTI_ISA_SHARED_COMPILATION \
-DSOUNDTOUCH_FLOAT_SAMPLES -DST_NO_EXCEPTION_HANDLING -DWAYLAND_API -DX11_API -DXBYAK_NO_EXCEPTION \
-DZYCORE_STATIC_BUILD -DZYDIS_STATIC_BUILD -D_M_X86=1 -D__POSIX__ -DFMT_USE_EXCEPTIONS=0 -DFMT_USE_RTTI=0 -DNDEBUG"
flags="-std=gnu++20 -fsyntax-only -msse -msse2 -msse4.1 -mfxsr -pthread -fno-exceptions -fno-strict-aliasing \
-Wall -Wextra -Wno-unused-function -Wno-unused-parameter -Wno-missing-field-initializers -Wno-parentheses \
-Wno-missing-braces -Wno-unknown-pragmas"

# AgentVersion.h is written by CMake at configure time (pcsx2/CMakeLists.txt);
# without a configured build, make the same three lines here.
gen="$(mktemp -d)"
trap 'rm -rf "$gen"' EXIT
value() { sed -n "s/^$1 = \"\([A-Za-z0-9._-]*\)\"\$/\1/p" agent/python/pcsx2dbg/_version.py; }
{
  echo "#pragma once"
  echo "#define PCSX2_AGENT_VERSION \"$(value __version__)\""
  echo "#define PCSX2_AGENT_BASE_TAG \"$(value UPSTREAM_BASE_TAG)\""
  echo "#define PCSX2_AGENT_BASE_COMMIT \"$(value UPSTREAM_BASE_COMMIT)\""
} > "$gen/AgentVersion.h"
inc="$inc -I$gen"

"$cxx" --version | head -1
failed=""
count=0
for f in $files; do
  count=$((count + 1))
  # shellcheck disable=SC2086
  if "$cxx" $defs $inc $flags ${ENGINE_SYNTAX_FLAGS:-} "$f"; then
    echo "ok      $f"
  else
    echo "FAILED  $f"
    failed="$failed $f"
  fi
done
if [ -n "$failed" ]; then
  echo "syntax check with $cxx: FAILED:$failed"
  exit 1
fi
echo "syntax check with $cxx: $count files parse"
