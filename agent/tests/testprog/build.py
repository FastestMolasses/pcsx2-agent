#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 PCSX2 agent-debug fork contributors
# SPDX-License-Identifier: MIT
"""Builds the fork's own PS2 test program: a bootable ELF, its profile and its symbols.

The game tests need a program with a main loop. Instead of asking every user
for a commercial disc, this script writes one from nothing: it assembles a few
dozen EE (MIPS R5900) instructions itself and wraps them in an ELF file. No SDK,
no compiler, no third-party code and no data from any game is involved; every
byte of the output is produced by the code in this file.

    python3 agent/tests/testprog/build.py OUT_DIR      # writes tp.elf, tp.sym, profile.json
    python3 agent/tests/testprog/build.py OUT_DIR --discover    # the discovery variant: tq.elf, tq.sym, profile.json

What the program does, once per displayed field ("one pass = one frame"):

    loop_top:                       <- the tick PC (the profile's tick.pc)
        loop_counter += 1           a u32 in RAM
        rng = rng * 1664525 + 1013904223       a linear congruential step
        mix = (mix + rng) * 33 on odd passes, mix * 33 on even ones (a checksum,
                                    computed through two different entry points)
        timer = EE timer 0's count  a free-running hardware counter: its value shows
                                    the exact emulated time at which it was read
        two colours in the display list follow rng and loop_counter
        send the display list to the GS (a DMA transfer on the GIF channel)
        wait until the GS reports the start of the next vertical blank
        goto loop_top

and, independently of the loop, the kernel calls `vblank_handler` at every
vertical blank start; it adds 1 to `vsync_counter`. So `loop_counter` counts
passes, `vsync_counter` counts fields, and the two differ by a constant while
the program keeps up, which it always does.

It does NOT read the controller. On a PS2 the pad is wired to the I/O
processor, and reaching it from the EE takes the BIOS's pad modules plus an
RPC layer; that is far more than a test program should carry. Tests that need
the game to react to the pad use a BIOS menu or a real game.

The picture is 16 vertical bars of fixed colours with two horizontal bands on
top whose colours change every pass, so a GS read has something to check.

The discovery variant (`--discover`, `build(out, discover=True)`, a second ELF
so that the program above keeps its bytes and its timing) adds what `profile
discover` has to cope with on a real game, each with a known answer:

    gp_counter      += 1 every pass, reached through $gp as a compiler's small
                    data is (a second true counter of passes)
    scratch_counter += 1 every pass, in the EE scratchpad (0x70000000), written
                    after the wait for the vertical blank (a third one)
    decoy           += 1 on 31 passes of 32: looks like a counter over a few
                    ticks and is not one
    a pad chain     pad_raw (what a pad library's buffer holds: the controller's
                    two button bytes, a 0 bit = pressed) -> pad_raw_copy (the same,
                    kept for the next pass) -> pad (the program's own button word:
                    inverted, bytes swapped, one pass later) -> pad_prev (the pass
                    before) and pad_pressed (pad & ~pad_prev, one pass long)

The pad chain is SIMULATED at its first link: the program still has no pad
code, so nothing writes pad_raw by itself.  A test stands in for the pad
library with `SimulatedPad`, a client proxy that writes pad_raw whenever it is
asked to hold a pad state; everything after that first word is the program's
own code.  What that proves is the chain analysis (roles, bit orders, a
latency per link), not that a real controller reaches a real game.

Starting it: give the ELF where a disc image would go (`pcsx2_launch {iso:
".../tp.elf"}`, `LaunchConfig(iso=...)`, the tests' `--iso`). The emulator boots
the BIOS, which loads the ELF through its own loader; a BIOS is still required.
The file name is short on purpose: the emulator writes `host:<name>` over an
11-character string in the BIOS's loader.
"""
from __future__ import annotations

import json
import struct
import sys
from pathlib import Path

LOAD_ADDR = 0x00100000      # where user programs start on a PS2
DATA_ADDR = 0x00101000      # the program's variables and its display list
STACK_TOP = 0x001FFFF0      # a stack nobody else uses (the program itself never pushes)
ELF_NAME = "tp.elf"
ELF_NAME_DISCOVER = "tq.elf"  # the discovery variant
EXTRA_ADDR = DATA_ADDR + 0x800   # the discovery variant's variables (after the display list)
GP_VALUE = EXTRA_ADDR + 0x7FF0   # $gp as a linker sets it: 0x7FF0 past the start of the small data
SCRATCH_COUNTER_ADDR = 0x70000100
EXTRA = {"decoy": 0x00, "gp_counter": 0x04, "pad_raw": 0x10, "pad_raw_copy": 0x12, "pad": 0x14, "pad_prev": 0x16,
         "pad_pressed": 0x18}
