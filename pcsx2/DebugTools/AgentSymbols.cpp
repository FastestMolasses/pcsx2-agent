// SPDX-FileCopyrightText: 2026 PCSX2 agent-debug fork contributors
// SPDX-License-Identifier: GPL-3.0+
//
// agent-debug fork: symbol sets for AgentDebug.
//
// Symbol files hold names and addresses only (the client's own names). Formats,
// detected per file:
//   nocash .sym   "0012abcd name" or "0012abcd name,size" (size in hex)
//   splat         "name = 0x0012ABCD; // type:func size:0x40"
//   csv           header row with "vram" and "name" columns (optional "size_bytes")
// A set can be conditional ("when"): active only while a guest word equals a
// value, which keeps overlay symbol sets that share addresses apart.
// Loaded names also go into the emulator's symbol database (evaluate, the
// debugger) as best effort.

#include "AgentDebugInternal.h"

#include "DebugTools/SymbolGuardian.h"

#include <algorithm>
#include <cctype>
#include <cstring>
#include <fstream>
#include <sstream>

namespace AgentDebug
{
	struct Sym
	{
		u32 addr;
		u32 size; // 0 = unknown
		std::string name;
	};

	struct SymSet
	{
		std::string tag;
		std::string path;
		std::string format;
		int cpu = 0;
		std::vector<Sym> byAddr; // sorted by addr
		std::unordered_map<std::string, u32> byName;
		bool conditional = false;
		u32 condAddr = 0, condValue = 0, condSize = 4;
		bool importedToDebugger = false;
	};

	static std::mutex s_symMutex;
	static std::vector<SymSet> s_sets;

	static bool setActive(const SymSet& s)
	{
		if (!s.conditional)
			return true;
		u32 v = 0;
		bool all = true;
		ReadGuest(s.cpu == 1 ? Space::IOP : Space::EE, s.condAddr, &v, s.condSize, &all);
		if (s.condSize == 1)
			v &= 0xFF;
		else if (s.condSize == 2)
			v &= 0xFFFF;
		return all && v == s.condValue;
	}

	static std::string trim(const std::string& s)
	{
		size_t a = 0, b = s.size();
		while (a < b && (s[a] == ' ' || s[a] == '\t' || s[a] == '\r' || s[a] == '\n'))
			a++;
		while (b > a && (s[b - 1] == ' ' || s[b - 1] == '\t' || s[b - 1] == '\r' || s[b - 1] == '\n'))
			b--;
		return s.substr(a, b - a);
	}

	static bool validName(const std::string& n)
	{
		if (n.empty() || n.size() > 255)
			return false;
		for (char c : n)
		{
			if (!(std::isalnum(static_cast<unsigned char>(c)) || c == '_' || c == '.' || c == '$' || c == '@' || c == ':'))
				return false;
		}
		return true;
	}

