// SPDX-FileCopyrightText: 2026 PCSX2 agent-debug fork contributors
// SPDX-License-Identifier: GPL-3.0+
//
// agent-debug fork: taps.
//
// Audio: every SPU2 output sample (48 kHz on the IOP clock, clamped to s16 after
// master volume, before the host-side DC filter and time stretching) is appended
// to a WAV in emulated time; a marks file records, at every vsync start, the
// sample index, vsync, tick and both CPU cycle counters, so audio lines up with
// frames exactly. No host clock is involved.
//
// GS: reads of the displayed CRTC circuit(s) or the whole local memory run on the
// GS thread, in order with the GIF data the EE sent before the request (the CPU
// thread queues them). Local memory holds rendered pixels only with the software
// renderer; hardware renderers are asked to read their targets back first.

#include "AgentDebugInternal.h"

#include "CDVD/CDVD.h"
#include "Config.h"
#include "GS.h"
#include "GS/GS.h"
#include "GS/GSLocalMemory.h"
#include "GS/Renderers/Common/GSRenderer.h"
#include "IPU/IPU.h"
#include "IopHw.h"
#include "IopMem.h"
#include "MTGS.h"
#include "MTVU.h"
#include "Memory.h"
#include "R3000A.h"
#include "R5900.h"
#include "SIO/Sio.h"
#include "SPU2/defs.h"
#include "VMManager.h"

#include "common/Image.h"

#include <algorithm>
#include <cstdlib>
#include <cstring>

namespace AgentDebug
{
	// ============================================================ audio
	static int s_audioHandle = 0, s_marksHandle = 0;
	static std::string s_audioPath, s_marksPath;
	static bool s_audioPendingStart = false;
	static std::vector<s16> s_audioBuf;
	static u64 s_samples = 0;
	static u64 s_marks = 0;
	static u64 s_audioC0 = 0;
	static s32 s_peak = 0;

	static void flushAudio()
	{
		if (s_audioHandle && !s_audioBuf.empty())
		{
			std::vector<u8> bytes(reinterpret_cast<const u8*>(s_audioBuf.data()),
				reinterpret_cast<const u8*>(s_audioBuf.data()) + s_audioBuf.size() * sizeof(s16));
			AsyncWriter::Get().Write(s_audioHandle, std::move(bytes));
			s_audioBuf.clear();
		}
	}

	void OnSPU2Output(s32 left, s32 right)
	{
		// Clamped by the caller to s16 range.
		s_audioBuf.push_back(static_cast<s16>(left));
		s_audioBuf.push_back(static_cast<s16>(right));
		s_samples++;
		const s32 a = std::max(std::abs(left), std::abs(right));
		if (a > s_peak)
			s_peak = a;
		if (s_audioBuf.size() >= 8192)
			flushAudio();
	}

	static void writeWavHeader(int h, u64 dataBytes)
	{
		u8 hdr[44] = {};
		auto p32 = [&](int o, u32 v) { std::memcpy(hdr + o, &v, 4); };
		auto p16 = [&](int o, u16 v) { std::memcpy(hdr + o, &v, 2); };
		std::memcpy(hdr, "RIFF", 4);
		p32(4, static_cast<u32>(std::min<u64>(36 + dataBytes, 0xFFFFFFFFu)));
		std::memcpy(hdr + 8, "WAVEfmt ", 8);
		p32(16, 16);
		p16(20, 1);      // PCM
		p16(22, 2);      // stereo
		p32(24, 48000);  // rate
		p32(28, 48000 * 4);
		p16(32, 4);
		p16(34, 16);
		std::memcpy(hdr + 36, "data", 4);
		p32(40, static_cast<u32>(std::min<u64>(dataBytes, 0xFFFFFFFFu)));
		if (dataBytes == 0)
			AsyncWriter::Get().Write(h, hdr, sizeof(hdr));
		else
			AsyncWriter::Get().WriteAt(h, 0, hdr, sizeof(hdr));
	}

