// SPDX-FileCopyrightText: 2026 PCSX2 agent-debug fork contributors
// SPDX-License-Identifier: GPL-3.0+
//
// agent-debug fork: a small JSON DOM parser and writer for the
// AgentDebug (protocol v2) commands. The v1 commands keep the legacy flat parser
// in DebugServer.cpp (byte-compatible); v2 commands need nested arrays/objects.
//
// The parser accepts standard JSON plus the legacy extensions v1 clients
// send: bare hexadecimal numbers (0x200010) anywhere a number may appear.
// Numbers keep both an exact 64-bit integer (when integral) and a double.

#pragma once

#include "common/Pcsx2Types.h"

#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <string>
#include <string_view>
#include <utility>
#include <vector>

namespace AgentJson
{
	struct Member; // an object's key and value; defined after Value

	struct Value
	{
		enum Type : u8
		{
			Null,
			Bool,
			Number,
			String,
			Array,
			Object
		};

		Type type = Null;
		bool b = false;
		bool isInt = false;   // integral number that fits in 64 bits
		bool negative = false;
		u64 u = 0;            // magnitude bits when isInt (two's complement when negative)
		double d = 0.0;
		std::string s;
		std::vector<Value> a;
		std::vector<Member> o;

		bool isNull() const { return type == Null; }
		bool isObject() const { return type == Object; }
		bool isArray() const { return type == Array; }
		bool isString() const { return type == String; }
		bool isNumber() const { return type == Number; }
		bool isBool() const { return type == Bool; }

		const Value* get(std::string_view key) const; // defined after Member
		bool has(std::string_view key) const { return get(key) != nullptr; }

		// Numeric coercion: numbers, "0x.." hex strings and decimal strings.
		bool toU64(u64* out) const
		{
			if (type == Number)
			{
				if (isInt)
				{
					*out = u;
					return true;
				}
				if (d >= 0 && d < 18446744073709551616.0)
				{
					*out = static_cast<u64>(d);
					return true;
				}
				return false;
			}
			if (type == String && !s.empty())
			{
				const char* p = s.c_str();
				char* end = nullptr;
				if (s.size() > 2 && p[0] == '0' && (p[1] == 'x' || p[1] == 'X'))
					*out = std::strtoull(p + 2, &end, 16);
				else if (p[0] == '-')
					*out = static_cast<u64>(std::strtoll(p, &end, 10));
				else
					*out = std::strtoull(p, &end, 10);
				return end && *end == '\0';
			}
			if (type == Bool)
			{
				*out = b ? 1 : 0;
				return true;
			}
			return false;
		}
		bool toS64(s64* out) const
		{
			u64 v;
			if (!toU64(&v))
				return false;
			*out = static_cast<s64>(v);
			return true;
		}
		bool toDouble(double* out) const
		{
			if (type == Number)
			{
				*out = d;
				return true;
			}
			u64 v;
			if (toU64(&v))
			{
				*out = static_cast<double>(static_cast<s64>(v));
				return true;
			}
			return false;
		}
	};

	// Not std::pair<std::string, Value>: while libstdc++ instantiates that pair it
	// asks whether Value is default-constructible, which needs Value's destructor,
	// which needs the pair to be complete (an error with GCC's standard library;
	// libc++ accepts it). A plain struct with the same member names has no such loop.
	struct Member
	{
		std::string first;
		Value second;

		Member(std::string key, Value value)
			: first(std::move(key))
			, second(std::move(value))
		{
		}
	};

	inline const Value* Value::get(std::string_view key) const
	{
		if (type != Object)
			return nullptr;
		for (const Member& kv : o)
		{
			if (kv.first == key)
				return &kv.second;
		}
		return nullptr;
	}

	class Parser
	{
	public:
		Parser(const char* p, size_t n)
			: m_p(p)
			, m_end(p + n)
		{
		}

		bool parse(Value* out, std::string* err)
		{
			skipWs();
			if (!parseValue(out, 0))
			{
				if (err)
					*err = m_err.empty() ? "invalid JSON" : m_err;
				return false;
			}
			skipWs();
			if (m_p != m_end)
			{
				if (err)
					*err = "trailing characters after JSON value";
				return false;
			}
			return true;
		}