	static bool parseSymbolFile(const std::string& path, const std::string& formatHint, u32 base, SymSet* out, std::string* err)
	{
		std::ifstream in(path);
		if (!in)
		{
			*err = "cannot open " + path;
			return false;
		}
		std::vector<std::string> lines;
		std::string line;
		while (std::getline(in, line))
			lines.push_back(line);

		std::string format = formatHint;
		if (format.empty() || format == "auto")
		{
			format = "nocash";
			for (const auto& l : lines)
			{
				const std::string t = trim(l);
				if (t.empty() || t.rfind("//", 0) == 0 || t[0] == '#')
					continue;
				if (t.find(" = 0x") != std::string::npos || t.find("=0x") != std::string::npos)
					format = "splat";
				else if (t.rfind("vram,", 0) == 0 || t.find(",name") != std::string::npos)
					format = "csv";
				break;
			}
		}
		out->format = format;

		int csvAddr = -1, csvName = -1, csvSize = -1;
		bool csvHeader = false;
		for (const auto& raw : lines)
		{
			std::string t = trim(raw);
			if (t.empty() || t[0] == '#' || t.rfind("//", 0) == 0)
				continue;
			Sym s{0, 0, {}};
			if (format == "splat")
			{
				const size_t eq = t.find('=');
				if (eq == std::string::npos)
					continue;
				s.name = trim(t.substr(0, eq));
				std::string rest = t.substr(eq + 1);
				const size_t semi = rest.find(';');
				const std::string val = trim(semi == std::string::npos ? rest : rest.substr(0, semi));
				char* end = nullptr;
				s.addr = static_cast<u32>(std::strtoul(val.c_str(), &end, 0));
				if (!end || end == val.c_str())
					continue;
				const size_t sz = rest.find("size:");
				if (sz != std::string::npos)
					s.size = static_cast<u32>(std::strtoul(rest.c_str() + sz + 5, nullptr, 0));
			}
			else if (format == "csv")
			{
				std::vector<std::string> cols;
				std::stringstream ss(t);
				std::string c;
				while (std::getline(ss, c, ','))
					cols.push_back(trim(c));
				if (!csvHeader)
				{
					for (size_t i = 0; i < cols.size(); i++)
					{
						if (cols[i] == "vram" || cols[i] == "address" || cols[i] == "addr")
							csvAddr = static_cast<int>(i);
						else if (cols[i] == "name")
							csvName = static_cast<int>(i);
						else if (cols[i] == "size_bytes" || cols[i] == "size")
							csvSize = static_cast<int>(i);
					}
					csvHeader = true;
					if (csvAddr < 0 || csvName < 0)
					{
						*err = "csv needs vram/address and name columns";
						return false;
					}
					continue;
				}
				if (static_cast<int>(cols.size()) <= std::max(csvAddr, csvName))
					continue;
				s.addr = static_cast<u32>(std::strtoul(cols[csvAddr].c_str(), nullptr, 0));
				s.name = cols[csvName];
				if (csvSize >= 0 && static_cast<int>(cols.size()) > csvSize)
					s.size = static_cast<u32>(std::strtoul(cols[csvSize].c_str(), nullptr, 0));
			}
			else // nocash
			{
				char name[256] = {0};
				unsigned int addr = 0;
				if (std::sscanf(t.c_str(), "%08x %255s", &addr, name) != 2)
					continue;
				if (name[0] == '.')
					continue; // data directives (.byt:...) are not names
				std::string n(name);
				const size_t comma = n.find(',');
				if (comma != std::string::npos)
				{
					s.size = static_cast<u32>(std::strtoul(n.c_str() + comma + 1, nullptr, 16));
					n = n.substr(0, comma);
				}
				s.addr = addr;
				s.name = n;
			}
			if (!validName(s.name))
				continue;
			s.addr += base;
			out->byAddr.push_back(std::move(s));
		}
		std::stable_sort(out->byAddr.begin(), out->byAddr.end(), [](const Sym& a, const Sym& b) { return a.addr < b.addr; });
		for (const auto& s : out->byAddr)
			out->byName.emplace(s.name, s.addr);
		return true;
	}

	static void importToDebugger(const SymSet& set)
	{
		SymbolGuardian& g = set.cpu == 1 ? R3000SymbolGuardian : R5900SymbolGuardian;
		const std::string sourceName = "AgentDebug " + set.tag;
		g.ReadWrite([&](ccc::SymbolDatabase& db) {
			ccc::Result<ccc::SymbolSourceHandle> source = db.get_symbol_source(sourceName);
			if (!source.success())
				return;
			db.destroy_symbols_from_source(*source, true);
			for (const auto& s : set.byAddr)
			{
				if (s.size > 1)
				{
					ccc::Result<ccc::Function*> f = db.functions.create_symbol(s.name, s.addr, *source, nullptr);
					if (f.success() && *f)
						(*f)->set_size(s.size);
				}
				else
				{
					// A name the database rejects is skipped; the agent's own symbol
					// set (resolve, symbolize) still has it.
					[[maybe_unused]] const ccc::Result<ccc::Label*> label =
						db.labels.create_symbol(s.name, s.addr, *source, nullptr);
				}
			}
		});
	}

