// SPDX-FileCopyrightText: 2026 PCSX2 agent-debug fork contributors
// SPDX-License-Identifier: GPL-3.0+
//
// agent-debug fork: the write-root guard's string rules, for both path
// conventions, with synthetic paths (no file system).

#include "DebugTools/AgentPathGuard.h"

#include <gtest/gtest.h>

using namespace AgentDebug::PathGuard;

TEST(AgentPathGuard, PosixInside)
{
	EXPECT_TRUE(IsSameOrInside("/scratch/root", "/scratch/root", false));
	EXPECT_TRUE(IsSameOrInside("/scratch/root/a.bin", "/scratch/root", false));
	EXPECT_TRUE(IsSameOrInside("/scratch/root/a/b/c", "/scratch/root", false));
	EXPECT_TRUE(IsInside("/scratch/root/a.bin", "/scratch/root", false));
	EXPECT_FALSE(IsInside("/scratch/root", "/scratch/root", false));
}

TEST(AgentPathGuard, PosixOutside)
{
	EXPECT_FALSE(IsSameOrInside("/scratch/root2/a.bin", "/scratch/root", false)); // a sibling with the same prefix
	EXPECT_FALSE(IsSameOrInside("/scratch/roo", "/scratch/root", false));
	EXPECT_FALSE(IsSameOrInside("/scratch", "/scratch/root", false));
	EXPECT_FALSE(IsSameOrInside("/elsewhere/root/a.bin", "/scratch/root", false));
	EXPECT_FALSE(IsSameOrInside("/scratch/root/a.bin", "", false)); // no root: nothing is inside
	// POSIX names are case-sensitive and a backslash is an ordinary character.
	EXPECT_FALSE(IsSameOrInside("/Scratch/Root/a.bin", "/scratch/root", false));
	EXPECT_FALSE(IsSameOrInside("/scratch/root\\a.bin", "/scratch/root", false));
}

TEST(AgentPathGuard, WindowsInside)
{
	EXPECT_TRUE(IsSameOrInside("C:\\scratch\\root", "C:\\scratch\\root", true));
	EXPECT_TRUE(IsSameOrInside("C:\\scratch\\root\\a.bin", "C:\\scratch\\root", true));
	// Either separator, in the path or in the root.
	EXPECT_TRUE(IsSameOrInside("C:/scratch/root/a.bin", "C:\\scratch\\root", true));
	EXPECT_TRUE(IsSameOrInside("C:\\scratch\\root\\a.bin", "C:/scratch/root", true));
	EXPECT_TRUE(IsSameOrInside("C:\\scratch/root\\sub/a.bin", "C:\\scratch\\root", true));
	// Drive letters and names compare without regard to ASCII case.
	EXPECT_TRUE(IsSameOrInside("c:\\Scratch\\ROOT\\a.bin", "C:\\scratch\\root", true));
	EXPECT_TRUE(IsInside("C:\\scratch\\root\\a.bin", "C:\\scratch\\root", true));
	EXPECT_FALSE(IsInside("c:/SCRATCH/root", "C:\\scratch\\root", true));
}

TEST(AgentPathGuard, WindowsOutside)
{
	EXPECT_FALSE(IsSameOrInside("C:\\scratch\\root2\\a.bin", "C:\\scratch\\root", true));
	EXPECT_FALSE(IsSameOrInside("D:\\scratch\\root\\a.bin", "C:\\scratch\\root", true)); // another drive
	EXPECT_FALSE(IsSameOrInside("C:\\scratch", "C:\\scratch\\root", true));
	EXPECT_FALSE(IsSameOrInside("C:\\scratch\\rootx", "C:\\scratch\\root", true));
	EXPECT_FALSE(IsSameOrInside("\\\\server\\share\\root\\a.bin", "C:\\scratch\\root", true));
	EXPECT_FALSE(IsSameOrInside("C:\\scratch\\root\\a.bin", "", true));
}

TEST(AgentPathGuard, Roots)
{
	// A root folder ends with its separator already.
	EXPECT_TRUE(IsSameOrInside("/a.bin", "/", false));
	EXPECT_TRUE(IsSameOrInside("C:\\a.bin", "C:\\", true));
	EXPECT_TRUE(IsSameOrInside("c:/a.bin", "C:\\", true));
	EXPECT_FALSE(IsSameOrInside("D:\\a.bin", "C:\\", true));
}

TEST(AgentPathGuard, StripTrailingSeparators)
{
	EXPECT_EQ(StripTrailingSeparators("/scratch/root/", false), "/scratch/root");
	EXPECT_EQ(StripTrailingSeparators("/scratch/root///", false), "/scratch/root");
	EXPECT_EQ(StripTrailingSeparators("/", false), "/");
	EXPECT_EQ(StripTrailingSeparators("/scratch/root\\", false), "/scratch/root\\"); // not a separator on POSIX
	EXPECT_EQ(StripTrailingSeparators("C:\\scratch\\root\\", true), "C:\\scratch\\root");
	EXPECT_EQ(StripTrailingSeparators("C:\\scratch\\root/", true), "C:\\scratch\\root");
	EXPECT_EQ(StripTrailingSeparators("C:\\", true), "C:\\");
	EXPECT_EQ(StripTrailingSeparators("C:/", true), "C:/");
}