	private:
		const char* m_p;
		const char* m_end;
		std::string m_err;

		void skipWs()
		{
			while (m_p < m_end && (*m_p == ' ' || *m_p == '\t' || *m_p == '\n' || *m_p == '\r'))
				m_p++;
		}

		bool fail(const char* msg)
		{
			if (m_err.empty())
				m_err = msg;
			return false;
		}

		static int hexDigit(char c)
		{
			if (c >= '0' && c <= '9')
				return c - '0';
			if (c >= 'a' && c <= 'f')
				return c - 'a' + 10;
			if (c >= 'A' && c <= 'F')
				return c - 'A' + 10;
			return -1;
		}

		static void appendUtf8(std::string& out, u32 cp)
		{
			if (cp < 0x80)
				out += static_cast<char>(cp);
			else if (cp < 0x800)
			{
				out += static_cast<char>(0xC0 | (cp >> 6));
				out += static_cast<char>(0x80 | (cp & 0x3F));
			}
			else if (cp < 0x10000)
			{
				out += static_cast<char>(0xE0 | (cp >> 12));
				out += static_cast<char>(0x80 | ((cp >> 6) & 0x3F));
				out += static_cast<char>(0x80 | (cp & 0x3F));
			}
			else
			{
				out += static_cast<char>(0xF0 | (cp >> 18));
				out += static_cast<char>(0x80 | ((cp >> 12) & 0x3F));
				out += static_cast<char>(0x80 | ((cp >> 6) & 0x3F));
				out += static_cast<char>(0x80 | (cp & 0x3F));
			}
		}

		bool parseString(std::string* out)
		{
			// *m_p == '"'
			m_p++;
			while (m_p < m_end)
			{
				const char c = *m_p++;
				if (c == '"')
					return true;
				if (c != '\\')
				{
					*out += c;
					continue;
				}
				if (m_p >= m_end)
					return fail("unterminated escape");
				const char e = *m_p++;
				switch (e)
				{
					case '"': *out += '"'; break;
					case '\\': *out += '\\'; break;
					case '/': *out += '/'; break;
					case 'b': *out += '\b'; break;
					case 'f': *out += '\f'; break;
					case 'n': *out += '\n'; break;
					case 'r': *out += '\r'; break;
					case 't': *out += '\t'; break;
					case 'u':
					{
						if (m_end - m_p < 4)
							return fail("bad \\u escape");
						u32 cp = 0;
						for (int i = 0; i < 4; i++)
						{
							const int h = hexDigit(m_p[i]);
							if (h < 0)
								return fail("bad \\u escape");
							cp = (cp << 4) | static_cast<u32>(h);
						}
						m_p += 4;
						if (cp >= 0xD800 && cp <= 0xDBFF && m_end - m_p >= 6 && m_p[0] == '\\' && m_p[1] == 'u')
						{
							u32 lo = 0;
							bool ok = true;
							for (int i = 0; i < 4; i++)
							{
								const int h = hexDigit(m_p[2 + i]);
								if (h < 0)
									ok = false;
								lo = (lo << 4) | static_cast<u32>(h < 0 ? 0 : h);
							}
							if (ok && lo >= 0xDC00 && lo <= 0xDFFF)
							{
								cp = 0x10000 + ((cp - 0xD800) << 10) + (lo - 0xDC00);
								m_p += 6;
							}
						}
						appendUtf8(*out, cp);
						break;
					}
					default:
						return fail("bad escape");
				}
			}
			return fail("unterminated string");
		}

