// SPDX-FileCopyrightText: 2026 PCSX2 agent-debug fork contributors
// SPDX-License-Identifier: GPL-3.0+
//
// agent-debug fork: the pure string rules of the write-root guard, kept free of
// file-system calls so that they can be unit-tested with synthetic paths for
// both path conventions on any host (tests/ctest/core/agent_path_tests.cpp).
//
// Inputs are absolute paths that were already normalised ("." and ".." removed,
// as Path::Canonicalize does). `windows` selects the Windows convention: '/' and
// '\\' both separate, and names compare without regard to ASCII case. Non-ASCII
// case is compared exactly, so a difference there is refused: the guard only
// ever errs towards refusing a write.

#pragma once

#include <string>
#include <string_view>

namespace AgentDebug::PathGuard
{
#ifdef _WIN32
	inline constexpr bool HOST_IS_WINDOWS = true;
#else
	inline constexpr bool HOST_IS_WINDOWS = false;
#endif

	inline bool IsSeparator(char c, bool windows)
	{
		return c == '/' || (windows && c == '\\');
	}

	inline char Fold(char c, bool windows)
	{
		if (!windows)
			return c;
		if (c == '\\')
			return '/';
		return (c >= 'A' && c <= 'Z') ? static_cast<char>(c - 'A' + 'a') : c;
	}

	// The length of the path's root: "/" (1), "C:\" (3), "\\server\share\" style
	// roots count their leading separators only. Never stripped.
	inline size_t RootLength(std::string_view path, bool windows)
	{
		if (windows && path.size() >= 3 && path[1] == ':' && IsSeparator(path[2], true))
			return 3;
		size_t n = 0;
		while (n < path.size() && IsSeparator(path[n], windows))
			n++;
		return n;
	}

	// Removes trailing separators, keeping the root ("/", "C:\").
	inline std::string StripTrailingSeparators(std::string path, bool windows = HOST_IS_WINDOWS)
	{
		const size_t root = RootLength(path, windows);
		while (path.size() > root && path.size() > 1 && IsSeparator(path.back(), windows))
			path.pop_back();
		return path;
	}

	inline bool SamePath(std::string_view a, std::string_view b, bool windows = HOST_IS_WINDOWS)
	{
		if (a.size() != b.size())
			return false;
		for (size_t i = 0; i < a.size(); i++)
		{
			if (Fold(a[i], windows) != Fold(b[i], windows))
				return false;
		}
		return true;
	}

	// Whether `path` is the folder `dir` itself or lies inside it. An empty
	// `dir` contains nothing. "/root2/x" is not inside "/root".
	inline bool IsSameOrInside(std::string_view path, std::string_view dir, bool windows = HOST_IS_WINDOWS)
	{
		if (dir.empty() || path.size() < dir.size())
			return false;
		if (!SamePath(path.substr(0, dir.size()), dir, windows))
			return false;
		if (path.size() == dir.size())
			return true;
		// A dir that is a root ("/", "C:\") already ends with its separator.
		return IsSeparator(dir.back(), windows) || IsSeparator(path[dir.size()], windows);
	}

	// Strictly inside: not the folder itself.
	inline bool IsInside(std::string_view path, std::string_view dir, bool windows = HOST_IS_WINDOWS)
	{
		return IsSameOrInside(path, dir, windows) && !SamePath(path, dir, windows);
	}
} // namespace AgentDebug::PathGuard
