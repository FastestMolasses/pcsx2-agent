#!/bin/bash
# SPDX-FileCopyrightText: 2026 PCSX2 agent-debug fork contributors
# SPDX-License-Identifier: GPL-3.0+
#
# Builds the x86_64 macOS dependencies with upstream's official script
# (.github/workflows/scripts/macos/build-dependencies.sh), with two local
# workarounds needed with Xcode 27 on macOS 27 (harmless on older ones). See
# agent/docs/BUILD.md.
#
#  1. A clean PATH without /usr/local/bin: a broken xcpretty there (its Ruby gem
#     is missing) makes MoltenVK's fetchDependencies fail.
#  2. MoltenVK's xcodebuild calls get MACOSX_DEPLOYMENT_TARGET=12.0: Xcode 27
#     rejects the project's 11.0 ("supported ... 12.0 to 27.0"). Everything else
#     keeps upstream's 11.0.
#
# Usage: agent/scripts/build_deps_macos_x64.sh <install-dir> [<work-dir>]
# Runs on: macOS arm64 or x86_64 (builds x86_64 libraries). Needs Xcode, CMake,
# nasm (brew install nasm), pkg-config. Downloads ~166 MiB of source tarballs
# plus ~326 MB of MoltenVK git dependencies, all from the projects' official hosts.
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

sed -e "s|^SCRIPTDIR=.*|SCRIPTDIR=$UPSTREAM|" \
	-e 's/XCODEBUILD_EXTRA_ARGS="VALID_ARCHS=x86_64"/XCODEBUILD_EXTRA_ARGS="VALID_ARCHS=x86_64 MACOSX_DEPLOYMENT_TARGET=12.0"/' \
	-e 's/XCODEBUILD="set -o pipefail \&\& xcodebuild VALID_ARCHS=x86_64"/XCODEBUILD="set -o pipefail \&\& xcodebuild VALID_ARCHS=x86_64 MACOSX_DEPLOYMENT_TARGET=12.0"/' \
	"$UPSTREAM/build-dependencies.sh" > "$WORK/build-dependencies-xcode27.sh"
chmod +x "$WORK/build-dependencies-xcode27.sh"
# Show exactly what differs from upstream's script.
diff "$UPSTREAM/build-dependencies.sh" "$WORK/build-dependencies-xcode27.sh" || true

cd "$WORK"
BREW=$(brew --prefix 2>/dev/null || echo /opt/homebrew)
if [ "$BREW" = /usr/local ]; then
	# Intel Homebrew lives in /usr/local itself: keep its bin (workaround 1 then
	# relies on that xcpretty being a working one).
	BREW_PATH=/usr/local/bin:/usr/local/sbin
else
	BREW_PATH=$BREW/bin:$BREW/sbin
fi
exec env PATH=$BREW_PATH:/usr/bin:/bin:/usr/sbin:/sbin \
	"$WORK/build-dependencies-xcode27.sh" "$INSTALL"