EXTRA_SIZE = 0x20
DECOY_PERIOD = 32             # the decoy skips one pass in this many
SCHEMA = "pcsx2-agent-profile/1"

# Register numbers (the usual MIPS names).
ZERO, V0, V1, A0, A1, A2 = 0, 2, 3, 4, 5, 6
T0, T1, T2, T3, T4, T5, T6, T7, T8, T9 = 8, 9, 10, 11, 12, 13, 14, 15, 24, 25
S0, S1, S2, S3 = 16, 17, 18, 19
GP, SP, RA = 28, 29, 31

# Kernel calls used (number in $v1, then `syscall`).
SYS_SET_GS_CRT = 2          # SetGsCrt(interlace, mode, frame-mode): program the video timing
SYS_ADD_INTC_HANDLER = 16   # AddIntcHandler(cause, handler, next)
SYS_ENABLE_INTC = 20        # EnableIntc(cause)
INTC_VBLANK_START = 2

# Hardware registers.
GS_PRIV = 0x12000000        # GS privileged registers: PMODE +0x00, DISPFB2 +0x90, DISPLAY2 +0xA0,
GS_PMODE, GS_DISPFB2, GS_DISPLAY2, GS_BGCOLOR, GS_CSR = 0x00, 0x90, 0xA0, 0xE0, 0x1000   # BGCOLOR +0xE0, CSR +0x1000
CSR_VSINT = 0x8             # CSR bit 3: a vertical blank started; writing 1 clears it
DMA_GIF = 0x1000A000        # DMA channel 2 (to the GIF): CHCR +0x00, MADR +0x10, QWC +0x20
EE_TIMER0 = 0x10000000      # EE timer 0: COUNT +0x00, MODE +0x10
TIMER_COUNT_BUS_CLOCK = 0x80   # MODE: count enable, clock = the bus clock undivided
CHCR_START_FROM_MEMORY = 0x101   # direction "from memory", normal mode, start
CHCR_BUSY = 0x100

LCG_MUL, LCG_ADD, LCG_SEED = 1664525, 1013904223, 1

WIDTH, HEIGHT = 640, 224    # one NTSC field: in frame mode the GS shows every line of this buffer in each field