	void Audio_OnVSync()
	{
		if (s_audioPendingStart)
		{
			s_audioPendingStart = false;
			s_samples = 0;
			s_marks = 0;
			s_peak = 0;
			s_audioC0 = psxRegs.cycle;
			g_audioTapActive = true;
		}
		if (!g_audioTapActive)
			return;
		if (s_marksHandle)
		{
			u8 rec[32];
			const u32 v = static_cast<u32>(g_vsync.load(std::memory_order_relaxed));
			const u32 t = static_cast<u32>(g_tick.load(std::memory_order_relaxed));
			const u64 ee = cpuRegs.cycle, iop = psxRegs.cycle;
			std::memcpy(rec + 0, &v, 4);
			std::memcpy(rec + 4, &t, 4);
			std::memcpy(rec + 8, &ee, 8);
			std::memcpy(rec + 16, &iop, 8);
			std::memcpy(rec + 24, &s_samples, 8);
			AsyncWriter::Get().Write(s_marksHandle, rec, sizeof(rec));
			s_marks++;
		}
		flushAudio();
	}

	static void stopAudio()
	{
		if (!s_audioHandle)
			return;
		g_audioTapActive = false;
		s_audioPendingStart = false;
		flushAudio();
		writeWavHeader(s_audioHandle, s_samples * 4);
		AsyncWriter::Get().Close(s_audioHandle);
		s_audioHandle = 0;
		if (s_marksHandle)
		{
			AsyncWriter::Get().WriteAt(s_marksHandle, 16, &s_audioC0, 8);
			AsyncWriter::Get().Close(s_marksHandle);
			s_marksHandle = 0;
		}
	}

	void Audio_Shutdown()
	{
		stopAudio();
	}

	std::string Cmd_AudioTap(const JV& req, std::string*)
	{
		const std::string action = req.get("action") && req.get("action")->isString() ? req.get("action")->s : "status";
		JW w;
		if (action == "start")
		{
			if (!VMValid())
				return ReplyError("no VM");
			const JV* p = req.get("path");
			if (!p || !p->isString())
				return ReplyError("path: the .wav to write (under the write root); marks go to <path>.marks");
			std::string path, err;
			if (!ResolveWritePath(p->s, true, &path, &err))
				return ReplyError(err);
			bool busy = false;
			RunOnCPU([&]() {
				if (s_audioHandle)
				{
					busy = true;
					return;
				}
				s_audioHandle = AsyncWriter::Get().Open(path, true, &err);
				if (!s_audioHandle)
					return;
				writeWavHeader(s_audioHandle, 0);
				s_marksHandle = AsyncWriter::Get().Open(path + ".marks", true, &err);
				u8 mh[32] = {};
				std::memcpy(mh, "PXAUDMK1", 8);
				const u32 ver = 1, recSize = 32, rate = 48000;
				std::memcpy(mh + 8, &ver, 4);
				std::memcpy(mh + 12, &recSize, 4);
				// 16: u64 c0 (IOP cycle at sample 0), written at stop.
				std::memcpy(mh + 24, &rate, 4);
				if (s_marksHandle)
					AsyncWriter::Get().Write(s_marksHandle, mh, sizeof(mh));
				s_audioPath = path;
				s_marksPath = path + ".marks";
				s_audioPendingStart = true; // sample 0 = the next vsync start
			});
			if (busy)
				return ReplyError("the audio tap is already running (stop it first)");
			if (!s_audioHandle)
				return ReplyError(err);
			w.beginObject();
			w.kv("ok", true);
			w.kv("path", path);
			w.kv("marks", path + ".marks");
			w.kv("note", "sample 0 is the next vsync start; 48000 Hz s16 stereo in emulated time");
			w.endObject();
			return w.take();
		}
		if (action == "stop")
		{
			u64 samples = 0, marks = 0;
			s32 peak = 0;
			RunOnCPU([&]() {
				samples = s_samples;
				marks = s_marks;
				peak = s_peak;
				stopAudio();
			});
			AsyncWriter::Get().Drain();
			w.beginObject();
			w.kv("ok", true);
			w.kv("path", s_audioPath);
			w.kv("marks", s_marksPath);
			w.kv("samples", static_cast<unsigned long long>(samples));
			w.kvd("seconds", samples / 48000.0, 3);
			w.kv("vsync_marks", static_cast<unsigned long long>(marks));
			w.kv("peak", peak);
			w.endObject();
			return w.take();
		}
		w.beginObject();
		w.kv("ok", true);
		w.kv("active", g_audioTapActive || s_audioPendingStart);
		w.kv("samples", static_cast<unsigned long long>(s_samples));
		w.kv("path", s_audioPath);
		w.endObject();
		return w.take();
	}

