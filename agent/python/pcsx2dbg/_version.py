# SPDX-FileCopyrightText: 2026 PCSX2 agent-debug fork contributors
# SPDX-License-Identifier: MIT
"""The fork's version: the one place it is written.

The emulator's build reads this file (pcsx2/CMakeLists.txt) for the engine's
`server_version` and `hello.emulator.base`; the Python client (`pcsx2dbg.__version__`) and the MCP server
(`serverInfo.version`) import it.  Keep the three assignments below in exactly this form
(NAME = "value" at the start of a line),
and record every change in agent/docs/CHANGELOG.md.  The compatibility rule
between the three is in agent/docs/API.md ("Versions").
"""
__version__ = "0.10.0"

# The upstream PCSX2 release this tree is based on, and that release's commit
# (agent/docs/UPSTREAM_SYNC.md: change both lines when the base moves).  The
# engine reports them as hello.emulator.base.
UPSTREAM_BASE_TAG = "v2.9.217"
UPSTREAM_BASE_COMMIT = "ed0665a5cbd3166bd9b1b5a4a50d5f7722b7f880"

# The oldest engine (MAJOR, MINOR) this client drives; older ones lack commands
# the client relies on.
MIN_ENGINE = (0, 5)
