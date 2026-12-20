#pragma once

// ─────────────────────────────────────────────────────────────────────────────
//  zedda/parsing_utils.hpp — Shared CSV parsing utilities
//
//  ISS-008/009/010: Extracted from stream_reader.cpp and profile_builder.cpp
//  to eliminate identical duplicate implementations.
//
//  Contains:
//    fast_atod()       — fast numeric parsing via fast_float
//    fast_is_null()    — branch-minimal null check
//    fast_detect_type() — column type inference
// ─────────────────────────────────────────────────────────────────────────────

#include <cctype>
#include <cmath>
#include <cstring>
#include <limits>
#include "zedda/column_accumulator.hpp"
#include "zedda/fast_float/fast_float.h"

namespace zedda {

// ─────────────────────────────────────────────────────────────────────────────
//  fast_atod — wrapper around fast_float, works on char* + length
//
//  NaN/Inf REJECTION: CSV fields like "NaN", "inf", "-inf", "infinity" are
//  NOT valid numeric values in CSV context — they should be classified as
//  STRING or NULL.  We reject them via:
//    1. fast_float::chars_format::no_infnan  — tells fast_float to reject them
//    2. std::isfinite() post-check           — defense-in-depth
// ─────────────────────────────────────────────────────────────────────────────

static inline bool fast_atoi64(const char* s, size_t len, int64_t& out, uint64_t& out_u, bool& is_unsigned) {
    if (len == 0) return false;
    size_t start = 0;
    while (start < len && std::isspace(static_cast<unsigned char>(s[start]))) {
        ++start;
    }
    if (start == len) return false;

    bool negative = false;
    if (s[start] == '-') {
        negative = true;
        ++start;
    } else if (s[start] == '+') {
        ++start;
    }
    
    // Strip trailing whitespace
    size_t end_idx = len;
    while (end_idx > start && std::isspace(static_cast<unsigned char>(s[end_idx - 1]))) {
        --end_idx;
    }
    if (start == end_idx) return false;

    // Check if it fits in 20 digits max
    if (end_idx - start > 20) return false;

    uint64_t val = 0;
    for (size_t i = start; i < end_idx; ++i) {
        unsigned char c = static_cast<unsigned char>(s[i]);
        if (c >= '0' && c <= '9') {
            // Basic overflow protection for uint64_t bounds (18446744073709551615)
            if (val > 1844674407370955161ULL || (val == 1844674407370955161ULL && (c - '0') > 5)) {
                return false;
            }
            val = val * 10 + (c - '0');
        } else {
            return false;
        }
    }
    
    // Fit into int64_t or uint64_t bounds
    if (negative) {
        if (val > 9223372036854775808ULL) return false; // > |INT64_MIN|
        if (val == 9223372036854775808ULL) {
            out = std::numeric_limits<int64_t>::min();
        } else {
            out = -static_cast<int64_t>(val);
        }
        is_unsigned = false;
    } else {
        if (val > 9223372036854775807ULL) {
            out_u = val;
            is_unsigned = true;
        } else {
            out = static_cast<int64_t>(val);
            is_unsigned = false;
        }
    }
    return true;
}

static inline bool fast_atoi64(const char* s, size_t len, int64_t& out) {
    uint64_t dummy_u = 0;
    bool is_u = false;
    if (!fast_atoi64(s, len, out, dummy_u, is_u)) return false;
    return !is_u;
}

static inline bool fast_atod(const char* s, size_t len, double& out) {
    if (len == 0) return false;

    // Fast path: single ASCII digit '0'..'9' (covers >50% of fields in common datasets, enums, flags, bool-ints)
    if (len == 1) {
        unsigned char c = static_cast<unsigned char>(s[0]);
        if (c >= '0' && c <= '9') {
            out = static_cast<double>(c - '0');
            return true;
        }
    } else if (len <= 15) {
        // Fast path: clean integers up to 15 digits (fits strictly within IEEE 754 double precision <= 2^53 - 1)
        size_t start = 0;
        bool negative = false;
        if (s[0] == '-') {
            negative = true;
            start = 1;
        } else if (s[0] == '+') {
            start = 1;
        }

        if (start < len) {
            uint64_t val = 0;
            bool all_digits = true;
            for (size_t i = start; i < len; ++i) {
                unsigned char c = static_cast<unsigned char>(s[i]);
                if (c >= '0' && c <= '9') {
                    val = val * 10 + (c - '0');
                } else {
                    all_digits = false;
                    break;
                }
            }
            if (all_digits) {
                out = negative ? -static_cast<double>(val) : static_cast<double>(val);
                return true;
            }
        }
    }

    // Strip leading whitespace
    size_t i = 0;
    while (i < len && std::isspace(static_cast<unsigned char>(s[i]))) {
        ++i;
    }
    if (i == len) return false;

    // Strip trailing whitespace (compute effective end)
    size_t end_idx = len;
    while (end_idx > i && std::isspace(static_cast<unsigned char>(s[end_idx - 1]))) {
        --end_idx;
    }
    if (i == end_idx) return false;

    // Handle unary '+' (fast_float requires explicit opt-in for leading '+')
    if (s[i] == '+') {
        ++i;
        if (i == end_idx) return false;
    }

    // Parse with no_infnan: rejects "NaN", "inf", "-inf", "infinity"
    constexpr auto fmt = fast_float::chars_format::general
                       | fast_float::chars_format::no_infnan;
    fast_float::parse_options opts(fmt);
    auto result = fast_float::from_chars_float_advanced(s + i, s + end_idx, out, opts);
    if (result.ec != std::errc()) {
        return false;
    }

    // Ensure the entire trimmed input was consumed (no trailing garbage)
    if (result.ptr != s + end_idx) {
        return false;
    }

    // Defense-in-depth: reject non-finite results even if fast_float
    // somehow produced them (e.g., overflow to infinity)
    if (!std::isfinite(out)) {
        return false;
    }

    return true;
}

// ─────────────────────────────────────────────────────────────────────────────
//  fast_is_null — branch-minimal null check (no alloc)
//
//  FIX C-L7: All null markers are now case-insensitive (was inconsistent —
//  "NaN"/"nan" was case-insensitive but "null"/"NULL" and "none"/"None"
//  were exact-case only, so "Null", "nULL", "NONE" were not detected).
//  FIX C-L8: Single "?" is still treated as null for R/pandas backward
//  compatibility (documented behavior — "?" is a common missing-value
//  marker in survey data exports).
// ─────────────────────────────────────────────────────────────────────────────
static inline bool fast_is_null(const char* s, size_t len) {
    if (len == 0) return true;

    // Hot-path check for whitespace-only fields
    if (s[0] == ' ' || s[0] == '\t') {
        size_t i = 1;
        while (i < len && (s[i] == ' ' || s[i] == '\t')) {
            ++i;
        }
        if (i == len) return true;
    }

    switch (len) {
        case 1: return s[0] == '?';
        case 2: {
            // "NA" case-insensitive
            char a = s[0], b = s[1];
            if (a >= 'A' && a <= 'Z') a += 32;
            if (b >= 'A' && b <= 'Z') b += 32;
            return a == 'n' && b == 'a';
        }
        case 3: {
            // "NaN"/"nan" case-insensitive, OR "N/A" (case-insensitive)
            char a = s[0], b = s[1], c = s[2];
            if (a >= 'A' && a <= 'Z') a += 32;
            if (b >= 'A' && b <= 'Z') b += 32;
            if (c >= 'A' && c <= 'Z') c += 32;
            return (a == 'n' && b == 'a' && c == 'n')
                || (a == 'n' && b == '/' && c == 'a');
        }
        case 4: {
            // "null", "none", "#n/a" — all case-insensitive.
            // FIX C-L7: Was exact-case only for "null"/"NULL"/"None"/"none".
            char a = s[0], b = s[1], c = s[2], d = s[3];
            if (a >= 'A' && a <= 'Z') a += 32;
            if (b >= 'A' && b <= 'Z') b += 32;
            if (c >= 'A' && c <= 'Z') c += 32;
            if (d >= 'A' && d <= 'Z') d += 32;
            return (a == 'n' && b == 'u' && c == 'l' && d == 'l')      // null
                || (a == 'n' && b == 'o' && c == 'n' && d == 'e')      // none
                || (a == '#' && b == 'n' && c == '/' && d == 'a');     // #n/a
        }
        default: return false;
    }
}

static inline bool fast_looks_like_datetime(const char* s, size_t len) {
    if (len < 8 || len > 64) return false;
    bool has_date_sep = false;
    bool has_time_sep = false;
    int  digits = 0;
    for (size_t i = 0; i < len; ++i) {
        unsigned char c = static_cast<unsigned char>(s[i]);
        if (c >= '0' && c <= '9') {
            ++digits;
        } else if (c == '-' || c == '/') {
            has_date_sep = true;
        } else if (c == ':' || c == 'T' || c == 'Z' || c == '+' || c == '.' || c == ' ') {
            if (c == ':' || c == 'T') has_time_sep = true;
        } else {
            return false;
        }
    }
    return has_date_sep && digits >= 6 && (has_time_sep || digits >= 6);
}

// ─────────────────────────────────────────────────────────────────────────────
//  fast_detect_type — infer ColumnType from char* (no alloc)
// ─────────────────────────────────────────────────────────────────────────────
static inline ColumnType fast_detect_type(const char* s, size_t len) {
    size_t lead = 0;
    while (lead < len && std::isspace(static_cast<unsigned char>(s[lead]))) ++lead;
    size_t trail = len;
    while (trail > lead && std::isspace(static_cast<unsigned char>(s[trail - 1]))) --trail;
    s += lead;
    len = trail - lead;
    if (len == 0) return ColumnType::UNKNOWN;

    // Boolean literals
    if (len==4 && (std::memcmp(s,"true",4)==0||std::memcmp(s,"True",4)==0||std::memcmp(s,"TRUE",4)==0)) return ColumnType::BOOLEAN;
    if (len==5 && (std::memcmp(s,"false",5)==0||std::memcmp(s,"False",5)==0||std::memcmp(s,"FALSE",5)==0)) return ColumnType::BOOLEAN;
    if (len==3 && (std::memcmp(s,"yes",3)==0||std::memcmp(s,"Yes",3)==0||std::memcmp(s,"YES",3)==0)) return ColumnType::BOOLEAN;
    if (len==2 && (std::memcmp(s,"no",2)==0||std::memcmp(s,"No",2)==0||std::memcmp(s,"NO",2)==0)) return ColumnType::BOOLEAN;
    if (len==1 && (s[0]=='y' || s[0]=='Y' || s[0]=='n' || s[0]=='N')) return ColumnType::BOOLEAN;

    // Integer: optional sign, then all digits
    size_t start = (s[0]=='-'||s[0]=='+') ? 1u : 0u;
    if (start < len) {
        bool all_dig = true;
        for (size_t i = start; i < len && all_dig; ++i)
            if (!isdigit((unsigned char)s[i])) all_dig = false;
        if (all_dig) return ColumnType::INTEGER;
    }

    // Float: use fast_atod
    double dummy;
    if (fast_atod(s, len, dummy)) return ColumnType::FLOAT;

    return ColumnType::STRING;
}

// ─────────────────────────────────────────────────────────────────────────────
//  fast_parse_bool — strict case-insensitive boolean parser.
//
//  FIX C-H12: Replaces the loose `fl >= 4 && fs[0]=='t'` check that
//  matched "track", "field", "from", etc. Returns 1.0 for true, 0.0
//  for false, or -1.0 to indicate "not a recognized bool literal".
//  Accepts only: 1/0, true/false, yes/no, y/n (case-insensitive).
// ─────────────────────────────────────────────────────────────────────────────
static inline double fast_parse_bool(const char* s, size_t len) {
    auto ieq = [](const char* a, size_t alen, const char* b) {
        size_t blen = std::strlen(b);
        if (alen != blen) return false;
        for (size_t i = 0; i < blen; ++i) {
            char ca = a[i], cb = b[i];
            if (ca >= 'A' && ca <= 'Z') ca += 32;
            if (cb >= 'A' && cb <= 'Z') cb += 32;
            if (ca != cb) return false;
        }
        return true;
    };
    if (ieq(s, len, "1") || ieq(s, len, "true") || ieq(s, len, "yes") || ieq(s, len, "y"))
        return 1.0;
    if (ieq(s, len, "0") || ieq(s, len, "false") || ieq(s, len, "no") || ieq(s, len, "n"))
        return 0.0;
    return -1.0;
}

} // namespace zedda