	// ============================================================ GS
	struct DisplayRead
	{
		u32 circuit;
		u32 bp, fbw, psm, x, y, w, h;
	};

	static u64 gsPriv(u32 off)
	{
		u64 v;
		std::memcpy(&v, g_RealGSMem + off, 8);
		return v;
	}

	// The CRTC read rectangle of each enabled circuit, from the registers as the EE
	// last wrote them (PS2 GS behaviour: width = (DW+1)/(MAGH+1), height =
	// (DH+1)/(MAGV+1), halved when interlaced in field mode).
	static std::vector<DisplayRead> displayReads(u64* regs)
	{
		regs[0] = gsPriv(0x0000); // PMODE
		regs[1] = gsPriv(0x0010); // SMODE1
		regs[2] = gsPriv(0x0020); // SMODE2
		regs[3] = gsPriv(0x0070); // DISPFB1
		regs[4] = gsPriv(0x0080); // DISPLAY1
		regs[5] = gsPriv(0x0090); // DISPFB2
		regs[6] = gsPriv(0x00A0); // DISPLAY2
		regs[7] = gsPriv(0x00E0); // BGCOLOR
		std::vector<DisplayRead> out;
		const u64 pmode = regs[0], smode2 = regs[2];
		const bool interlaced = smode2 & 1, ffmd = (smode2 >> 1) & 1;
		for (int c = 0; c < 2; c++)
		{
			if (!((pmode >> c) & 1))
				continue;
			const u64 fb = regs[3 + c * 2], disp = regs[4 + c * 2];
			DisplayRead r;
			r.circuit = static_cast<u32>(c + 1);
			r.bp = static_cast<u32>(fb & 0x1FF) * 32;
			r.fbw = static_cast<u32>((fb >> 9) & 0x3F);
			r.psm = static_cast<u32>((fb >> 15) & 0x1F);
			r.x = static_cast<u32>((fb >> 32) & 0x7FF);
			r.y = static_cast<u32>((fb >> 43) & 0x7FF);
			const u32 magh = static_cast<u32>((disp >> 23) & 0xF) + 1;
			const u32 magv = static_cast<u32>((disp >> 27) & 0x3) + 1;
			const u32 dw = static_cast<u32>((disp >> 32) & 0xFFF) + 1;
			const u32 dh = static_cast<u32>((disp >> 44) & 0x7FF) + 1;
			r.w = dw / magh;
			r.h = dh / magv;
			if (interlaced && ffmd)
				r.h = (r.h + 1) >> 1;
			if (r.fbw == 0 || r.w == 0 || r.h == 0 || r.w > 2048 || r.h > 2048)
				continue;
			out.push_back(r);
		}
		return out;
	}

	static u32 toRGBA(u32 c, u32 psm)
	{
		switch (psm)
		{
			case 0: // PSMCT32
				return c;
			case 1: // PSMCT24
				return (c & 0x00FFFFFFu) | 0xFF000000u;
			case 2:  // PSMCT16
			case 10: // PSMCT16S
			{
				const u32 r = c & 0x1F, g = (c >> 5) & 0x1F, b = (c >> 10) & 0x1F;
				const u32 a = (c & 0x8000) ? 0x80 : 0x00;
				return ((r << 3) | (r >> 2)) | (((g << 3) | (g >> 2)) << 8) | (((b << 3) | (b >> 2)) << 16) | (a << 24);
			}
			default:
				return c;
		}
	}

	// 0.11.0: GS reads with a hardware renderer are neither exact nor neutral for
	// the GS: the read asks the renderer to download its render targets into
	// local memory, which changes the GS entry of a later save state (measured:
	// agent/docs/EXACTNESS.md, GS-03). The replies of the GS reads say so.
	const char* GS_ReadWarning()
	{
		if (EmuConfig.GS.Renderer == GSRendererType::SW)
			return nullptr;
		return "not the software renderer: GS reads are approximate and change the GS entry of a later save state "
			   "(renderer 13 reads exactly and changes nothing)";
	}