		bool parseNumber(Value* out)
		{
			out->type = Value::Number;
			const char* start = m_p;
			bool neg = false;
			if (*m_p == '-')
			{
				neg = true;
				m_p++;
			}
			// Legacy extension: bare hex.
			if (m_end - m_p >= 2 && m_p[0] == '0' && (m_p[1] == 'x' || m_p[1] == 'X'))
			{
				m_p += 2;
				u64 v = 0;
				int digits = 0;
				while (m_p < m_end && hexDigit(*m_p) >= 0)
				{
					v = (v << 4) | static_cast<u64>(hexDigit(*m_p));
					m_p++;
					digits++;
				}
				if (digits == 0 || digits > 16)
					return fail("bad hex number");
				out->isInt = true;
				out->negative = neg;
				out->u = neg ? static_cast<u64>(-static_cast<s64>(v)) : v;
				out->d = neg ? -static_cast<double>(v) : static_cast<double>(v);
				return true;
			}
			bool integral = true;
			while (m_p < m_end && ((*m_p >= '0' && *m_p <= '9') || *m_p == '.' || *m_p == 'e' || *m_p == 'E' ||
									  *m_p == '+' || *m_p == '-'))
			{
				if (*m_p == '.' || *m_p == 'e' || *m_p == 'E')
					integral = false;
				m_p++;
			}
			const std::string text(start, m_p);
			if (text.empty() || text == "-")
				return fail("bad number");
			char* end = nullptr;
			out->d = std::strtod(text.c_str(), &end);
			if (!end || *end != '\0')
				return fail("bad number");
			if (integral)
			{
				out->isInt = true;
				out->negative = neg;
				if (neg)
					out->u = static_cast<u64>(std::strtoll(text.c_str(), nullptr, 10));
				else
					out->u = std::strtoull(text.c_str(), nullptr, 10);
			}
			return true;
		}

		bool parseValue(Value* out, int depth)
		{
			if (depth > 64)
				return fail("JSON nested too deeply");
			skipWs();
			if (m_p >= m_end)
				return fail("unexpected end of JSON");
			const char c = *m_p;
			if (c == '{')
			{
				out->type = Value::Object;
				m_p++;
				skipWs();
				if (m_p < m_end && *m_p == '}')
				{
					m_p++;
					return true;
				}
				for (;;)
				{
					skipWs();
					if (m_p >= m_end || *m_p != '"')
						return fail("expected object key");
					std::string key;
					if (!parseString(&key))
						return false;
					skipWs();
					if (m_p >= m_end || *m_p != ':')
						return fail("expected ':'");
					m_p++;
					Value v;
					if (!parseValue(&v, depth + 1))
						return false;
					out->o.emplace_back(std::move(key), std::move(v));
					skipWs();
					if (m_p < m_end && *m_p == ',')
					{
						m_p++;
						continue;
					}
					if (m_p < m_end && *m_p == '}')
					{
						m_p++;
						return true;
					}
					return fail("expected ',' or '}'");
				}
			}
			if (c == '[')
			{
				out->type = Value::Array;
				m_p++;
				skipWs();
				if (m_p < m_end && *m_p == ']')
				{
					m_p++;
					return true;
				}
				for (;;)
				{
					Value v;
					if (!parseValue(&v, depth + 1))
						return false;
					out->a.push_back(std::move(v));
					skipWs();
					if (m_p < m_end && *m_p == ',')
					{
						m_p++;
						continue;
					}
					if (m_p < m_end && *m_p == ']')
					{
						m_p++;
						return true;
					}
					return fail("expected ',' or ']'");
				}
			}
			if (c == '"')
			{
				out->type = Value::String;
				return parseString(&out->s);
			}
			if (c == 't' && m_end - m_p >= 4 && std::memcmp(m_p, "true", 4) == 0)
			{
				out->type = Value::Bool;
				out->b = true;
				m_p += 4;
				return true;
			}
			if (c == 'f' && m_end - m_p >= 5 && std::memcmp(m_p, "false", 5) == 0)
			{
				out->type = Value::Bool;
				out->b = false;
				m_p += 5;
				return true;
			}
			if (c == 'n' && m_end - m_p >= 4 && std::memcmp(m_p, "null", 4) == 0)
			{
				out->type = Value::Null;
				m_p += 4;
				return true;
			}
			if (c == '-' || (c >= '0' && c <= '9'))
				return parseNumber(out);
			return fail("unexpected character in JSON");
		}
	};