class Asm:
    """A minimal MIPS assembler: fixed-width words, labels, two kinds of fix-up."""

    def __init__(self, base: int):
        self.base, self.words, self.labels, self.fixups, self.notes = base, [], {}, [], []

    @property
    def pc(self) -> int:
        return self.base + 4 * len(self.words)

    def label(self, name: str) -> None:
        self.labels[name] = self.pc

    def emit(self, word: int, note: str) -> None:
        self.notes.append((self.pc, note))
        self.words.append(word & 0xFFFFFFFF)

    # ---- instruction encodings (the comments in program() say what each one does)
    def _i(self, op, rs, rt, imm, note):
        self.emit((op << 26) | (rs << 21) | (rt << 16) | (imm & 0xFFFF), note)

    def _r(self, rs, rt, rd, sa, funct, note):
        self.emit((rs << 21) | (rt << 16) | (rd << 11) | (sa << 6) | funct, note)

    def lui(self, rt, imm, note): self._i(0x0F, 0, rt, imm, note)
    def ori(self, rt, rs, imm, note): self._i(0x0D, rs, rt, imm, note)
    def andi(self, rt, rs, imm, note): self._i(0x0C, rs, rt, imm, note)
    def addiu(self, rt, rs, imm, note): self._i(0x09, rs, rt, imm, note)
    def lw(self, rt, off, rs, note): self._i(0x23, rs, rt, off, note)
    def sw(self, rt, off, rs, note): self._i(0x2B, rs, rt, off, note)
    def ld(self, rt, off, rs, note): self._i(0x37, rs, rt, off, note)
    def sd(self, rt, off, rs, note): self._i(0x3F, rs, rt, off, note)
    def lhu(self, rt, off, rs, note): self._i(0x25, rs, rt, off, note)
    def sh(self, rt, off, rs, note): self._i(0x29, rs, rt, off, note)
    def srl(self, rd, rt, sa, note): self._r(0, rt, rd, sa, 0x02, note)
    def and_(self, rd, rs, rt, note): self._r(rs, rt, rd, 0, 0x24, note)
    def or_(self, rd, rs, rt, note): self._r(rs, rt, rd, 0, 0x25, note)
    def nor(self, rd, rs, rt, note): self._r(rs, rt, rd, 0, 0x27, note)
    def sll(self, rd, rt, sa, note): self._r(0, rt, rd, sa, 0x00, note)
    def addu(self, rd, rs, rt, note): self._r(rs, rt, rd, 0, 0x21, note)
    def multu(self, rs, rt, note): self._r(rs, rt, 0, 0, 0x19, note)
    def mflo(self, rd, note): self._r(0, 0, rd, 0, 0x12, note)
    def jr(self, rs, note): self._r(rs, 0, 0, 0, 0x08, note)
    def syscall(self, note): self.emit(0x0000000C, note)
    def ei(self, note): self.emit(0x42000038, note)
    def nop(self, note="delay slot: nothing"): self.emit(0, note)

    def li32(self, rt, value, note):
        """Load a 32-bit constant: upper half, then the lower half OR-ed in."""
        self.lui(rt, value >> 16, note)
        self.ori(rt, rt, value & 0xFFFF, "  ... its low 16 bits")

    def branch(self, op, rs, rt, target, note):
        self.fixups.append((len(self.words), "branch", target))
        self._i(op, rs, rt, 0, note)

    def beq(self, rs, rt, target, note): self.branch(0x04, rs, rt, target, note)
    def bne(self, rs, rt, target, note): self.branch(0x05, rs, rt, target, note)

    def j(self, target, note):
        self.fixups.append((len(self.words), "jump", target))
        self.emit(0x02 << 26, note)

    def code(self) -> bytes:
        words = list(self.words)
        for index, kind, target in self.fixups:
            dest, here = self.labels[target], self.base + 4 * index
            if kind == "branch":                       # relative to the instruction after the branch, in words
                words[index] |= ((dest - (here + 4)) >> 2) & 0xFFFF
            else:                                      # absolute within the current 256 MiB region, in words
                words[index] |= (dest >> 2) & 0x03FFFFFF
        return struct.pack(f"<{len(words)}I", *words)


# ---------------------------------------------------------------- the display list