	// GS thread: make local memory current for a rectangle, then read it.
	static void readRect(const DisplayRead& d, std::vector<u32>* out)
	{
		GSRenderer* r = g_gs_renderer.get();
		out->assign(static_cast<size_t>(d.w) * d.h, 0);
		if (!r)
			return;
		r->Flush(GSState::GSFlushReason::DOWNLOADFIFO);
		GIFRegBITBLTBUF bb = {};
		bb.SBP = d.bp;
		bb.SBW = d.fbw;
		bb.SPSM = d.psm;
		r->InvalidateLocalMem(bb, GSVector4i(d.x, d.y, d.x + d.w, d.y + d.h));
		const GSLocalMemory& mem = r->m_mem;
		const auto rp = GSLocalMemory::m_psm[d.psm].rp;
		u32* dst = out->data();
		for (u32 y = 0; y < d.h; y++)
		{
			for (u32 x = 0; x < d.w; x++)
				*dst++ = toRGBA((mem.*rp)(static_cast<int>((d.x + x) & 2047), static_cast<int>((d.y + y) & 2047), d.bp, d.fbw), d.psm);
		}
	}

	void GS_CaptureDisplayAsync(u64 frame, std::function<void(std::vector<FieldImage>&&)> sink)
	{
		// CPU thread.
		u64 regs[8];
		std::vector<DisplayRead> reads = displayReads(regs);
		const u64 vs = g_vsync.load(), tk = g_tick.load();
		if (THREAD_VU1)
			vu1Thread.WaitVU(); // VU1 XGKICKs of this frame reach the GS ring first
		MTGS::RunOnGSThread([reads, frame, vs, tk, regs0 = std::vector<u64>(regs, regs + 8), sink = std::move(sink)]() {
			std::vector<FieldImage> imgs;
			for (const auto& d : reads)
			{
				FieldImage f;
				f.frame = frame;
				f.vsync = vs;
				f.tick = tk;
				f.circuit = d.circuit;
				f.w = d.w;
				f.h = d.h;
				f.psm = d.psm;
				for (int i = 0; i < 8; i++)
					f.regs[i] = regs0[i];
				readRect(d, &f.rgba);
				imgs.push_back(std::move(f));
			}
			sink(std::move(imgs));
		});
	}

	bool GS_ReadVRAM(std::vector<u8>* out, std::string* err)
	{
		if (!VMValid())
		{
			*err = "no VM";
			return false;
		}
		bool ok = false;
		RunOnCPU([&]() {
			MTGS::RunOnGSThread([out, &ok]() {
				GSRenderer* r = g_gs_renderer.get();
				if (!r)
					return;
				r->Flush(GSState::GSFlushReason::DOWNLOADFIFO);
				GIFRegBITBLTBUF bb = {};
				bb.SBP = 0;
				bb.SBW = 32;
				bb.SPSM = 0;
				r->InvalidateLocalMem(bb, GSVector4i(0, 0, 2048, 512));
				out->assign(r->m_mem.vm8(), r->m_mem.vm8() + GSLocalMemory::m_vmsize);
				ok = true;
			});
			MTGS::WaitGS(false);
		});
		if (!ok)
			*err = "GS renderer not available";
		return ok;
	}

