// SPDX-FileCopyrightText: 2026 PS2Recomp Debug Bridge (hkmodd/PCSX2-MCP), 2026 PCSX2 agent-debug fork contributors
// SPDX-License-Identifier: GPL-3.0+
//
// agent-debug fork of PCSX2: the DebugServer.
//
// A newline-delimited JSON/TCP server (127.0.0.1, port 21512 by default) that
// wraps DebugInterface and CBreakPoints for AI-agent tooling (the PCSX2-MCP
// bridge and the Python client in agent/python).
//
// Provenance: ported from PCSX2-MCP commit fe9056c (pcsx2-plugin/DebugServer.h).
// The original file header declared MIT for its authors' portions; PCSX2-MCP's
// LICENSE is GPL-3.0 and this file is compiled into PCSX2, so this version is
// distributed under GPL-3.0+.
//
// Protocol v1 (every command and reply of the v2.6.3 build) is kept byte-
// compatible; see agent/docs/PROTOCOL_V1.md. Fork additions are new
// commands only ("version", "capabilities").

#pragma once

#include "AgentVersion.h" // generated at configure time from agent/python/pcsx2dbg/_version.py
#include "common/Pcsx2Types.h" // u8, u32: this header must not rely on a precompiled header

#include <string>

namespace DebugServer
{
	// Reported by the "version" and "capabilities" commands.
	static constexpr int PROTOCOL_VERSION = 1;
	static constexpr const char* SERVER_NAME = "pcsx2-agentdebug";
	// One version for the engine, the Python client and the MCP server: the
	// number is written in agent/python/pcsx2dbg/_version.py only.
	static constexpr const char* SERVER_VERSION = PCSX2_AGENT_VERSION;

	// Default TCP port. PCSX2_MCP_PORT=<n> overrides it (see StartFromEnvironment()).
	static constexpr int DEFAULT_PORT = 21512;

	// Start the debug server on the given TCP port (loopback only).
	void Start(int port = DEFAULT_PORT);

	// Called from VMManager::Internal::CPUThreadInitialize(). Honours the
	// environment: PCSX2_NO_MCP=1 disables the server entirely (A/B speed tests),
	// PCSX2_MCP_PORT=<n> picks another port (parallel instances).
	void StartFromEnvironment();

	// Stop the server and close the listening socket.
	void Stop();

	// Check if server is running
	bool IsRunning();

	// The port the server was started on (0 when not running).
	int GetPort();

	// Reserved for future breakpoint-hit notifications.
	void OnBreakpointHit();

	// Whether a v1 pad_set/pad_press injection is active (for the input log).
	bool IsPadInjectActive();

	// Fork (0.3.0, the AgentDebug "step" command): the same change of the v1 pad
	// hold that a pad_set request makes (clear = pad_set {clear:true}). Applied
	// to the controller at the next vsync start, exactly like pad_set.
	void SetPadHold(bool clear, int port, u32 buttons, u8 lx, u8 ly, u8 rx, u8 ry);
	// The v1 hold as it stands (holding = a pad_set hold is in force).
	struct PadHold
	{
		bool active = false;  // OnVSync still has injection work (a hold, a press or the release frame)
		bool holding = false; // a pad_set hold is in force
		int port = 0;
		u32 buttons = 0;
		u8 lx = 0x7f, ly = 0x7f, rx = 0x7f, ry = 0x7f;
	};
	PadHold GetPadHold();
	// Fork (0.11.0, step_ticks {pads}): a hold on one pad slot 0..7, several slots
	// at once. The slot the v1 hold is on stays the v1 hold; the others get holds
	// of their own, applied at every vsync start and released with one neutral
	// frame. GetPadHoldSlot reports either kind; PadSlotHoldMask has bit n set
	// while slot n has a hold of its own (or its release frame is pending).
	void SetPadHoldSlot(int slot, bool clear, u32 buttons, u8 lx, u8 ly, u8 rx, u8 ry);
	PadHold GetPadHoldSlot(int slot);
	u32 PadSlotHoldMask();
	// Fork (0.4.0): the whole v1 injection state (the hold, a timed pad_press in
	// progress, a pending release frame) as opaque bytes, so an in-memory
	// checkpoint restores the hold that was in force when it was saved.
	std::string SnapshotPadInject();
	void RestorePadInject(const std::string& snap);

	// Called once per frame from the CPU/EE thread (VMManager::Internal::VSyncOnCPUThread).
	// Applies pending controller-input injection (pad_set / pad_press commands) to the
	// pad state at the same layer the input recorder uses, so the game sees it as real
	// input on the next SIO2 poll. Near-zero cost when no injection is active.
	void OnVSync();

} // namespace DebugServer
