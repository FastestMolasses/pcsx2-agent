#!/bin/bash
# SPDX-FileCopyrightText: 2026 PCSX2 agent-debug fork contributors
# SPDX-License-Identifier: GPL-3.0+
#
# Builds the x86_64 macOS dependencies with upstream's official script
# (.github/workflows/scripts/macos/build-dependencies.sh), with two local
# adjustments. See agent/docs/BUILD.md.
#
#  1. A clean PATH (Homebrew and the system only), so that stray tools elsewhere
#     on the path cannot change the build.
#  2. Optional: PCSX2_AGENT_DEPS_JOBS=<n> limits the parallel compile jobs
#     (upstream's script uses every core).
#
# Usage: agent/scripts/build_deps_macos_x64.sh <install-dir> [<work-dir>]
# Runs on: macOS arm64 or x86_64 (builds x86_64 libraries). Needs Xcode, CMake,
# nasm (brew install nasm), pkg-config. Downloads the source archives upstream's
# script lists, from the projects' official hosts, checked against its SHA-256
# list.
set -euo pipefail

if [ "$#" -lt 1 ]; then
	echo "Usage: $0 <install-dir> [<work-dir>]" >&2
	exit 1
fi
FORK=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
INSTALL=$1
WORK=${2:-$FORK/build-depswork}
UPSTREAM=$FORK/.github/workflows/scripts/macos
mkdir -p "$WORK"

SED_ARGS=(-e "s|^SCRIPTDIR=.*|SCRIPTDIR=$UPSTREAM|")
if [ -n "${PCSX2_AGENT_DEPS_JOBS:-}" ]; then
	case "$PCSX2_AGENT_DEPS_JOBS" in
		''|*[!0-9]*) echo "PCSX2_AGENT_DEPS_JOBS must be a number" >&2; exit 1 ;;
	esac
	SED_ARGS+=(-e "s|^NPROCS=.*|NPROCS=$PCSX2_AGENT_DEPS_JOBS|")
fi
sed "${SED_ARGS[@]}" "$UPSTREAM/build-dependencies.sh" > "$WORK/build-dependencies-local.sh"
chmod +x "$WORK/build-dependencies-local.sh"
# Show exactly what differs from upstream's script.
diff "$UPSTREAM/build-dependencies.sh" "$WORK/build-dependencies-local.sh" || true

cd "$WORK"
BREW=$(brew --prefix 2>/dev/null || echo /opt/homebrew)
if [ "$BREW" = /usr/local ]; then
	# Intel Homebrew lives in /usr/local itself: keep its bin.
	BREW_PATH=/usr/local/bin:/usr/local/sbin
else
	BREW_PATH=$BREW/bin:$BREW/sbin
fi
exec env PATH=$BREW_PATH:/usr/bin:/bin:/usr/sbin:/sbin \
	"$WORK/build-dependencies-local.sh" "$INSTALL"