	std::string Cmd_GSField(const JV& req, std::string* blob)
	{
		if (!VMValid())
			return ReplyError("no VM");
		const std::string format = req.get("format") && req.get("format")->isString() ? req.get("format")->s : "png";
		std::string path, err;
		if (format != "blob")
		{
			const JV* p = req.get("path");
			if (!p || !p->isString())
				return ReplyError("path: output file (png or raw RGBA) under the write root; or format:\"blob\"");
			if (!ResolveWritePath(p->s, true, &path, &err))
				return ReplyError(err);
		}
		u64 circuit = 0;
		if (const JV* c = req.get("circuit"))
			c->toU64(&circuit);
		std::vector<FieldImage> imgs;
		std::mutex m;
		RunOnCPU([&]() {
			GS_CaptureDisplayAsync(Store_Active() ? Store_CurrentFrame() : 0, [&](std::vector<FieldImage>&& v) {
				std::lock_guard<std::mutex> lock(m);
				imgs = std::move(v);
			});
			MTGS::WaitGS(false);
		});
		std::lock_guard<std::mutex> lock(m);
		if (imgs.empty())
			return ReplyError("no enabled display circuit (PMODE) or an empty display rectangle");
		const FieldImage* img = &imgs.back();
		for (const auto& f : imgs)
		{
			if (circuit && f.circuit == circuit)
				img = &f;
		}
		JW w;
		w.beginObject();
		w.kv("ok", true);
		w.kv("circuit", img->circuit);
		w.kv("width", img->w);
		w.kv("height", img->h);
		w.kv("psm", img->psm);
		const char* names[8] = {"PMODE", "SMODE1", "SMODE2", "DISPFB1", "DISPLAY1", "DISPFB2", "DISPLAY2", "BGCOLOR"};
		w.key("regs");
		w.beginObject();
		for (int i = 0; i < 8; i++)
			w.kvh64(names[i], img->regs[i]);
		w.endObject();
		w.kvh64("rgba_xxh3", Hash64(img->rgba.data(), img->rgba.size() * 4));
		w.kv("renderer", static_cast<int>(EmuConfig.GS.Renderer));
		if (const char* note = GS_ReadWarning())
			w.kv("renderer_warning", note);
		if (format == "blob")
		{
			w.kv("blob", static_cast<unsigned long long>(img->rgba.size() * 4));
			blob->assign(reinterpret_cast<const char*>(img->rgba.data()), img->rgba.size() * 4);
		}
		else if (format == "rgba")
		{
			if (!WriteWholeFile(path, img->rgba.data(), img->rgba.size() * 4, &err))
				return ReplyError(err);
			w.kv("path", path);
		}
		else
		{
			std::vector<u32> px = img->rgba;
			for (u32& c : px)
				c |= 0xFF000000u; // PNG: opaque (PS2 alpha is not display alpha)
			RGBA8Image image(img->w, img->h, std::move(px));
			if (!image.SaveToFile(path.c_str()))
				return ReplyError("cannot write PNG " + path);
			w.kv("path", path);
		}
		w.endObject();
		return w.take();
	}

	// GS dump of the next N frames in upstream's .gs format (initial GS state,
	// privileged registers, every GIF transfer and vsync), replayable headless by
	// pcsx2-gsrunner from this fork. Compression follows [EmuCore/GS]
	// GSDumpCompression (zstd by default).
	std::string Cmd_GSDump(const JV& req, std::string*)
	{
		if (!VMValid())
			return ReplyError("no VM");
		const JV* p = req.get("path");
		if (!p || !p->isString())
			return ReplyError("path: dump base path under the write root (extension added by the GS)");
		u64 frames = 1;
		if (const JV* f = req.get("frames"))
			f->toU64(&frames);
		if (frames == 0 || frames > 3600)
			return ReplyError("frames: 1..3600");
		std::string base, err;
		if (!ResolveWritePath(p->s, true, &base, &err))
			return ReplyError(err);
		RunOnCPU([&]() {
			MTGS::RunOnGSThread([pngPath = base + ".png", frames]() { GSQueueSnapshot(pngPath, static_cast<u32>(frames)); });
		});
		JW w;
		w.beginObject();
		w.kv("ok", true);
		w.kv("base", base);
		w.kv("frames", static_cast<unsigned long long>(frames));
		w.kv("note", "recording starts at the next vsync; <base>.gs.zst (or .gs.xz/.gs) is complete after the frames "
					 "have run, plus <base>.png (the presented frame, when available)");
		w.endObject();
		return w.take();
	}

	std::string Cmd_GSVram(const JV& req, std::string* blob)
	{
		std::vector<u8> vram;
		std::string err;
		if (!GS_ReadVRAM(&vram, &err))
			return ReplyError(err);
		JW w;
		w.beginObject();
		w.kv("ok", true);
		w.kv("bytes", static_cast<unsigned long long>(vram.size()));
		w.kvh64("xxh3", Hash64(vram.data(), vram.size()));
		w.kv("layout", "GS local memory as stored (swizzled pages/blocks)");
		w.kv("renderer", static_cast<int>(EmuConfig.GS.Renderer));
		if (const char* note = GS_ReadWarning())
			w.kv("renderer_warning", note);
		const JV* p = req.get("path");
		if (p && p->isString())
		{
			std::string path;
			if (!ResolveWritePath(p->s, true, &path, &err))
				return ReplyError(err);
			if (!WriteWholeFile(path, vram.data(), vram.size(), &err))
				return ReplyError(err);
			w.kv("path", path);
		}
		else
		{
			w.kv("blob", static_cast<unsigned long long>(vram.size()));
			blob->assign(reinterpret_cast<const char*>(vram.data()), vram.size());
		}
		w.endObject();
		return w.take();
	}

