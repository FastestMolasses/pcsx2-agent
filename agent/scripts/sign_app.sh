#!/bin/sh
# SPDX-FileCopyrightText: 2026 PCSX2 agent-debug fork contributors
# SPDX-License-Identifier: MIT
#
# Sign the macOS app bundle after a build (agent/docs/BUILD.md, "Signing").
#
#   sign_app.sh [path/to/PCSX2.app]
#
# Ad-hoc ("-") by default. To sign with a certificate from your keychain, set
# PCSX2_AGENT_SIGN_IDENTITY to its name; one identity for every rebuild keeps
# the app's designated requirement the same, so macOS privacy grants (folder
# access) survive rebuilds. If that identity is not in the keychain the script
# says so and signs ad-hoc. Never fails the build: problems are warnings.
#
# Extended attributes that a file-sync provider puts on the bundle make
# codesign refuse it ("detritus not allowed"), so they are cleared right before
# each attempt, and the attempt is retried.

APP="${1:-$(dirname "$0")/../../build-x64/pcsx2-qt/PCSX2.app}"
IDENTITY="${PCSX2_AGENT_SIGN_IDENTITY:--}"

if [ ! -d "$APP" ]; then
	echo "sign_app: warning: no app at $APP" >&2
	exit 0
fi

if ! command -v codesign >/dev/null 2>&1; then
	echo "sign_app: warning: codesign not found (not macOS?); nothing signed" >&2
	exit 0
fi

if [ "$IDENTITY" != "-" ] && ! security find-identity -p codesigning 2>/dev/null | grep -q "\"$IDENTITY\""; then
	echo "sign_app: warning: the identity named by PCSX2_AGENT_SIGN_IDENTITY is not in the keychain; signing ad-hoc" >&2
	IDENTITY="-"
fi

try=1
while [ "$try" -le 5 ]; do
	xattr -cr "$APP" 2>/dev/null
	xattr -d com.apple.FinderInfo "$APP" 2>/dev/null
	if codesign --force --deep -s "$IDENTITY" "$APP" 2>/dev/null; then
		if [ "$IDENTITY" = "-" ]; then
			echo "sign_app: signed ad-hoc (attempt $try)"
		else
			echo "sign_app: signed with the configured identity (attempt $try)"
		fi
		exit 0
	fi
	try=$((try + 1))
	sleep 1
done

echo "sign_app: warning: codesign failed 5 times; the app stays as it was" >&2
exit 0