	inline bool Parse(const std::string& text, Value* out, std::string* err)
	{
		Parser p(text.data(), text.size());
		return p.parse(out, err);
	}

	// A compact JSON writer with the same comma handling as the v1 builder.
	class Writer
	{
	public:
		Writer() { m_buf.reserve(256); }

		void beginObject() { comma(); m_buf += '{'; m_need.push_back(false); }
		void endObject() { m_buf += '}'; m_need.pop_back(); if (!m_need.empty()) m_need.back() = true; }
		void beginArray() { comma(); m_buf += '['; m_need.push_back(false); }
		void endArray() { m_buf += ']'; m_need.pop_back(); if (!m_need.empty()) m_need.back() = true; }

		void key(const char* k)
		{
			comma();
			m_buf += '"';
			escape(k, std::strlen(k));
			m_buf += "\":";
			m_need.back() = false;
		}

		void str(std::string_view v) { comma(); m_buf += '"'; escape(v.data(), v.size()); m_buf += '"'; done(); }
		void i64(s64 v) { comma(); m_buf += std::to_string(v); done(); }
		void u64v(u64 v) { comma(); m_buf += std::to_string(v); done(); }
		void boolean(bool v) { comma(); m_buf += v ? "true" : "false"; done(); }
		void null() { comma(); m_buf += "null"; done(); }
		void dbl(double v, int prec = 6)
		{
			comma();
			char b[64];
			if (v != v)
				std::snprintf(b, sizeof(b), "null");
			else
				std::snprintf(b, sizeof(b), "%.*f", prec, v);
			m_buf += b;
			done();
		}
		void hex32(u32 v)
		{
			char b[16];
			std::snprintf(b, sizeof(b), "0x%08x", v);
			str(b);
		}
		void hex64(u64 v)
		{
			char b[24];
			std::snprintf(b, sizeof(b), "0x%016llx", static_cast<unsigned long long>(v));
			str(b);
		}
		// Raw, already-serialised JSON value.
		void raw(std::string_view v) { comma(); m_buf.append(v.data(), v.size()); done(); }

		void kv(const char* k, std::string_view v) { key(k); str(v); }
		void kv(const char* k, const char* v) { key(k); str(v); }
		void kv(const char* k, const std::string& v) { key(k); str(v); }
		void kv(const char* k, bool v) { key(k); boolean(v); }
		void kv(const char* k, int v) { key(k); i64(v); }
		void kv(const char* k, unsigned v) { key(k); u64v(v); }
		void kv(const char* k, long v) { key(k); i64(v); }
		void kv(const char* k, unsigned long v) { key(k); u64v(v); }
		void kv(const char* k, long long v) { key(k); i64(v); }
		void kv(const char* k, unsigned long long v) { key(k); u64v(v); }
		void kvd(const char* k, double v, int prec = 6) { key(k); dbl(v, prec); }
		void kvh32(const char* k, u32 v) { key(k); hex32(v); }
		void kvh64(const char* k, u64 v) { key(k); hex64(v); }

		const std::string& text() const { return m_buf; }
		std::string take() { return std::move(m_buf); }

	private:
		void comma()
		{
			if (!m_need.empty() && m_need.back())
				m_buf += ',';
		}
		void done()
		{
			if (!m_need.empty())
				m_need.back() = true;
		}
		void escape(const char* s, size_t n)
		{
			for (size_t i = 0; i < n; i++)
			{
				const unsigned char c = static_cast<unsigned char>(s[i]);
				switch (c)
				{
					case '"': m_buf += "\\\""; break;
					case '\\': m_buf += "\\\\"; break;
					case '\n': m_buf += "\\n"; break;
					case '\r': m_buf += "\\r"; break;
					case '\t': m_buf += "\\t"; break;
					default:
						if (c < 0x20)
						{
							char b[8];
							std::snprintf(b, sizeof(b), "\\u%04x", c);
							m_buf += b;
						}
						else
							m_buf += static_cast<char>(c);
						break;
				}
			}
		}

		std::string m_buf;
		std::vector<bool> m_need;
	};
} // namespace AgentJson