	static void removeFromDebugger(const SymSet& set)
	{
		SymbolGuardian& g = set.cpu == 1 ? R3000SymbolGuardian : R5900SymbolGuardian;
		const std::string sourceName = "AgentDebug " + set.tag;
		g.ReadWrite([&](ccc::SymbolDatabase& db) {
			ccc::Result<ccc::SymbolSourceHandle> source = db.get_symbol_source(sourceName);
			if (source.success())
				db.destroy_symbols_from_source(*source, true);
		});
	}

	bool ResolveAddress(const JV* v, int cpu, u32* out, std::string* err)
	{
		if (!v)
		{
			*err = "missing address";
			return false;
		}
		if (v->isNumber())
		{
			u64 x = 0;
			if (!v->toU64(&x))
			{
				*err = "bad number";
				return false;
			}
			*out = static_cast<u32>(x);
			return true;
		}
		if (!v->isString() || v->s.empty())
		{
			*err = "address must be a number, \"0x...\" or a symbol name";
			return false;
		}
		const std::string& s = v->s;
		if ((s[0] >= '0' && s[0] <= '9'))
		{
			u64 x = 0;
			if (!v->toU64(&x))
			{
				*err = "bad number '" + s + "'";
				return false;
			}
			*out = static_cast<u32>(x);
			return true;
		}
		std::string name = s;
		s64 off = 0;
		const size_t plus = s.find_first_of("+-", 1);
		if (plus != std::string::npos)
		{
			name = trim(s.substr(0, plus));
			const std::string o = trim(s.substr(plus + 1));
			off = static_cast<s64>(std::strtoull(o.c_str(), nullptr, 0));
			if (s[plus] == '-')
				off = -off;
		}
		std::lock_guard<std::mutex> lock(s_symMutex);
		for (auto it = s_sets.rbegin(); it != s_sets.rend(); ++it)
		{
			if (it->cpu != cpu || !setActive(*it))
				continue;
			auto f = it->byName.find(name);
			if (f != it->byName.end())
			{
				*out = static_cast<u32>(static_cast<s64>(f->second) + off);
				return true;
			}
		}
		*err = "unknown symbol '" + name + "' (load a symbol file with symbols_load)";
		return false;
	}

	bool SymbolizeAddress(u32 addr, int cpu, std::string* name, u32* offset)
	{
		std::lock_guard<std::mutex> lock(s_symMutex);
		const Sym* best = nullptr;
		for (auto it = s_sets.rbegin(); it != s_sets.rend(); ++it)
		{
			if (it->cpu != cpu || it->byAddr.empty() || !setActive(*it))
				continue;
			auto ub = std::upper_bound(it->byAddr.begin(), it->byAddr.end(), addr, [](u32 a, const Sym& s) { return a < s.addr; });
			if (ub == it->byAddr.begin())
				continue;
			const Sym& s = *(ub - 1);
			if (s.size && addr >= s.addr + s.size)
				continue;
			if (!s.size && addr - s.addr > 0x10000)
				continue;
			if (!best || s.addr > best->addr)
				best = &s;
		}
		if (!best)
			return false;
		*name = best->name;
		*offset = addr - best->addr;
		return true;
	}