	// ============================================================ activity (0.11.0)
	// What the emulated devices are in the middle of, read from the emulator's own
	// device state (nothing is written, no handler runs): a disc read in flight,
	// the IPU decoding, DMA channels started, a memory card being addressed, SPU2
	// voices sounding, and the events both CPUs have scheduled. A client uses it
	// to find the instants at which a save state has the most to carry (the
	// "awkward moments" of agent/tests/test_moments.py). On a paused VM the
	// values belong to the stop; on a running one they are a sample.
	std::string Cmd_Activity(const JV&, std::string*)
	{
		if (!VMValid())
			return ReplyError("no VM");
		struct Card
		{
			u32 port, slot, sector, transfer;
			u8 command;
		};
		struct Snap
		{
			bool paused = false;
			u64 vsync = 0, ee = 0, iop = 0;
			u32 eePending = 0, iopPending = 0;
			// CDVD
			bool reading = false, waitingDma = false, spinning = false;
			u32 nCommand = 0, action = 0, ready = 0, status = 0, sector = 0, seekTo = 0, buffered = 0;
			s32 sectorsLeft = 0;
			// IPU
			bool ipuBusy = false, ipuCmdBusy = false;
			u32 ipuIfc = 0, ipuOfc = 0;
			// DMA
			u32 eeDma = 0, iopDma = 0;
			// memory cards
			bool cardBusy = false;
			std::vector<Card> cards;
			// SPU2
			u32 voices[2] = {0, 0};
		} s;
		const auto sample = [&]() {
			s.paused = VMPaused() && !InExecute();
			s.vsync = g_vsync.load();
			s.ee = cpuRegs.cycle;
			s.iop = psxRegs.cycle;
			s.eePending = cpuRegs.interrupt;
			s.iopPending = psxRegs.interrupt;
			s.reading = cdvd.Reading != 0;
			s.waitingDma = cdvd.WaitingDMA != 0;
			s.spinning = cdvd.Spinning;
			s.nCommand = cdvd.nCommand;
			s.action = cdvd.Action;
			s.ready = cdvd.Ready;
			s.status = cdvd.Status;
			s.sector = cdvd.CurrentSector;
			s.seekTo = cdvd.SeekToSector;
			s.buffered = cdvd.nextSectorsBuffered;
			s.sectorsLeft = cdvd.SectorCnt;
			s.ipuBusy = ipuRegs.ctrl.BUSY != 0;
			s.ipuCmdBusy = ipuRegs.cmd.BUSY != 0;
			s.ipuIfc = ipuRegs.ctrl.IFC;
			s.ipuOfc = ipuRegs.ctrl.OFC;
			// The start bit (bit 8) of each EE channel's CHCR, channels 0..9.
			static constexpr u32 eeChcr[10] = {0x8000, 0x9000, 0xA000, 0xB000, 0xB400, 0xC000, 0xC400, 0xC800, 0xD000, 0xD400};
			for (u32 i = 0; i < 10; i++)
			{
				if (psHu32(eeChcr[i]) & 0x100)
					s.eeDma |= 1u << i;
			}
			// The busy bit (bit 24) of each IOP channel's CHCR, channels 0..12 (5 does not exist).
			static constexpr u32 iopChcr[13] = {0x1088, 0x1098, 0x10a8, 0x10b8, 0x10c8, 0, 0x10e8, 0x1508, 0x1518, 0x1528, 0x1538, 0x1548, 0x1558};
			for (u32 i = 0; i < 13; i++)
			{
				if (iopChcr[i] && (psxHu32(iopChcr[i]) & 0x01000000))
					s.iopDma |= 1u << i;
			}
			s.cardBusy = MemcardBusy::IsBusy();
			for (u32 port = 0; port < 2; port++)
			{
				for (u32 slot = 0; slot < 4; slot++)
				{
					if (slot != 0 && !FileMcd_IsPresent(port, slot))
						continue;
					const _mcd& m = mcds[port][slot];
					s.cards.push_back({port, slot, m.sectorAddr, m.transferAddr, m.currentCommand});
				}
			}
			for (u32 c = 0; c < 2; c++)
			{
				for (u32 v = 0; v < V_Core::NumVoices; v++)
				{
					if (Cores[c].Voices[v].ADSR.Phase != V_ADSR::PHASE_STOPPED)
						s.voices[c]++;
				}
			}
		};
		if (VMPaused())
			RunOnCPU(sample);
		else
			sample();
		JW w;
		w.beginObject();
		w.kv("ok", true);
		w.kv("paused", s.paused);
		w.kv("vsync", static_cast<unsigned long long>(s.vsync));
		w.kv("ee_cycle", static_cast<unsigned long long>(s.ee));
		w.kv("iop_cycle", static_cast<unsigned long long>(s.iop));
		w.key("cdvd");
		w.beginObject();
		w.kv("reading", s.reading);
		w.kv("waiting_dma", s.waitingDma);
		w.kv("spinning", s.spinning);
		w.kvh32("n_command", s.nCommand);
		w.kv("action", static_cast<unsigned long long>(s.action));
		w.kvh32("ready", s.ready);
		w.kvh32("status", s.status);
		w.kv("sector", static_cast<unsigned long long>(s.sector));
		w.kv("seek_to_sector", static_cast<unsigned long long>(s.seekTo));
		w.kv("sectors_left", static_cast<long long>(s.sectorsLeft));
		w.kv("sectors_buffered", static_cast<unsigned long long>(s.buffered));
		w.endObject();
		w.key("ipu");
		w.beginObject();
		w.kv("busy", s.ipuBusy);
		w.kv("command_busy", s.ipuCmdBusy);
		w.kv("input_fifo", static_cast<unsigned long long>(s.ipuIfc));
		w.kv("output_fifo", static_cast<unsigned long long>(s.ipuOfc));
		w.kv("to_ipu_dma", (s.eeDma & (1u << 4)) != 0);
		w.kv("from_ipu_dma", (s.eeDma & (1u << 3)) != 0);
		w.endObject();
		w.key("dma");
		w.beginObject();
		w.kvh32("ee_started", s.eeDma);   // bit n = EE channel n (0 VIF0, 1 VIF1, 2 GIF, 3 fromIPU, 4 toIPU, 5 SIF0, 6 SIF1, 7 SIF2, 8 fromSPR, 9 toSPR)
		w.kvh32("iop_busy", s.iopDma);    // bit n = IOP channel n (3 CDVD, 4 and 7 SPU2, 9 and 10 SIF0 / SIF1, 11 and 12 SIO2)
		w.endObject();
		w.key("memcard");
		w.beginObject();
		w.kv("busy", s.cardBusy); // upstream's write guard: true for 300 vsyncs after a card write; state_load is refused meanwhile
		w.key("cards");
		w.beginArray();
		for (const Card& c : s.cards)
		{
			w.beginObject();
			w.kv("port", static_cast<int>(c.port));
			w.kv("slot", static_cast<int>(c.slot));
			w.kvh32("command", c.command);
			w.kv("sector", static_cast<unsigned long long>(c.sector));
			w.kv("transfer_addr", static_cast<unsigned long long>(c.transfer));
			w.endObject();
		}
		w.endArray();
		w.endObject();
		w.key("spu2");
		w.beginObject();
		w.key("voices_on");
		w.beginArray();
		w.i64(s.voices[0]);
		w.i64(s.voices[1]);
		w.endArray();
		w.endObject();
		w.key("events");
		w.beginObject();
		w.kvh32("ee_pending", s.eePending);   // cpuRegs.interrupt: one bit per scheduled EE event
		w.kvh32("iop_pending", s.iopPending); // psxRegs.interrupt: one bit per scheduled IOP event
		w.endObject();
		w.endObject();
		return w.take();
	}
} // namespace AgentDebug