def gif_packet() -> tuple[bytes, dict[str, int]]:
    """One GIF packet of register writes ("address + data" form): set up the
    drawing environment, then draw the bars and the two bands as filled
    rectangles. Returns the bytes and the offsets of the two colour words the
    program rewrites every pass."""
    AD_PRIM, AD_RGBAQ, AD_XYZ2, AD_XYOFFSET, AD_PRMODECONT = 0x00, 0x01, 0x05, 0x18, 0x1A
    AD_SCISSOR, AD_TEST, AD_FRAME, AD_ZBUF = 0x40, 0x47, 0x4C, 0x4E
    writes: list[tuple[int, int]] = [
        (AD_PRMODECONT, 1),                                            # primitive attributes come from PRIM
        (AD_FRAME, (WIDTH // 64) << 16),                               # frame buffer at page 0, 640 wide, 32-bit colour
        (AD_ZBUF, 1 << 32),                                            # depth writes off
        (AD_XYOFFSET, 0),                                              # window coordinates start at 0,0
        (AD_SCISSOR, ((WIDTH - 1) << 16) | ((HEIGHT - 1) << 48)),      # clip to the whole frame
        (AD_TEST, (1 << 16) | (1 << 17)),                              # depth test on, always passes
    ]
    marks: dict[str, int] = {}

    def rect(x0, y0, x1, y1, rgb, mark=None):
        writes.append((AD_PRIM, 6))                                    # a sprite: an axis-aligned rectangle
        if mark:
            marks[mark] = 16 * (1 + len(writes))                       # byte offset of this colour's data word
        writes.append((AD_RGBAQ, rgb | (0x80 << 24) | (0x3F800000 << 32)))   # colour, alpha 0x80, Q = 1.0
        writes.append((AD_XYZ2, (x0 << 4) | ((y0 << 4) << 16)))        # corners in 1/16 pixel units
        writes.append((AD_XYZ2, (x1 << 4) | ((y1 << 4) << 16)))

    bars = 16
    for i in range(bars):                                              # 16 bars, each its own fixed colour
        r, g, b = (40 + 13 * i) & 0xFF, (255 - 15 * i) & 0xFF, (90 + 47 * i) & 0xFF
        rect(i * WIDTH // bars, 0, (i + 1) * WIDTH // bars, HEIGHT, r | (g << 8) | (b << 16))
    rect(0, 96, WIDTH, 128, 0, mark="band_rng")                        # colour = rng, rewritten every pass
    rect(0, 160, WIDTH, 176, 0, mark="band_counter")                   # colour = loop_counter * 4

    tag = len(writes) | (1 << 15) | (1 << 60)        # NLOOP, end of packet, one register per loop
    out = struct.pack("<QQ", tag, 0xE)               # ... and that register is "address + data"
    for addr, data in writes:
        out += struct.pack("<QQ", data, addr)
    return out, marks


# ---------------------------------------------------------------- the data block

def data_block(discover: bool = False) -> tuple[bytes, dict[str, int]]:
    """Variables first, then the constants for the GS's display registers,
    then the display list (16-byte aligned, as the DMA needs); the discovery
    variant's variables follow at EXTRA_ADDR."""
    packet, marks = gif_packet()
    off = {"loop_counter": 0x00, "vsync_counter": 0x04, "rng": 0x08, "mix": 0x0C, "timer": 0x10,
           "pmode": 0x20, "dispfb2": 0x28, "display2": 0x30, "bgcolor": 0x38, "packet": 0x40}
    pmode = 0x2 | (1 << 2) | (1 << 5) | (0xFF << 8)                    # read circuit 2 on, opaque
    dispfb2 = (WIDTH // 64) << 9                                       # show the frame buffer at page 0, 640 wide
    display2 = (632 | (50 << 12) | (3 << 23)) | ((2559 | ((2 * HEIGHT - 1) << 12)) << 32)   # NTSC position and size
    blob = bytearray(off["packet"])
    struct.pack_into("<III", blob, 0, 0, 0, LCG_SEED)
    struct.pack_into("<QQQQ", blob, off["pmode"], pmode, dispfb2, display2, 0x00402010)  # last: border colour
    blob += packet
    off["band_rng"] = off["packet"] + marks["band_rng"]
    off["band_counter"] = off["packet"] + marks["band_counter"]
    off["packet_qwords"] = len(packet) // 16
    if discover:
        assert len(blob) <= EXTRA_ADDR - DATA_ADDR
        blob = blob.ljust(EXTRA_ADDR - DATA_ADDR, b"\0") + bytearray(EXTRA_SIZE)
        base = EXTRA_ADDR - DATA_ADDR
        struct.pack_into("<HH", blob, base + EXTRA["pad_raw"], 0xFFFF, 0xFFFF)   # no button pressed: every bit 1
    return bytes(blob), off


# ---------------------------------------------------------------- the program

def program(off: dict[str, int], discover: bool = False) -> Asm:
    a = Asm(LOAD_ADDR)
    a.label("_start")
    a.li32(SP, STACK_TOP, "stack pointer: a free area (kernel calls may use the caller's stack)")
    if discover:
        a.li32(GP, GP_VALUE, "gp = the small-data pointer, as a compiled program's start-up code sets it")
        a.li32(S2, EXTRA_ADDR, "s2 = the discovery variant's variables")
    a.addiu(A0, ZERO, 1, "SetGsCrt argument 1: interlaced")
    a.addiu(A1, ZERO, 2, "  argument 2: NTSC")
    a.addiu(A2, ZERO, 1, "  argument 3: frame mode (each field shows every line of a 224-line buffer)")
    a.addiu(V1, ZERO, SYS_SET_GS_CRT, "kernel call number: SetGsCrt")
    a.syscall("the kernel programs the video timing")
    a.li32(S0, DATA_ADDR, "s0 = the data block, for the rest of the program")
    a.lui(S1, GS_PRIV >> 16, "s1 = the GS's privileged registers")
    for name, reg in (("pmode", GS_PMODE), ("dispfb2", GS_DISPFB2), ("display2", GS_DISPLAY2), ("bgcolor", GS_BGCOLOR)):
        a.ld(T0, off[name], S0, f"the 64-bit constant for {name.upper()}")
        a.sd(T0, reg, S1, f"  ... into the GS's {name.upper()} register")
    a.li32(S3, DMA_GIF, "s3 = the DMA channel that feeds the GIF")
    a.lui(T8, EE_TIMER0 >> 16, "t8 = EE timer 0's registers")
    a.addiu(T0, ZERO, TIMER_COUNT_BUS_CLOCK, "t0 = 'count the bus clock'")
    a.sw(T0, 0x10, T8, "start timer 0 (its mode register): a free-running 16-bit count")
    a.addiu(A0, ZERO, INTC_VBLANK_START, "AddIntcHandler argument 1: the vertical-blank-start interrupt")
    a.fixups.append((len(a.words), "hi", "vblank_handler"))
    a.lui(A1, 0, "  argument 2: the handler's address, upper half")
    a.fixups.append((len(a.words), "lo", "vblank_handler"))
    a.ori(A1, A1, 0, "  ... lower half")
    a.addiu(A2, ZERO, 0, "  argument 3: first in the handler chain")
    a.addiu(V1, ZERO, SYS_ADD_INTC_HANDLER, "kernel call number: AddIntcHandler")
    a.syscall("the kernel records the handler")
    a.addiu(A0, ZERO, INTC_VBLANK_START, "EnableIntc argument: the same interrupt")
    a.addiu(V1, ZERO, SYS_ENABLE_INTC, "kernel call number: EnableIntc")
    a.syscall("the kernel unmasks the interrupt")
    a.ei("allow interrupts in this thread")
    a.j("loop_top", "enter the main loop by a jump, so that its top is only ever a branch target")
    a.nop()

    a.label("loop_top")             # ---- the tick PC: executed exactly once per pass
    a.lw(T0, off["loop_counter"], S0, "t0 = loop_counter")
    a.addiu(T0, T0, 1, "  + 1")
    a.sw(T0, off["loop_counter"], S0, "loop_counter = t0   (the only write to it)")
    if discover:
        gp_off = EXTRA_ADDR + EXTRA["gp_counter"] - GP_VALUE
        a.lw(T5, gp_off, GP, "t5 = gp_counter, addressed relative to gp")
        a.addiu(T5, T5, 1, "  + 1")
        a.sw(T5, gp_off, GP, "gp_counter = t5")
        a.andi(T6, T0, DECOY_PERIOD - 1, "t6 = loop_counter modulo 32")
        a.beq(T6, ZERO, "decoy_skip", "one pass in 32: leave the decoy alone")
        a.nop()
        a.lw(T5, EXTRA["decoy"], S2, "t5 = decoy")
        a.addiu(T5, T5, 1, "  + 1")
        a.sw(T5, EXTRA["decoy"], S2, "decoy = t5   (a counter on 31 passes of 32)")
        a.label("decoy_skip")
        # The pad chain.  pad_raw is written from outside (the stand-in for a pad library).
        a.lhu(T5, EXTRA["pad"], S2, "t5 = pad, the button word of the pass before")
        a.sh(T5, EXTRA["pad_prev"], S2, "pad_prev = t5")
        a.lhu(T6, EXTRA["pad_raw_copy"], S2, "t6 = the raw bytes as they were one pass ago")
        a.nor(T6, T6, ZERO, "t6 = ~t6: a 1 bit now means pressed")
        a.andi(T6, T6, 0xFFFF, "  ... 16 bits of it")
        a.srl(T7, T6, 8, "t7 = its high byte, moved down")
        a.sll(T6, T6, 8, "t6 = its low byte, moved up")
        a.or_(T6, T6, T7, "t6 = the two bytes swapped")
        a.andi(T6, T6, 0xFFFF, "  ... 16 bits of it")
        a.sh(T6, EXTRA["pad"], S2, "pad = t6   (the program's own button word)")
        a.nor(T7, T5, ZERO, "t7 = ~pad_prev")
        a.and_(T7, T6, T7, "t7 = pad & ~pad_prev: the buttons that went down in this pass")
        a.sh(T7, EXTRA["pad_pressed"], S2, "pad_pressed = t7")
        a.lhu(T7, EXTRA["pad_raw"], S2, "t7 = the raw bytes now")
        a.sh(T7, EXTRA["pad_raw_copy"], S2, "pad_raw_copy = t7   (read by the next pass)")
    a.lw(T1, off["rng"], S0, "t1 = rng")
    a.li32(T2, LCG_MUL, "t2 = the multiplier 1664525")
    a.multu(T1, T2, "LO = low 32 bits of rng * multiplier")
    a.mflo(T1, "t1 = LO")
    a.li32(T3, LCG_ADD, "t3 = the increment 1013904223")
    a.addu(T1, T1, T3, "t1 = rng * multiplier + increment")
    a.sw(T1, off["rng"], S0, "rng = t1")
    # Two ways into the next few instructions, alternating: odd passes run them from
    # mix_whole, even passes jump into the middle at mix_tail. A recompiler whose block
    # boundaries depend on what it compiled before (upstream PCSX2's do) accounts time
    # differently for the two orders, and the timer read below turns that into a
    # different value in RAM. This is what lets the program show that block shapes
    # are canonical after a state load, a checkpoint restore or a code-cache reset.
    a.andi(T8, T0, 1, "t8 = loop_counter's lowest bit")
    a.beq(T8, ZERO, "mix_tail", "even pass: skip the first half of the mixing")
    a.nop()
    a.label("mix_whole")
    a.lw(T9, off["mix"], S0, "t9 = mix")
    a.addu(T9, T9, T1, "  + rng")
    a.sw(T9, off["mix"], S0, "mix = t9")
    a.label("mix_tail")
    a.lw(T9, off["mix"], S0, "t9 = mix")
    a.sll(T8, T9, 5, "t8 = mix * 32")
    a.addu(T9, T9, T8, "t9 = mix * 33")
    a.sw(T9, off["mix"], S0, "mix = t9")
    a.lui(T8, EE_TIMER0 >> 16, "t8 = EE timer 0's registers")
    a.lw(T8, 0x00, T8, "t8 = the timer's count right now")
    a.sw(T8, off["timer"], S0, "timer = t8   (a value that depends on the exact emulated time)")
    a.sw(T1, off["band_rng"], S0, "first band's colour word = rng (red, green, blue in its low three bytes)")
    a.sll(T4, T0, 2, "t4 = loop_counter * 4")
    a.sw(T4, off["band_counter"], S0, "second band's colour word = t4")
    a.addiu(T5, S0, off["packet"], "t5 = the display list's address")
    a.sw(T5, 0x10, S3, "DMA source address")
    a.addiu(T5, ZERO, off["packet_qwords"], "t5 = its length in 16-byte units")
    a.sw(T5, 0x20, S3, "DMA length")
    a.addiu(T5, ZERO, CHCR_START_FROM_MEMORY, "t5 = 'start, from memory'")
    a.sw(T5, 0x00, S3, "start the transfer to the GIF: the GS draws the list")
    a.label("dma_wait")
    a.lw(T6, 0x00, S3, "t6 = the channel's control register")
    a.andi(T6, T6, CHCR_BUSY, "keep the busy bit")
    a.bne(T6, ZERO, "dma_wait", "still busy: look again")
    a.nop()
    a.addiu(T7, ZERO, CSR_VSINT, "t7 = the vertical-blank flag")
    a.sw(T7, GS_CSR, S1, "writing it to the GS's status register clears the flag")
    a.label("vblank_wait")
    a.lw(T7, GS_CSR, S1, "t7 = the GS's status register")
    a.andi(T7, T7, CSR_VSINT, "keep the vertical-blank flag")
    a.beq(T7, ZERO, "vblank_wait", "not set yet: look again (this is where a frame's time is spent)")
    a.nop()
    if discover:
        a.lui(T5, SCRATCH_COUNTER_ADDR >> 16, "t5 = the EE scratchpad")
        a.lw(T6, SCRATCH_COUNTER_ADDR & 0xFFFF, T5, "t6 = scratch_counter")
        a.addiu(T6, T6, 1, "  + 1")
        a.sw(T6, SCRATCH_COUNTER_ADDR & 0xFFFF, T5, "scratch_counter = t6   (after the vertical blank started)")
    a.j("loop_top", "next pass")
    a.nop()

    a.label("vblank_handler")       # ---- called by the kernel at each vertical blank start
    a.li32(T0, DATA_ADDR, "t0 = the data block (the kernel saved the interrupted registers)")
    a.lw(T1, off["vsync_counter"], T0, "t1 = vsync_counter")
    a.addiu(T1, T1, 1, "  + 1")
    a.sw(T1, off["vsync_counter"], T0, "vsync_counter = t1")
    a.addiu(V0, ZERO, 0, "return 0: let other handlers of this interrupt run too")
    a.jr(RA, "back to the kernel")
    a.nop()
    a.label("_end")

    hi_lo = [(i, kind, target) for i, kind, target in a.fixups if kind in ("hi", "lo")]
    a.fixups = [f for f in a.fixups if f[1] not in ("hi", "lo")]
    for index, kind, target in hi_lo:                 # the handler's address as two 16-bit halves
        dest = a.labels[target]
        a.words[index] |= (dest >> 16) if kind == "hi" else (dest & 0xFFFF)
    return a


# ---------------------------------------------------------------- ELF, symbols, profile

def elf_image(code: bytes, data: bytes) -> bytes:
    """A static ELF32 little-endian MIPS executable with one loadable segment
    holding the code, zero padding up to DATA_ADDR, and the data block."""
    segment = code.ljust(DATA_ADDR - LOAD_ADDR, b"\0") + data
    header_size, phdr_size = 52, 32
    file_offset = 0x100                                  # where the segment starts in the file
    ident = b"\x7fELF" + bytes([1, 1, 1]) + bytes(9)     # 32-bit, little-endian, ELF version 1
    header = ident + struct.pack("<HHIIIIIHHHHHH",
                                 2,                      # e_type: executable
                                 8,                      # e_machine: MIPS
                                 1,                      # e_version
                                 LOAD_ADDR,              # e_entry: _start is the first instruction
                                 header_size,            # e_phoff: the program header follows this header
                                 0,                      # e_shoff: no section table
                                 0x20924001,             # e_flags: MIPS III, EABI64 objects, no reordering (as PS2 ELFs carry)
                                 header_size, phdr_size, 1,   # e_ehsize, e_phentsize, e_phnum
                                 40, 0, 0)               # e_shentsize, e_shnum, e_shstrndx
    phdr = struct.pack("<IIIIIIII",
                       1,                                # p_type: load
                       file_offset, LOAD_ADDR, LOAD_ADDR,
                       len(segment), len(segment),
                       7,                                # p_flags: read, write, execute
                       0x10)                             # p_align
    return (header + phdr).ljust(file_offset, b"\0") + segment


def build(out_dir: Path, discover: bool = False) -> dict:
    """Write tp.elf, tp.sym and profile.json into `out_dir` (the discovery
    variant: tq.elf, tq.sym, profile.json); return their paths and the
    addresses the tests use."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    data, off = data_block(discover)
    asm = program(off, discover)
    code = asm.code()
    name = ELF_NAME_DISCOVER if discover else ELF_NAME
    assert len(code) <= DATA_ADDR - LOAD_ADDR and len(name) <= 6
    labels = asm.labels
    elf = out_dir / name
    image = elf_image(code, data)
    elf.write_bytes(image)
    # What the emulator reports as the running program's CRC (hello.game.crc) for a
    # directly booted ELF: the exclusive-or of the file's 32-bit little-endian words.
    crc = 0
    for (word,) in struct.iter_unpack("<I", image[:len(image) & ~3]):
        crc ^= word

    # nocash-style symbols; the ones with a size are function entries (the tests probe those)
    sizes = {"_start": labels["loop_top"] - labels["_start"],
             "loop_top": labels["vblank_handler"] - labels["loop_top"],
             "vblank_handler": labels["_end"] - labels["vblank_handler"]}
    lines = [f"{addr:08x} {name}" + (f",{sizes[name]:08x}" if name in sizes else "")
             for name, addr in sorted(labels.items(), key=lambda kv: kv[1]) if name != "_end"]
    lines += [f"{DATA_ADDR + off[n]:08x} {n}" for n in ("loop_counter", "vsync_counter", "rng", "mix", "timer")]
    lines.append(f"{DATA_ADDR + off['packet']:08x} display_list")
    extra_addr = {n: EXTRA_ADDR + o for n, o in EXTRA.items()} | {"scratch_counter": SCRATCH_COUNTER_ADDR} if discover else {}
    lines += [f"{addr:08x} {n}" for n, addr in extra_addr.items()]
    sym = out_dir / (name[:-4] + ".sym")
    sym.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def mem(name, note):
        return {"addr": f"0x{DATA_ADDR + off[name]:08x}", "len": 4, "note": note}

    profile = {
        "schema": SCHEMA,
        "name": "pcsx2-agent test program (generated by agent/tests/testprog/build.py)",
        "crc": f"0x{crc:08x}",
        "tick": {"pc": f"0x{labels['loop_top']:08x}", "cpu": "ee"},
        "memory": {
            "loop_counter": mem("loop_counter", "u32, +1 at the top of every main-loop pass"),
            "vsync_counter": mem("vsync_counter", "u32, +1 in the vertical-blank-start interrupt handler"),
            "rng": mem("rng", "u32, x = x * 1664525 + 1013904223 every pass, seed 1"),
            "mix": mem("mix", "u32 checksum: odd passes mix = (mix + rng) * 33, even passes mix = mix * 33"),
            "timer": mem("timer", "EE timer 0's 16-bit count (bus clock) as read in each pass: timing-sensitive"),
            "band_rng": mem("band_rng", "colour word of the first band in the display list: a copy of rng"),
        },
        "symbols": [{"path": sym.name, "tag": "main"}],
        "extra": {"testprog": True, "reads_pad": False,
                  "note": "the program never reads the controller; tests replace pad-driven changes "
                          "by memory writes when extra.reads_pad is false"},
    }
    if discover:
        def extra(n, length, note):
            return {"addr": f"0x{extra_addr[n]:08x}", "len": length, "note": note}
        profile["name"] = "pcsx2-agent test program, discovery variant (generated by agent/tests/testprog/build.py --discover)"
        profile["memory"].update({
            "gp_counter": extra("gp_counter", 4, "u32, +1 every pass, addressed relative to gp"),
            "scratch_counter": extra("scratch_counter", 4, "u32 in the scratchpad, +1 every pass after the vertical blank started"),
            "decoy": extra("decoy", 4, f"u32, +1 on {DECOY_PERIOD - 1} passes of {DECOY_PERIOD}: not a counter"),
            "pad": extra("pad", 2, "the program's own button word: 1 = pressed, the two bytes swapped against the raw order"),
            "pad_prev": extra("pad_prev", 2, "pad of the pass before"),
            "pad_pressed": extra("pad_pressed", 2, "pad & ~pad_prev"),
            "pad_raw": extra("pad_raw", 2, "what a pad library's buffer would hold (0 = pressed); written by the test"),
            "pad_raw_copy": extra("pad_raw_copy", 2, "pad_raw as the pass before saw it"),
        })
        profile["pad"] = {"port": 0, "latency_ticks": 2, "memory": "pad"}
        profile["extra"].update({"discover_variant": True, "simulated_pad": {"raw": f"0x{extra_addr['pad_raw']:08x}"},
                                 "note": "the program never reads the controller; its pad chain starts at a word a "
                                         "test writes (testprog.SimulatedPad). Tests replace pad-driven changes by "
                                         "memory writes when extra.reads_pad is false"})
    prof = out_dir / "profile.json"
    prof.write_text(json.dumps(profile, indent=2) + "\n", encoding="utf-8")
    return {"elf": elf, "profile": prof, "symbols": sym, "labels": dict(labels), "crc": crc,
            "memory": {n: DATA_ADDR + off[n] for n in ("loop_counter", "vsync_counter", "rng", "mix", "timer", "band_rng")} | extra_addr,
            "listing": [(pc, f"{w:08x}", note) for (pc, note), w in zip(asm.notes, struct.unpack(f"<{len(code) // 4}I", code))]}


class SimulatedPad:
    """A client that stands in for the pad library of the discovery variant.

    Wraps a pcsx2dbg Client: every `step_ticks` that sets a pad state also
    writes that state into the program's pad_raw word, as the two button bytes
    a controller reports (a 0 bit = pressed, in the bit order of these tools'
    masks).  Everything else goes to the wrapped client unchanged.  A
    checkpoint restore puts the word back with the rest of memory."""

    def __init__(self, client, raw_addr: int):
        self._c, self.raw_addr = client, int(raw_addr)

    def __getattr__(self, name):
        return getattr(self._c, name)

    def step_ticks(self, ticks: int = 1, pad: dict | None = None, **kw):
        if pad is not None:
            buttons = 0 if pad.get("clear") else int(pad.get("buttons", 0))
            self._c.call("mem_write", space="ee", addr=self.raw_addr, hex=struct.pack("<H", ~buttons & 0xFFFF).hex())
        return self._c.step_ticks(ticks, pad=pad, **kw)


def main() -> int:
    args = [x for x in sys.argv[1:] if x != "--discover"]
    if len(args) != 1 or args[0].startswith("-"):
        print(__doc__)
        return 2
    built = build(Path(args[0]), discover="--discover" in sys.argv[1:])
    names = {addr: name for name, addr in built["labels"].items()}
    for pc, word, note in built["listing"]:
        if pc in names:
            print(f"{names[pc]}:")
        print(f"  {pc:08x}  {word}  {note}")
    print(f"wrote {built['elf']}, {built['symbols']}, {built['profile']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