	std::string Cmd_SymbolsLoad(const JV& req, std::string*)
	{
		const JV* p = req.get("path");
		if (!p || !p->isString())
			return ReplyError("path: symbol file to read (nocash .sym, splat symbol_addrs, or csv)");
		SymSet set;
		set.path = ResolveReadPath(p->s);
		set.tag = req.get("tag") && req.get("tag")->isString() ? req.get("tag")->s : set.path;
		const JV* c = req.get("cpu");
		set.cpu = (c && c->isString() && (c->s == "iop" || c->s == "IOP")) ? 1 : 0;
		u64 base = 0;
		if (const JV* b = req.get("base"))
			b->toU64(&base);
		std::string format = req.get("format") && req.get("format")->isString() ? req.get("format")->s : "auto";
		if (const JV* when = req.get("when"))
		{
			u64 a = 0, v = 0, sz = 4;
			if (!when->isObject() || !when->get("addr") || !when->get("value"))
				return ReplyError("when: {addr, value, size?}");
			when->get("addr")->toU64(&a);
			when->get("value")->toU64(&v);
			if (when->get("size"))
				when->get("size")->toU64(&sz);
			if (sz != 1 && sz != 2 && sz != 4)
				return ReplyError("when.size must be 1, 2 or 4");
			set.conditional = true;
			set.condAddr = static_cast<u32>(a);
			set.condValue = static_cast<u32>(v);
			set.condSize = static_cast<u32>(sz);
		}
		std::string err;
		if (!parseSymbolFile(set.path, format, static_cast<u32>(base), &set, &err))
			return ReplyError(err);
		const bool importDbg = !req.get("debugger") || req.get("debugger")->b;
		if (importDbg && !set.conditional)
		{
			importToDebugger(set);
			set.importedToDebugger = true;
		}
		const size_t count = set.byAddr.size();
		const std::string fmt = set.format;
		const std::string tag = set.tag;
		const bool conditional = set.conditional;
		{
			std::lock_guard<std::mutex> lock(s_symMutex);
			s_sets.erase(std::remove_if(s_sets.begin(), s_sets.end(), [&](const SymSet& s) { return s.tag == tag; }), s_sets.end());
			s_sets.push_back(std::move(set));
		}
		JW w;
		w.beginObject();
		w.kv("ok", true);
		w.kv("tag", tag);
		w.kv("format", fmt);
		w.kv("count", static_cast<unsigned long long>(count));
		w.kv("debugger", importDbg && !conditional);
		w.endObject();
		return w.take();
	}

	std::string Cmd_SymbolsUnload(const JV& req, std::string*)
	{
		const JV* t = req.get("tag");
		size_t removed = 0;
		std::vector<SymSet> gone;
		{
			std::lock_guard<std::mutex> lock(s_symMutex);
			for (auto it = s_sets.begin(); it != s_sets.end();)
			{
				if (!t || it->tag == t->s)
				{
					gone.push_back(std::move(*it));
					it = s_sets.erase(it);
					removed++;
				}
				else
					++it;
			}
		}
		for (const auto& s : gone)
		{
			if (s.importedToDebugger)
				removeFromDebugger(s);
		}
		JW w;
		w.beginObject();
		w.kv("ok", true);
		w.kv("removed", static_cast<unsigned long long>(removed));
		w.endObject();
		return w.take();
	}

	std::string Cmd_SymbolsList(const JV&, std::string*)
	{
		JW w;
		w.beginObject();
		w.kv("ok", true);
		w.key("sets");
		w.beginArray();
		std::lock_guard<std::mutex> lock(s_symMutex);
		for (const auto& s : s_sets)
		{
			w.beginObject();
			w.kv("tag", s.tag);
			w.kv("path", s.path);
			w.kv("format", s.format);
			w.kv("cpu", s.cpu == 1 ? "iop" : "ee");
			w.kv("count", static_cast<unsigned long long>(s.byAddr.size()));
			w.kv("conditional", s.conditional);
			if (s.conditional)
			{
				w.key("when");
				w.beginObject();
				w.kvh32("addr", s.condAddr);
				w.kvh32("value", s.condValue);
				w.kv("size", s.condSize);
				w.endObject();
			}
			w.kv("active", setActive(s));
			w.endObject();
		}
		w.endArray();
		w.endObject();
		return w.take();
	}

	std::string Cmd_Resolve(const JV& req, std::string*)
	{
		const JV* c = req.get("cpu");
		const int cpu = (c && c->isString() && (c->s == "iop" || c->s == "IOP")) ? 1 : 0;
		JW w;
		w.beginObject();
		w.kv("ok", true);
		if (const JV* n = req.get("name"))
		{
			u32 a = 0;
			std::string err;
			if (!ResolveAddress(n, cpu, &a, &err))
				return ReplyError(err);
			w.kvh32("addr", a);
		}
		if (const JV* a = req.get("addr"))
		{
			u64 x = 0;
			if (!a->toU64(&x))
				return ReplyError("addr: number");
			std::string name;
			u32 off = 0;
			if (SymbolizeAddress(static_cast<u32>(x), cpu, &name, &off))
			{
				w.kv("name", name);
				w.kv("offset", off);
			}
			else
				w.key("name"), w.null();
		}
		w.endObject();
		return w.take();
	}
} // namespace AgentDebug
