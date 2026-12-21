// ─────────────────────────────────────────────────────────────────
//  zedda — profile_builder.cpp
//
//  PARALLEL multi-threaded CSV profiler:
//  1. Open file once  → get column names only (no double read)
//  2. Probe file size → divide into N equal byte chunks
//  3. Spawn N threads → each parses its chunk independently
//     - zero-copy string_view field parsing (no heap allocation per field)
//     - fast_atod: strtod on stack buffer (no std::string alloc)
//  4. Join threads → merge with parallel Welford formula (exact)
//  5. Assemble DatasetProfile
//
//  Result: 5–8x faster on large files vs single-threaded version.
// ─────────────────────────────────────────────────────────────────
#include "zedda/profile_builder.hpp"

#include <cstring>
#include <cstdlib>
#include <cctype>
#include <cmath>
#include <cstdio>
#include <chrono>
#include <stdexcept>
#include <algorithm>
#include <string_view>
#include <thread>        // for hardware_concurrency only
#include <future>
#include <vector>
#include "zedda/BS_thread_pool.hpp"
#include "zedda/parsing_utils.hpp"
#include "zedda/mmap_reader.hpp"  // ISS-008: shared fast_atod, fast_is_null, fast_detect_type
#include "zedda/simd_scanner.hpp"

// ── Portable 64-bit file seeking ─────────────────────────────────
#ifdef _MSC_VER
#  include <intrin.h>
#endif
#ifdef _WIN32
#  include <io.h>
#  define ZEDDA_FSEEK  _fseeki64
#  define ZEDDA_FTELL  _ftelli64
   typedef long long zedda_off_t;
#else
#  define ZEDDA_FSEEK  fseeko
#  define ZEDDA_FTELL  ftello
   typedef off_t zedda_off_t;
#endif

namespace zedda {

ProfileBuilder::ProfileBuilder(const std::string& path,
                               StreamReaderConfig  config)
    : path_(path), config_(config) {}

// ISS-008/009/010: fast_is_null, fast_atod, and fast_detect_type are now
// shared via include/zedda/parsing_utils.hpp — removed ~100 lines of
// duplicate code that was identical to stream_reader.cpp.
// ─────────────────────────────────────────────────────────────────
//  parse_fields_sv — zero-copy CSV line parser
//
//  Fills 'fields' with string_views pointing directly into 'line' (or into
//  'storage' for fields that needed escape-unescaping).
// ─────────────────────────────────────────────────────────────────────────────
static void parse_fields_sv(
    const char* line, size_t len,
    char delim, char quote, char escape,
    std::vector<std::string_view>& fields,
    std::string& arena)
{
    fields.clear();
    arena.clear();

    if (len == 0 || std::memchr(line, quote, len) == nullptr) {
        static const auto split_delim = get_active_delim_splitter();
        split_delim(line, len, delim, fields);
        return;
    }

    if (arena.capacity() < len) {
        arena.reserve(std::max(size_t(4096), len));
    }
    static const auto simd_scan = get_active_scanner();
    const char* p          = line;
    const char* end        = line + len;
    const char* field_start= p;
    bool        in_q       = false;
    bool        field_was_quoted = false;
    bool        has_escape = false;

    const char* close_quote_ptr = nullptr;
    auto push_field = [&](const char* field_end) {
        size_t flen = static_cast<size_t>(field_end - field_start);
        if (field_was_quoted && close_quote_ptr != nullptr && close_quote_ptr + 1 < field_end) {
            size_t start_idx = arena.size();
            const char* q = field_start;
            while (q < field_end) {
                if (q == close_quote_ptr) {
                    ++q;
                    continue;
                }
                if (has_escape && escape != '\0' && *q == escape && q + 1 < close_quote_ptr) {
                    arena.push_back(*(q + 1));
                    q += 2;
                } else if (has_escape && *q == quote && q + 1 < close_quote_ptr && *(q + 1) == quote) {
                    arena.push_back(quote);
                    q += 2;
                } else {
                    arena.push_back(*q);
                    ++q;
                }
            }
            fields.emplace_back(arena.data() + start_idx, arena.size() - start_idx);
            return;
        }
        if (field_was_quoted && flen > 0 && field_start[flen - 1] == quote) --flen;
        if (has_escape) {
            size_t start_idx = arena.size();
            size_t i = 0;
            while (i < flen) {
                char ch = field_start[i];
                if (escape != '\0' && ch == escape && i + 1 < flen) {
                    arena.push_back(field_start[i + 1]);
                    i += 2;
                    continue;
                } else if (ch == quote && i + 1 < flen && field_start[i + 1] == quote) {
                    arena.push_back(quote);
                    i += 2;
                    continue;
                } else {
                    arena.push_back(ch);
                }
                ++i;
            }
            fields.emplace_back(arena.data() + start_idx, arena.size() - start_idx);
        } else {
            fields.emplace_back(field_start, flen);
        }
    };

    while (p < end) {
        if (!in_q) {
            size_t curr_pos = static_cast<size_t>(p - line);
            size_t next_pos = simd_scan(line, len, curr_pos, delim, quote);
            if (next_pos > curr_pos) {
                p = line + next_pos;
                if (p >= end) break;
            }
        }
        char c = *p;
        if (in_q) {
            if (escape != '\0' && c == escape && p + 1 < end) {
                ++p;
                has_escape = true;
            } else if (c == quote && p + 1 < end && *(p + 1) == quote) {
                ++p; // escaped quote — skip the second one
                has_escape = true;
            } else if (c == quote) {
                in_q = false;
                close_quote_ptr = p;
            }
        } else {
            if (c == quote) {
                if (p == field_start) {
                    in_q = true;
                    field_was_quoted = true;
                    field_start = p + 1;   // skip opening quote
                    close_quote_ptr = nullptr;
                }
                // Treat mid-field quotes in unquoted fields as literal characters.
            } else if (c == delim) {
                push_field(p);
                field_start = p + 1;
                field_was_quoted = false;
                close_quote_ptr = nullptr;
                has_escape = false;
            }
        }
        ++p;
    }
    // Last field
    push_field(end);
}

// Overload taking delimiter, quote, and escape characters.
static void parse_fields_sv(
    const char* line, size_t len,
    char delim, char quote, char escape,
    std::vector<std::string_view>& fields)
{
    thread_local std::string tls_arena;
    parse_fields_sv(line, len, delim, quote, escape, fields, tls_arena);
}

// ─────────────────────────────────────────────────────────────────
//  ThreadResult — holds one worker thread's partial results
// ─────────────────────────────────────────────────────────────────
struct ThreadResult {
    std::vector<ColumnAccumulator> accs;
    std::vector<HyperLogLog>       hlls;
    std::vector<ColumnPairAccumulator> pair_accs;
    int64_t rows_done = 0;
    bool hit_sample_limit = false;
    bool success = false;  // ISS-002: tracks whether this thread completed without error
    std::string error_message;  // FIX PERF-4: human-readable reason on failure
};

// ─────────────────────────────────────────────────────────────────
//  do_thread_work — parse a byte range of the CSV file
//
//  Designed to run in its own thread. All state is local — no locks.
//
//  byte_start: inclusive byte offset for this thread
//  byte_end:   exclusive byte offset (this thread stops here)
//  skip_header: true for thread 0 — skips the CSV header row
// ─────────────────────────────────────────────────────────────────
// SEC-C01: Maximum NUMERIC columns for correlation computation.
// FIX PERF-1: Lowered from 1000 → 50 numeric columns.
// At 50 numeric cols: 1,225 pairs × 700k rows = 857M iterations → minutes.
// At 1000 cols: 499,500 pairs × 700k rows = 349 BILLION iterations → OOM.
// Users who need correlation on wide datasets must pass correlate=True.
static constexpr size_t MAX_CORR_NUMERIC_COLS = 50;

struct PrePassColStats {
    int64_t num_bool   = 0;
    int64_t num_int    = 0;
    int64_t num_int_01 = 0;
    int64_t num_float  = 0;
    int64_t num_str    = 0;
};

static bool csv_scan_quote_state(
    const char* s,
    size_t len,
    char delim,
    char quote_char,
    char escape_char,
    bool in_q = false,
    bool at_field_start = true)
{
    size_t i = 0;
    while (i < len) {
        char ch = s[i];
        if (in_q) {
            if (escape_char != '\0' && ch == escape_char && i + 1 < len) {
                i += 2;
                continue;
            }
            if (ch == quote_char && i + 1 < len && s[i + 1] == quote_char) {
                i += 2;
                continue;
            }
            if (ch == quote_char) {
                in_q = false;
                at_field_start = false;
            }
        } else {
            if (ch == delim || ch == '\n') {
                at_field_start = true;
            } else if (ch == quote_char && at_field_start) {
                in_q = true;
                at_field_start = false;
            } else if (ch != '\r') {
                at_field_start = false;
            }
        }
        ++i;
    }
    return in_q;
}

static std::vector<ColumnType> pre_pass_types(
    const char* file_data,
    size_t file_size,
    StreamReaderConfig cfg,
    size_t ncols)
{
    std::vector<ColumnType> global_types(ncols, ColumnType::UNKNOWN);
    if (ncols == 0 || !file_data || file_size == 0) return global_types;

    size_t pos = 0;
    if (file_size >= 3
        && static_cast<unsigned char>(file_data[0]) == 0xEF
        && static_cast<unsigned char>(file_data[1]) == 0xBB
        && static_cast<unsigned char>(file_data[2]) == 0xBF) {
        pos = 3;
    }
    if (cfg.has_header) {
        while (pos < file_size && file_data[pos] != '\n') ++pos;
        if (pos < file_size) ++pos; // skip \n
    }

    std::vector<PrePassColStats> stats(ncols);
    std::string long_line;
    std::vector<std::string_view> fields;
    fields.reserve(ncols + 4);
    int64_t rows_read = 0;
    const int64_t PRE_PASS_ROWS_CAP = 5000;

    while (rows_read < PRE_PASS_ROWS_CAP && pos < file_size) {
        const char* line_start = file_data + pos;
        const char* nl = static_cast<const char*>(std::memchr(line_start, '\n', file_size - pos));
        size_t len = nl ? (nl - line_start) : (file_size - pos);
        pos = nl ? (nl - file_data) + 1 : file_size;

        if (len > 0 && line_start[len - 1] == '\r') {
            --len;
        }

        if (len == 0 && pos < file_size) continue;

        bool in_q = csv_scan_quote_state(
            line_start, len, cfg.delimiter, cfg.quote_char, cfg.escape_char, false, true);
        if (in_q) {
            long_line.assign(line_start, len);
            while (in_q && pos < file_size) {
                const char* next_start = file_data + pos;
                const char* next_nl = static_cast<const char*>(std::memchr(next_start, '\n', file_size - pos));
                size_t next_len = next_nl ? (next_nl - next_start) : (file_size - pos);
                pos = next_nl ? (next_nl - file_data) + 1 : file_size;

                if (next_len > 0 && next_start[next_len - 1] == '\r') {
                    --next_len;
                }

                if (long_line.size() > 64ULL * 1024 * 1024) { return global_types; }
                long_line.push_back('\n');
                long_line.append(next_start, next_len);
                in_q = csv_scan_quote_state(
                    next_start, next_len, cfg.delimiter, cfg.quote_char, cfg.escape_char, true, false);
            }
            parse_fields_sv(long_line.data(), long_line.size(), cfg.delimiter, cfg.quote_char, cfg.escape_char, fields);
        } else {
            parse_fields_sv(line_start, len, cfg.delimiter, cfg.quote_char, cfg.escape_char, fields);
        }

        while (fields.size() < ncols) fields.emplace_back("", (size_t)0);

        for (size_t col = 0; col < ncols; ++col) {
            std::string_view fv = fields[col];
            const char* fs = fv.data() ? fv.data() : "";
            size_t fl = fv.size();
            bool is_null = fast_is_null(fs, fl);
            if (!is_null && !cfg.null_string.empty() && cfg.null_string.size() == fl && std::memcmp(fs, cfg.null_string.data(), fl) == 0) {
                is_null = true;
            }
            if (!is_null) {
                ColumnType detected = fast_detect_type(fs, fl);
                if (detected == ColumnType::BOOLEAN) {
                    stats[col].num_bool++;
                } else if (detected == ColumnType::INTEGER) {
                    stats[col].num_int++;
                    if (fl == 1 && (fs[0] == '0' || fs[0] == '1')) {
                        stats[col].num_int_01++;
                    }
                } else if (detected == ColumnType::FLOAT) {
                    stats[col].num_float++;
                } else {
                    stats[col].num_str++;
                }
            }
        }
        ++rows_read;
    }

    for (size_t col = 0; col < ncols; ++col) {
        const auto& s = stats[col];
        int64_t non_null = s.num_bool + s.num_int + s.num_float + s.num_str;
        if (non_null == 0) {
            global_types[col] = ColumnType::UNKNOWN;
            continue;
        }
        if (s.num_str > 0) {
            if (s.num_bool > 0 && static_cast<double>(s.num_bool) >= 0.8 * non_null) {
                global_types[col] = ColumnType::BOOLEAN;
            } else if ((s.num_int + s.num_float) >= 0.98 * non_null && s.num_str <= 2) {
                global_types[col] = (s.num_float > 0) ? ColumnType::FLOAT : ColumnType::INTEGER;
            } else {
                global_types[col] = ColumnType::STRING;
            }
        } else {
            if (s.num_bool > 0) {
                if (s.num_int == s.num_int_01 && s.num_float == 0) {
                    global_types[col] = ColumnType::BOOLEAN;
                } else {
                    global_types[col] = (s.num_float > 0) ? ColumnType::FLOAT : ColumnType::INTEGER;
                }
            } else if (s.num_float > 0) {
                global_types[col] = ColumnType::FLOAT;
            } else if (s.num_int > 0) {
                global_types[col] = ColumnType::INTEGER;
            } else {
                global_types[col] = ColumnType::STRING;
            }
        }
    }

    return global_types;
}

static inline size_t zedda_ctz64(uint64_t x) noexcept {
#if defined(_MSC_VER) && (defined(_M_X64) || defined(_M_ARM64))
    unsigned long bit = 0;
    _BitScanForward64(&bit, x);
    return static_cast<size_t>(bit);
#elif defined(__GNUC__) || defined(__clang__)
    return static_cast<size_t>(__builtin_ctzll(x));
#else
    size_t r = 0;
    while ((x & 1ULL) == 0) {
        x >>= 1;
        ++r;
    }
    return r;
#endif
}

static void do_thread_work(
    const char*                     file_data,
    size_t                          file_size,
    zedda_off_t                     byte_start,
    zedda_off_t                     byte_end,
    bool                            has_embedded_newlines,
    bool                            check_quoted_newlines,
    bool                            skip_header,
    const std::vector<std::string>& col_names,
    const std::vector<ColumnType>&  global_types,
    const std::vector<size_t>&      corr_cols,
    StreamReaderConfig              cfg,
    ThreadResult&                   result,
    int64_t                         max_rows,
    bool                            skip_correlation)
{
    size_t ncols = col_names.size();
    result.accs.resize(ncols);
    result.hlls.resize(ncols);

    const size_t corr_k = skip_correlation ? 0 : corr_cols.size();
    std::vector<int> col_to_corr;
    if (corr_k >= 2) {
        result.pair_accs.resize(pair_count(corr_k));
        for (size_t a = 0; a < corr_k; ++a) {
            for (size_t b = a + 1; b < corr_k; ++b) {
                auto& pa = result.pair_accs[pair_idx(a, b, corr_k)];
                pa.col_i = static_cast<int>(corr_cols[a]);
                pa.col_j = static_cast<int>(corr_cols[b]);
            }
        }
        col_to_corr.assign(ncols, -1);
        for (size_t a = 0; a < corr_k; ++a) {
            col_to_corr[corr_cols[a]] = static_cast<int>(a);
        }
    }
    for (size_t i = 0; i < ncols; ++i) {
        result.accs[i].name = col_names[i];
        result.accs[i].type = (i < global_types.size()) ? global_types[i] : ColumnType::UNKNOWN;
    }

    if (!file_data) return;

    size_t pos = static_cast<size_t>(byte_start);

    // Skip UTF-8 BOM if at the very beginning
    if (pos == 0) {
        if (file_size >= 3 && (unsigned char)file_data[0] == 0xEF && 
            (unsigned char)file_data[1] == 0xBB && (unsigned char)file_data[2] == 0xBF) {
            pos += 3;
        }
    }

    // ── Seek to our byte range and align to a line boundary ──────
    if (byte_start > 0) {
        if (file_data[pos - 1] != '\n') {
            const char* nl = static_cast<const char*>(std::memchr(file_data + pos, '\n', file_size - pos));
            if (nl) {
                pos = (nl - file_data) + 1;
            } else {
                pos = file_size;
            }
        }
    } else if (skip_header) {
        const char* nl = static_cast<const char*>(std::memchr(file_data + pos, '\n', file_size - pos));
        if (nl) {
            pos = (nl - file_data) + 1;
        } else {
            pos = file_size;
        }
    }

    std::vector<ColumnType>       col_types = global_types;
    std::vector<std::string_view> fields;
    fields.reserve(ncols + 4);
    std::string long_line;
    std::string arena;
    arena.reserve(4096);

    static constexpr size_t CORR_BLOCK = 64;
    std::vector<double>   corr_blk;
    std::vector<uint64_t> corr_masks;
    size_t                corr_blk_r = 0;
    const bool            track_corr = (corr_k >= 2);
    if (track_corr) {
        corr_blk.resize(corr_k * CORR_BLOCK, 0.0);
        corr_masks.assign(corr_k, 0ULL);
    }
    auto flush_corr_block = [&]() {
        if (!track_corr || corr_blk_r == 0) return;
        const uint64_t full_mask = (corr_blk_r == CORR_BLOCK)
            ? ~0ULL
            : ((1ULL << corr_blk_r) - 1ULL);
        for (size_t a = 0; a < corr_k; ++a) {
            const uint64_t ma = corr_masks[a];
            if (ma == 0) continue;
            const double* col_a = &corr_blk[a * CORR_BLOCK];
            for (size_t b = a + 1; b < corr_k; ++b) {
                uint64_t m = ma & corr_masks[b];
                if (m == 0) continue;
                auto& pa = result.pair_accs[pair_idx(a, b, corr_k)];
                const double* col_b = &corr_blk[b * CORR_BLOCK];
                if (m == full_mask) {
                    pa.update_block_clean(col_a, col_b, corr_blk_r);
                } else {
                    while (m != 0) {
                        const size_t r = zedda_ctz64(m);
                        pa.update(col_a[r], col_b[r]);
                        m &= (m - 1);
                    }
                }
            }
        }
        corr_blk_r = 0;
        std::fill(corr_masks.begin(), corr_masks.end(), 0ULL);
    };

    while (pos < static_cast<size_t>(byte_end) && pos < file_size) {
        const char* line_start = file_data + pos;
        size_t len = 0;
        
        const char* nl = static_cast<const char*>(std::memchr(line_start, '\n', file_size - pos));
        if (nl) {
            len = nl - line_start;
            pos = (nl - file_data) + 1;
        } else {
            len = file_size - pos;
            pos = file_size;
        }

        if (check_quoted_newlines) {
            size_t scan_len = (len > 0 && line_start[len - 1] == '\r') ? (len - 1) : len;
            bool in_q = csv_scan_quote_state(
                line_start, scan_len, cfg.delimiter, cfg.quote_char, cfg.escape_char, false, true);
            while (in_q && pos < file_size) {
                const char* next_start = file_data + pos;
                const char* next_nl = static_cast<const char*>(std::memchr(next_start, '\n', file_size - pos));
                size_t next_raw_len = next_nl ? static_cast<size_t>(next_nl - next_start) : (file_size - pos);
                pos = next_nl ? static_cast<size_t>(next_nl - file_data) + 1 : file_size;
                size_t next_scan_len = (next_raw_len > 0 && next_start[next_raw_len - 1] == '\r')
                    ? (next_raw_len - 1)
                    : next_raw_len;
                in_q = csv_scan_quote_state(
                    next_start, next_scan_len, cfg.delimiter, cfg.quote_char, cfg.escape_char, true, false);
                len = static_cast<size_t>((next_start + next_raw_len) - line_start);
                if (len > 64ULL * 1024 * 1024) break;
            }
        }

        if (len > 0 && line_start[len - 1] == '\r') {
            --len;
        }

        if (len > 64ULL * 1024 * 1024) {
            result.error_message = "A single CSV line exceeded 64 MB — "
                "the file may be binary or corrupt. "
                "Zedda supports text CSV files only.";
            result.success = false;
            return;
        }

        if (len == 0) {
            // Skip empty / blank lines (including trailing blank lines at EOF and CRLF blank lines)
            continue;
        }

        parse_fields_sv(line_start, len, cfg.delimiter, cfg.quote_char, cfg.escape_char, fields, arena);

        if (fields.size() != ncols) {
            for (size_t col = 0; col < ncols; ++col) {
                result.accs[col].update_parse_error();
            }
            continue;
        }

        for (size_t col = 0; col < ncols; ++col) {
            std::string_view fv = fields[col];
            const char* fs = fv.data() ? fv.data() : "";
            size_t      fl = fv.size();

            bool is_null = fast_is_null(fs, fl);
            if (!is_null && !cfg.null_string.empty()
                && cfg.null_string.size() == fl
                && std::memcmp(fs, cfg.null_string.data(), fl) == 0) {
                is_null = true;
            }
            if (is_null) {
                result.accs[col].update_null();
                continue;
            }

            if (col_types[col] == ColumnType::UNKNOWN) {
                col_types[col]       = fast_detect_type(fs, fl);
                result.accs[col].type = col_types[col];
            }

            ColumnType t = col_types[col];
            if (t == ColumnType::INTEGER) {
                int64_t val_i64 = 0;
                uint64_t val_u64 = 0;
                bool is_unsigned = false;
                if (fast_atoi64(fs, fl, val_i64, val_u64, is_unsigned)) {
                    if (is_unsigned) {
                        double dval = static_cast<double>(val_u64);
                        if (result.accs[col].update_uint64_track(val_u64)) {
                            result.hlls[col].add(dval);
                        }
                        if (track_corr) {
                            const int ck = col_to_corr[col];
                            if (ck >= 0) {
                                corr_blk[static_cast<size_t>(ck) * CORR_BLOCK + corr_blk_r] = dval;
                                corr_masks[static_cast<size_t>(ck)] |= (1ULL << corr_blk_r);
                            }
                        }
                    } else {
                        double dval = static_cast<double>(val_i64);
                        if (result.accs[col].update_int64_track(val_i64)) {
                            result.hlls[col].add(dval);
                        }
                        if (track_corr) {
                            const int ck = col_to_corr[col];
                            if (ck >= 0) {
                                corr_blk[static_cast<size_t>(ck) * CORR_BLOCK + corr_blk_r] = dval;
                                corr_masks[static_cast<size_t>(ck)] |= (1ULL << corr_blk_r);
                            }
                        }
                    }
                } else {
                    result.accs[col].update_type_mismatch();
                }
            } else if (t == ColumnType::FLOAT) {
                double val_d;
                if (fast_atod(fs, fl, val_d)) {
                    if (result.accs[col].update_track(val_d)) {
                        result.hlls[col].add(val_d);
                    }
                    if (track_corr) {
                        const int ck = col_to_corr[col];
                        if (ck >= 0) {
                            corr_blk[static_cast<size_t>(ck) * CORR_BLOCK + corr_blk_r] = val_d;
                            corr_masks[static_cast<size_t>(ck)] |= (1ULL << corr_blk_r);
                        }
                    }
                } else {
                    result.accs[col].update_type_mismatch();
                }
            } else if (t == ColumnType::BOOLEAN) {
                double bv = fast_parse_bool(fs, fl);
                if (bv >= 0.0) {
                    if (result.accs[col].update_track(bv)) {
                        result.hlls[col].add(bv);
                    }
                    if (track_corr) {
                        const int ck = col_to_corr[col];
                        if (ck >= 0) {
                            corr_blk[static_cast<size_t>(ck) * CORR_BLOCK + corr_blk_r] = bv;
                            corr_masks[static_cast<size_t>(ck)] |= (1ULL << corr_blk_r);
                        }
                    }
                } else {
                    result.accs[col].update_type_mismatch();
                }
            } else {
                uint64_t h = HyperLogLog::hash_string(fv);
                if (result.accs[col].update_string_sv_hashed(fv, h)) {
                    result.hlls[col].add_hash(h);
                }
            }
        }

        if (track_corr) {
            if (++corr_blk_r == CORR_BLOCK) {
                flush_corr_block();
            }
        }

        ++result.rows_done;
        
        if (max_rows > 0 && result.rows_done >= max_rows) {
            size_t check_pos = pos;
            while (check_pos < static_cast<size_t>(byte_end) && check_pos < file_size
                   && (file_data[check_pos] == '\r' || file_data[check_pos] == '\n')) {
                ++check_pos;
            }
            if (check_pos < static_cast<size_t>(byte_end) && check_pos < file_size) {
                result.hit_sample_limit = true;
            }
            break;
        }
    }

    flush_corr_block();
    result.success = true;
}

// ─────────────────────────────────────────────────────────────────
//  ProfileBuilder::build() — parallel multi-threaded CSV profiler
// ─────────────────────────────────────────────────────────────────
DatasetProfile ProfileBuilder::build(bool is_sampled, int64_t sample_size, bool correlate) {
    auto t0 = std::chrono::high_resolution_clock::now();

    // ── Step 1: Open file to read column names ────────────────────
    // Note: the file is opened N+2 times total:
    //   1. Here (this step) — to read the header row.
    //   2. Again below for file-size probing.
    //   3. Once per worker thread in do_thread_work().
    // TODO(perf): consolidate to a single open if file-handle sharing
    //             becomes a bottleneck on high-thread-count systems.
    CsvStreamReader reader(path_, config_);
    if (!reader.open())
        throw std::runtime_error("[zedda] Cannot open: " + path_);

    // Copy column names and any UTF-16 decoded UTF-8 buffer out before closing.
    std::vector<std::string> col_names(reader.column_names());
    size_t ncols = col_names.size();
    bool use_decoded_utf8 = reader.is_decoded_input();
    std::string decoded_utf8;
    if (use_decoded_utf8) {
        decoded_utf8 = reader.take_decoded_data();
    }

    // FIX C-H8: When has_header=false, CsvStreamReader returns empty
    // col_names. Synthesize "col_0", "col_1", ... so downstream code
    // (which assumes ncols > 0) doesn't fail. We need to peek at the
    // first row to count columns.
    if (ncols == 0 && !config_.has_header && use_decoded_utf8 && !decoded_utf8.empty()) {
        size_t nl = decoded_utf8.find('\n');
        std::string_view first_line = (nl == std::string::npos)
            ? std::string_view(decoded_utf8)
            : std::string_view(decoded_utf8.data(), nl);
        if (!first_line.empty() && first_line.back() == '\r') {
            first_line.remove_suffix(1);
        }
        if (!first_line.empty()) {
            std::vector<std::string_view> peek_fields;
            parse_fields_sv(
                first_line.data(),
                first_line.size(),
                config_.delimiter,
                config_.quote_char,
                config_.escape_char,
                peek_fields
            );
            ncols = peek_fields.size();
            for (size_t i = 0; i < ncols; ++i)
                col_names.push_back("col_" + std::to_string(i));
        }
    } else if (ncols == 0 && !config_.has_header) {
        // Read first logical row directly via RAII UTF-8 safe binary open.
        ScopedFile peek(path_);
        if (peek) {
            // Skip BOM if present (matches CsvStreamReader::open behavior).
            char bom[3];
            if (fread(bom, 1, 3, peek) == 3
                && (unsigned char)bom[0] == 0xEF
                && (unsigned char)bom[1] == 0xBB
                && (unsigned char)bom[2] == 0xBF) {
                // BOM consumed.
            } else {
                rewind(peek);
            }
            std::string first_line;
            bool in_quotes = false;
            bool at_field_start = true;
            bool prev_cr = false;
            int ch;
            while ((ch = std::fgetc(peek)) != EOF) {
                char c = static_cast<char>(ch);
                if (in_quotes) {
                    if (config_.escape_char != '\0' && c == config_.escape_char) {
                        first_line.push_back(c);
                        int next_ch = std::fgetc(peek);
                        if (next_ch == EOF) break;
                        first_line.push_back(static_cast<char>(next_ch));
                        continue;
                    }
                    if (c == config_.quote_char) {
                        int next_ch = std::fgetc(peek);
                        if (next_ch == static_cast<unsigned char>(config_.quote_char)) {
                            first_line.push_back(c);
                            first_line.push_back(static_cast<char>(next_ch));
                            continue;
                        }
                        in_quotes = false;
                        first_line.push_back(c);
                        if (next_ch == EOF) break;
                        c = static_cast<char>(next_ch);
                    } else {
                        first_line.push_back(c);
                        continue;
                    }
                }
                if (c == '\n') {
                    if (!first_line.empty() && first_line.back() == '\r') {
                        first_line.pop_back();
                    }
                    break;
                }
                if (c == '\r') {
                    prev_cr = true;
                    first_line.push_back(c);
                    continue;
                }
                if (prev_cr) {
                    first_line.pop_back();
                    break;
                }
                if (at_field_start && c == config_.quote_char) {
                    in_quotes = true;
                    at_field_start = false;
                } else if (c == config_.delimiter) {
                    at_field_start = true;
                } else {
                    at_field_start = false;
                }
                first_line.push_back(c);
            }
            if (!first_line.empty() && first_line.back() == '\r') {
                first_line.pop_back();
            }
            if (!first_line.empty()) {
                std::vector<std::string_view> peek_fields;
                parse_fields_sv(
                    first_line.data(),
                    first_line.size(),
                    config_.delimiter,
                    config_.quote_char,
                    config_.escape_char,
                    peek_fields
                );
                ncols = peek_fields.size();
                for (size_t i = 0; i < ncols; ++i)
                    col_names.push_back("col_" + std::to_string(i));
            }
        }
    }

    reader.close();

    if (ncols == 0)
        throw std::runtime_error("[zedda] No columns found in: " + path_);

    // ── Step 2: Get file size ─────────────────────────────────────
    zedda_off_t file_size = 0;
    if (use_decoded_utf8) {
        file_size = static_cast<zedda_off_t>(decoded_utf8.size());
    } else {
        ScopedFile probe(path_);
        if (!probe) throw std::runtime_error("[zedda] Cannot probe file: " + path_);
        ZEDDA_FSEEK(probe, 0, SEEK_END);
        file_size = ZEDDA_FTELL(probe);
    }

    // ── Step 3: Determine thread count ───────────────────────────
    //  Cap at 8 — diminishing returns beyond that for I/O-bound work
    int num_threads = static_cast<int>(std::thread::hardware_concurrency());
    if (num_threads < 1) num_threads = 4;
    if (num_threads > 8) num_threads = 8;
    if (file_size < 16384) num_threads = 1; // Fallback for tiny files
    if (is_sampled && sample_size > 0 && sample_size < num_threads) {
        num_threads = static_cast<int>(sample_size);
    }

    // ── Step 4: Divide file into byte ranges (Two-Pass Safe Chunking) ─
    std::vector<zedda_off_t> byte_starts;
    std::vector<zedda_off_t> byte_ends;
    
    MmapFile mmap_file(path_);
    const char* file_data = nullptr;
    size_t actual_file_size = 0;
    if (use_decoded_utf8) {
        file_data = decoded_utf8.data();
        actual_file_size = decoded_utf8.size();
    } else if (mmap_file.open()) {
        file_data = mmap_file.data();
        actual_file_size = mmap_file.size();
    } else {
        // Fallback streaming path via CsvStreamReader (fgets/buffered) when mmap is unavailable.
        CsvStreamReader fb_reader(path_, config_);
        if (!fb_reader.open()) {
            throw std::runtime_error("ProfileBuilder::build: failed to open file: " + path_);
        }
        std::vector<ColumnAccumulator> fb_accs(ncols);
        for (size_t i = 0; i < ncols; ++i) {
            fb_accs[i].name = col_names[i];
            fb_accs[i].type = ColumnType::UNKNOWN;
        }
        std::vector<HyperLogLog> fb_hlls(ncols);
        bool fb_truncated = false;
        while (!fb_reader.done()) {
            fb_reader.read_chunk(fb_accs, &fb_hlls);
            if (is_sampled && sample_size > 0 && fb_reader.rows_read() >= sample_size) {
                fb_truncated = !fb_reader.done();
                break;
            }
        }
        int64_t fb_rows = fb_reader.rows_read();
        fb_reader.close();
        for (auto& acc : fb_accs) acc.finalize();
        auto t1_fb = std::chrono::high_resolution_clock::now();
        double fb_ms = std::chrono::duration<double, std::milli>(t1_fb - t0).count();
        return assemble_base_profile(fb_accs, fb_hlls, fb_rows, fb_ms, is_sampled && fb_truncated);
    }
    bool has_embedded_newlines = false;

    if (num_threads > 1 && file_data != nullptr && actual_file_size > 0) {
        std::vector<zedda_off_t> safe_boundaries;
        safe_boundaries.push_back(0);
        
        zedda_off_t target_chunk = actual_file_size / num_threads;
        if (target_chunk == 0) target_chunk = 1;
        zedda_off_t current_chunk_end = target_chunk;
        
        bool in_quotes = false;
        bool at_field_start = true;
        char delim_char = config_.delimiter;
        char quote_char = config_.quote_char;
        char escape_char = config_.escape_char;
        zedda_off_t fsize = static_cast<zedda_off_t>(actual_file_size);
        zedda_off_t pos = 0;

        while (pos < fsize) {
            if (!in_quotes) {
                const void* qp = std::memchr(
                    file_data + pos,
                    static_cast<unsigned char>(quote_char),
                    static_cast<size_t>(fsize - pos)
                );
                zedda_off_t limit = qp
                    ? static_cast<zedda_off_t>(static_cast<const char*>(qp) - file_data)
                    : fsize;
                while (current_chunk_end < limit
                       && safe_boundaries.size() < static_cast<size_t>(num_threads)) {
                    zedda_off_t search_from = (pos > current_chunk_end) ? pos : current_chunk_end;
                    const void* nlp = std::memchr(
                        file_data + search_from,
                        static_cast<unsigned char>('\n'),
                        static_cast<size_t>(limit - search_from)
                    );
                    if (!nlp) break;
                    zedda_off_t nl_pos = static_cast<zedda_off_t>(static_cast<const char*>(nlp) - file_data);
                    safe_boundaries.push_back(nl_pos + 1);
                    current_chunk_end = (nl_pos + 1) + target_chunk;
                }
                if (!qp) {
                    pos = fsize;
                    break;
                }
                zedda_off_t back = limit;
                while (back > pos && file_data[back - 1] == '\r') {
                    --back;
                }
                if (back > pos) {
                    char prev_ch = file_data[back - 1];
                    at_field_start = (prev_ch == delim_char || prev_ch == '\n');
                }
                pos = limit;
                if (at_field_start) {
                    in_quotes = true;
                    at_field_start = false;
                }
                ++pos;
            } else {
                char ch = file_data[pos];
                if (escape_char != '\0' && ch == escape_char) {
                    ++pos;
                    if (pos < fsize) {
                        if (file_data[pos] == '\n') {
                            has_embedded_newlines = true;
                            break;
                        }
                        ++pos;
                    }
                    continue;
                }
                if (ch == quote_char) {
                    if (pos + 1 < fsize && file_data[pos + 1] == quote_char) {
                        pos += 2;
                        continue;
                    }
                    in_quotes = false;
                    at_field_start = false;
                    ++pos;
                    continue;
                }
                if (ch == '\n') {
                    has_embedded_newlines = true;
                    break;
                }
                ++pos;
            }
        }
        
        if (has_embedded_newlines) {
            num_threads = 1;
            fprintf(stderr, "[zedda info] Embedded newlines detected in quotes: falling back to single-threaded scan for correctness.\n");
            fflush(stderr);
        } else {
            safe_boundaries.push_back(actual_file_size);
            num_threads = static_cast<int>(safe_boundaries.size()) - 1;
            byte_starts.resize(num_threads);
            byte_ends.resize(num_threads);
            for (int t = 0; t < num_threads; ++t) {
                byte_starts[t] = safe_boundaries[t];
                byte_ends[t]   = safe_boundaries[t+1];
            }
        }
    }

    if (num_threads == 1) {
        byte_starts.assign(1, 0);
        byte_ends.assign(1, actual_file_size);
    }

    bool check_quoted_newlines = (num_threads == 1);

    // ── Step 4.5: Global Type Pre-Pass ────────────────────────────
    std::vector<ColumnType> global_types = pre_pass_types(file_data, actual_file_size, config_, ncols);

    // FIX PERF-1: Skip correlation based on actual numeric column count.
    size_t numeric_cols = 0;
    for (auto t : global_types) {
        if (t == ColumnType::INTEGER || t == ColumnType::FLOAT || t == ColumnType::BOOLEAN) {
            numeric_cols++;
        }
    }
    bool skip_correlation_upfront = !correlate && (numeric_cols > MAX_CORR_NUMERIC_COLS);
    if (skip_correlation_upfront) {
        if (getenv("ZEDDA_VERBOSE")) {
            fprintf(stderr, "[zedda info] %zu numeric columns: pre-skipping correlation "
                   "(too wide). Pass correlate=True to force.\n", numeric_cols);
        }
    }

    std::vector<size_t> corr_cols;
    if (!skip_correlation_upfront) {
        for (size_t c = 0; c < ncols; ++c) {
            ColumnType gt = (c < global_types.size()) ? global_types[c] : ColumnType::UNKNOWN;
            if (gt == ColumnType::INTEGER || gt == ColumnType::FLOAT
                || gt == ColumnType::BOOLEAN || gt == ColumnType::UNKNOWN) {
                corr_cols.push_back(c);
            }
        }
    }

    // ── Step 5: Launch worker threads using Thread Pool ──────────
    std::vector<ThreadResult> results(num_threads);
    
    // SEC-C05: Thread pool caching (BN-5). 
    // We use a thread_local pool to avoid reallocation overhead across multiple scan() calls,
    // while remaining thread-safe since multiple Python threads can call scan() concurrently.
    thread_local BS::thread_pool pool(static_cast<size_t>(num_threads));
    if (pool.get_thread_count() != static_cast<size_t>(num_threads)) {
        pool.reset(static_cast<size_t>(num_threads));
    }
    
    std::vector<std::future<void>> futures;
    futures.reserve(num_threads);
    
    // Distribute sample_size evenly across threads without dropping remainder or exceeding sample_size.
    int64_t base_rows_per_thread = is_sampled ? (sample_size / num_threads) : 0;
    int64_t rem_rows_per_thread  = is_sampled ? (sample_size % num_threads) : 0;

    for (int t = 0; t < num_threads; ++t) {
        int64_t rows_for_thread = is_sampled
            ? (base_rows_per_thread + (t < rem_rows_per_thread ? 1 : 0))
            : 0;
        // FIX C-H8: Only thread 0 should skip the header, AND only when
        // config_.has_header is true. Previously has_header=false still
        // caused thread 0 to skip the first data row — silent data loss.
        futures.push_back(pool.submit_task([this, t, file_data, actual_file_size, byte_start = byte_starts[t], byte_end = byte_ends[t], has_embedded_newlines, check_quoted_newlines, skip_header = (t == 0 && this->config_.has_header), &col_names, &global_types, &corr_cols, &results, rows_per_thread = rows_for_thread, skip_correlation_upfront] {
            do_thread_work(
                file_data,
                actual_file_size,
                byte_start,
                byte_end,
                has_embedded_newlines,
                check_quoted_newlines,
                skip_header,
                col_names,
                global_types,
                corr_cols,
                this->config_,
                results[t],
                rows_per_thread,
                skip_correlation_upfront
            );
        }));
    }

    // Wait for all tasks to finish
    for (auto& fut : futures) {
        fut.wait();
    }
    
    auto t_threads_done = std::chrono::high_resolution_clock::now();

    // ISS-002: Validate every thread succeeded before merging.
    // FIX PERF-4: Surface the thread's error_message (e.g. 64MB line cap)
    // in the exception so Python gets a helpful ZeddaError, not a generic one.
    for (int t = 0; t < num_threads; ++t) {
        if (!results[t].success) {
            std::string msg = results[t].error_message.empty()
                ? "worker thread " + std::to_string(t) +
                  " failed to open its chunk of the file — aborting to avoid "
                  "producing incorrect statistics from partial data."
                : results[t].error_message;
            throw std::runtime_error("ProfileBuilder::build: " + msg);
        }
    }

    // ── Step 6: Merge all thread-local results ───────────────────
    //  Start with thread 0, merge in threads 1..N-1
    std::vector<ColumnAccumulator>& final_accs = results[0].accs;
    std::vector<HyperLogLog>&       final_hlls = results[0].hlls;
    std::vector<ColumnPairAccumulator>& final_pair_accs = results[0].pair_accs;
    int64_t total_rows = results[0].rows_done;

    for (int t = 1; t < num_threads; ++t) {
        total_rows += results[t].rows_done;
    }

    if (num_threads > 1 && ncols > 1) {
        std::vector<std::future<void>> merge_futures;
        merge_futures.reserve(num_threads);
        size_t cols_per_task = (ncols + num_threads - 1) / num_threads;
        for (int task_id = 0; task_id < num_threads; ++task_id) {
            size_t c_start = task_id * cols_per_task;
            size_t c_end = std::min(ncols, c_start + cols_per_task);
            if (c_start >= c_end) continue;
            merge_futures.push_back(pool.submit_task([&final_accs, &final_hlls, &results, num_threads, c_start, c_end]() {
                for (size_t c = c_start; c < c_end; ++c) {
                    for (int t = 1; t < num_threads; ++t) {
                        final_accs[c].merge(results[t].accs[c]);
                        final_hlls[c].merge(results[t].hlls[c]);
                    }
                    final_accs[c].finalize();
                }
            }));
        }
        for (auto& fut : merge_futures) {
            fut.wait();
        }
    } else {
        for (int t = 1; t < num_threads; ++t) {
            for (size_t c = 0; c < ncols; ++c) {
                final_accs[c].merge(results[t].accs[c]);
                final_hlls[c].merge(results[t].hlls[c]);
            }
        }
        for (auto& acc : final_accs) acc.finalize();
    }

    // Merge pair accumulators if correlation was active
    if (!skip_correlation_upfront && !results[0].pair_accs.empty()) {
        size_t total_pairs = final_pair_accs.size();
        for (int t = 1; t < num_threads; ++t) {
            if (results[t].pair_accs.size() != total_pairs) continue;
            for (size_t c = 0; c < total_pairs; ++c) {
                const auto& B = results[t].pair_accs[c];
                final_pair_accs[c].merge_stats(B.n, B.mean_x, B.mean_y, B.c_xx, B.c_yy, B.c_xy);
            }
        }
    }

    // Accumulators already finalized in merge step

    auto t1 = std::chrono::high_resolution_clock::now();
    double thread_ms = std::chrono::duration<double, std::milli>(t_threads_done - t0).count();
    double merge_ms = std::chrono::duration<double, std::milli>(t1 - t_threads_done).count();
    
    // Print chrono benchmarks (Con 3)
    if (getenv("ZEDDA_VERBOSE")) {
        fprintf(stderr, "[zedda info] Profiler timing: %d threads processed chunks in %.1f ms | Merge took %.1f ms\n", 
               num_threads, thread_ms, merge_ms);
    }

    if (progress_cb_) progress_cb_(total_rows);

    bool actually_sampled = false;
    for (int t = 0; t < num_threads; ++t) {
        if (results[t].hit_sample_limit) {
            actually_sampled = true;
            break;
        }
    }

    // ── Step 8: Assemble DatasetProfile ──────────────────────────
    DatasetProfile profile = assemble_base_profile(
        final_accs, final_hlls, total_rows, thread_ms + merge_ms, is_sampled && actually_sampled);

    // FIX PERF-1: Now that we know the actual column types (from finalized
    // accumulators), compute the real numeric column count and decide
    // whether to skip correlation. This is the definitive threshold check.
    //
    // If the user passed correlate=true: always compute, regardless of count.
    // If correlate=false (default): skip if numeric cols > MAX_CORR_NUMERIC_COLS.
    size_t actual_numeric_cols = static_cast<size_t>(profile.num_numeric);
    bool skip_correlation_final = !correlate &&
                                  (actual_numeric_cols > MAX_CORR_NUMERIC_COLS ||
                                   skip_correlation_upfront);

    if (skip_correlation_final) {
        profile.correlation_skipped = true;
        if (actual_numeric_cols > MAX_CORR_NUMERIC_COLS) {
            fprintf(stderr,
                "[zedda info] %zu numeric columns exceeds threshold (%zu). "
                "Skipping correlation. Pass correlate=True to force.\n",
                actual_numeric_cols, MAX_CORR_NUMERIC_COLS);
        }
    }

    // Compute pearson correlations only if NOT skipped
    if (!skip_correlation_final && !final_pair_accs.empty()) {
        const size_t corr_k = corr_cols.size();
        for (size_t a = 0; a < corr_k; ++a) {
            size_t i = corr_cols[a];
            if (profile.columns[i].type_str != "int" && profile.columns[i].type_str != "float") continue;
            for (size_t b = a + 1; b < corr_k; ++b) {
                size_t j = corr_cols[b];
                if (profile.columns[j].type_str != "int" && profile.columns[j].type_str != "float") continue;
                
                auto& pa = final_pair_accs[pair_idx(a, b, corr_k)];
                double r = pa.pearson_r();
                // Correlation threshold 0.5 (Moderate Effect Size)
                // Justification: In EDA, we want to surface potential relationships 
                // for further investigation. According to Cohen's standard (1988), 
                // |r| >= 0.5 represents a "large" effect size in social sciences, 
                // and a "moderate" effect in hard sciences. This strikes a balance 
                // between missing weak signals and surfacing spurious noise.
                if (!std::isnan(r) && std::abs(r) >= 0.5) {
                    CorrelationResult cr;
                    cr.col_a = col_names[i];
                    cr.col_b = col_names[j];
                    cr.r = r;
                    cr.direction = (r > 0) ? "positive" : "negative";
                    cr.strength = CorrelationResult::get_strength(r);
                    profile.correlations.push_back(cr);
                }
            }
        }
        std::sort(profile.correlations.begin(), profile.correlations.end(),
            [](const CorrelationResult& a, const CorrelationResult& b) {
                return std::abs(a.r) > std::abs(b.r);
            });
    }

    return profile;
}

DatasetProfile ProfileBuilder::assemble_base_profile(
    std::vector<ColumnAccumulator>& final_accs,
    const std::vector<HyperLogLog>& final_hlls,
    int64_t                         total_rows,
    double                          scan_time_ms,
    bool                            is_sampled)
{
    DatasetProfile profile;
    const size_t ncols = final_accs.size();
    profile.file_path    = path_;
    profile.num_rows     = total_rows;
    profile.num_cols     = static_cast<int64_t>(ncols);
    profile.scan_time_ms = scan_time_ms;
    profile.is_sampled   = is_sampled;

    size_t slash = path_.find_last_of("/\\");
    profile.file_name = (slash == std::string::npos)
                      ? path_ : path_.substr(slash + 1);

    int64_t total_null_cells = 0;
    for (size_t i = 0; i < ncols; ++i) {
        auto cp = make_column_profile(final_accs[i], final_hlls[i], total_rows);
        total_null_cells += cp.null_count;

        if (cp.type_str == "int" || cp.type_str == "float" || cp.type_str == "bool")
            ++profile.num_numeric;
        else
            ++profile.num_string;

        profile.columns.push_back(std::move(cp));
    }

    profile.total_cells      = total_rows * static_cast<int64_t>(ncols);
    profile.total_null_cells = total_null_cells;
    profile.overall_null_pct = (profile.total_cells > 0)
        ? 100.0 * total_null_cells / profile.total_cells : 0.0;

    return profile;
}

// ─────────────────────────────────────────────────────────────────
//  make_column_profile() — convert ColumnAccumulator → ColumnProfile
// ─────────────────────────────────────────────────────────────────
ColumnProfile ProfileBuilder::make_column_profile(
    const ColumnAccumulator& acc,
    const HyperLogLog&       hll,
    int64_t                  /* total_rows */)
{
    ColumnProfile cp;
    cp.name           = acc.name;
    cp.type_str       = column_type_str(acc.type);
    cp.total_count    = acc.count;
    cp.null_count     = acc.null_count;
    cp.non_null_count = acc.non_null_count();
    cp.null_pct       = acc.null_pct;
    
    // Canonical v0.5 counts
    cp.valid_count       = acc.valid_count;
    cp.missing_count     = acc.missing_count;
    cp.invalid_count     = acc.invalid_count;
    cp.parse_error_count = acc.parse_error_count;
    
    cp.unique_approx  = hll.count();
    cp.unique_pct     = (acc.valid_count > 0)
        ? 100.0 * static_cast<double>(cp.unique_approx) / acc.valid_count
        : 0.0;
    cp.type_mismatch_count = acc.type_mismatch_count;
    cp.type_mismatch_pct   = acc.type_mismatch_pct;

    if (acc.type == ColumnType::INTEGER || acc.type == ColumnType::FLOAT ||
        acc.type == ColumnType::BOOLEAN) {
        cp.mean     = acc.mean;
        cp.stddev   = acc.stddev;
        cp.variance = acc.variance;
        cp.skewness = acc.skewness;
        cp.kurtosis = acc.kurtosis;
        if (acc.valid_count > 0) {
            cp.val_min = acc.val_min;
            cp.val_max = acc.val_max;
            cp.range   = acc.range();
            
            cp.is_pure_int64 = acc.is_pure_int64;
            cp.exact_numeric_overflowed = acc.exact_numeric_overflowed;
            if (acc.is_pure_int64) {
                cp.exact_int_min = acc.exact_int_min;
                cp.exact_int_max = acc.exact_int_max;
                cp.exact_int_sum = acc.exact_int_sum;
                cp.exact_int_sum_overflowed = acc.exact_int_sum_overflowed;
            }
        }
    }

    if (acc.type == ColumnType::STRING || acc.type == ColumnType::DATETIME) {
        if (acc.valid_count > 0) {
            cp.min_str_len  = acc.min_str_len;
            cp.max_str_len  = acc.max_str_len;
            cp.mean_str_len = acc.mean_str_len;
        }
    }

    cp.has_high_nulls      = cp.null_pct > 20.0;

    // ── Histogram bins (numeric cols, from merged reservoir) ───
    // Reservoir contains up to 512*N_THREADS values collected during
    // the scan. We bin them into 16 equal-width buckets now that we
    // know the global min/max. No second file read needed.
    if ((acc.type == ColumnType::INTEGER || acc.type == ColumnType::FLOAT)
        && !acc.histogram_reservoir.empty()
        && cp.val_max > cp.val_min) {
        double range_v = cp.val_max - cp.val_min;
        std::array<int64_t, 16> bins = {};
        for (double v : acc.histogram_reservoir) {
            int idx = static_cast<int>((v - cp.val_min) / range_v * 16);
            if (idx >= 16) idx = 15;
            if (idx < 0)  idx = 0;
            ++bins[idx];
        }
        cp.histogram_bins = bins;
    } else if ((acc.type == ColumnType::INTEGER || acc.type == ColumnType::FLOAT)
               && cp.val_min == cp.val_max && acc.valid_count > 0) {
        // Constant numeric column — all values fall in bin 0
        cp.histogram_bins[0] = acc.valid_count;
    }

    // ── Distinct string values / top_values ────────────────
    // Only populate for string / datetime cols where distinct set
    // did not overflow.  Sorted alphabetically for stable output.
    if ((acc.type == ColumnType::STRING || acc.type == ColumnType::DATETIME)
        && !acc.distinct_overflowed) {
        cp.unique_exact       = static_cast<int64_t>(acc.distinct_values.size());
        cp.exact_unique_valid = true;
        // Override HLL estimate with exact count
        cp.unique_approx = cp.unique_exact;
        cp.unique_pct = (acc.valid_count > 0)
            ? 100.0 * static_cast<double>(cp.unique_exact) / acc.valid_count
            : 0.0;
        cp.top_values = extract_top_strings(acc.distinct_values, 100);
    }

    // ── Exact numeric unique count ──────────────────────
    // If the exact sets did not overflow, use them to
    // replace the HLL estimate (fixes 892-unique-in-891-row bug).
    if (acc.type == ColumnType::INTEGER) {
        if (!acc.exact_integer_overflowed) {
            cp.unique_exact       = static_cast<int64_t>(acc.exact_int_values.size() + acc.exact_uint_values.size());
            cp.exact_unique_valid = true;
            cp.unique_approx      = cp.unique_exact;
            cp.unique_pct = (acc.valid_count > 0)
                ? 100.0 * static_cast<double>(cp.unique_exact) / acc.valid_count
                : 0.0;
            cp.top_values = extract_top_integers(acc.exact_int_values, acc.exact_uint_values, 100);
        }
    } else if (acc.type == ColumnType::FLOAT) {
        if (!acc.exact_numeric_overflowed) {
            cp.unique_exact       = static_cast<int64_t>(acc.exact_numeric_values.size());
            cp.exact_unique_valid = true;
            cp.unique_approx      = cp.unique_exact;  // override HLL
            cp.unique_pct = (acc.valid_count > 0)
                ? 100.0 * static_cast<double>(cp.unique_exact) / acc.valid_count
                : 0.0;
            cp.top_values = extract_top_doubles(acc.exact_numeric_values, 100);
        }
    }

    cp.is_constant         = (cp.valid_count > 0) && (cp.unique_approx == 1);
    cp.is_high_cardinality = cp.unique_pct > 90.0;

    return cp;
}

static void escape_json_to(const std::string& s, std::string& out) {
    out.push_back('"');
    for (char c : s) {
        switch (c) {
            case '"': out.append("\\\""); break;
            case '\\': out.append("\\\\"); break;
            case '\b': out.append("\\b"); break;
            case '\f': out.append("\\f"); break;
            case '\n': out.append("\\n"); break;
            case '\r': out.append("\\r"); break;
            case '\t': out.append("\\t"); break;
            default:
                if (static_cast<unsigned char>(c) < 0x20) {
                    char buf[8];
                    std::snprintf(buf, sizeof(buf), "\\u%04x", static_cast<unsigned char>(c));
                    out.append(buf);
                } else {
                    out.push_back(c);
                }
                break;
        }
    }
    out.push_back('"');
}

static void append_json_double(std::string& out, double val, bool null_if_nonfinite = true) {
    if (!std::isfinite(val)) {
        out.append(null_if_nonfinite ? "null" : "0");
        return;
    }
    if (val == 0.0) val = 0.0;  // avoid "-0"
    char buf[64];
    int len = std::snprintf(buf, sizeof(buf), "%.15g", val);
    if (len <= 0 || static_cast<size_t>(len) >= sizeof(buf)) {
        out.append("0");
        return;
    }
    for (int i = 0; i < len; ++i) {
        if (buf[i] == ',') buf[i] = '.';  // locale-safe decimal separator
    }
    out.append(buf, static_cast<size_t>(len));
}

std::string DatasetProfile::to_json(int /*indent*/) const {
    std::string out;
    out.reserve(4096 + columns.size() * 512);
    out.append("{\n");
    out.append("  \"file_name\": "); escape_json_to(file_name, out); out.append(",\n");
    out.append("  \"file_path\": "); escape_json_to(file_path, out); out.append(",\n");
    out.append("  \"num_rows\": ").append(std::to_string(num_rows)).append(",\n");
    out.append("  \"num_cols\": ").append(std::to_string(num_cols)).append(",\n");
    out.append("  \"num_numeric\": ").append(std::to_string(num_numeric)).append(",\n");
    out.append("  \"num_string\": ").append(std::to_string(num_string)).append(",\n");
    out.append("  \"overall_null_pct\": "); append_json_double(out, overall_null_pct, false); out.append(",\n");
    out.append("  \"total_null_cells\": ").append(std::to_string(total_null_cells)).append(",\n");
    out.append("  \"total_cells\": ").append(std::to_string(total_cells)).append(",\n");
    out.append("  \"scan_time_ms\": "); append_json_double(out, scan_time_ms, false); out.append(",\n");
    out.append("  \"is_sampled\": ").append(is_sampled ? "true" : "false").append(",\n");
    out.append("  \"correlation_skipped\": ").append(correlation_skipped ? "true" : "false").append(",\n");
    out.append("  \"columns\": [\n");
    for (size_t i = 0; i < columns.size(); ++i) {
        const auto& c = columns[i];
        bool is_num = (c.type_str == "int" || c.type_str == "float" || c.type_str == "bool");
        out.append("    {\n");
        out.append("      \"name\": "); escape_json_to(c.name, out); out.append(",\n");
        out.append("      \"type\": "); escape_json_to(c.type_str, out); out.append(",\n");
        out.append("      \"total_count\": ").append(std::to_string(c.total_count)).append(",\n");
        out.append("      \"null_count\": ").append(std::to_string(c.null_count)).append(",\n");
        out.append("      \"non_null_count\": ").append(std::to_string(c.non_null_count)).append(",\n");
        out.append("      \"valid_count\": ").append(std::to_string(c.valid_count)).append(",\n");
        out.append("      \"missing_count\": ").append(std::to_string(c.missing_count)).append(",\n");
        out.append("      \"invalid_count\": ").append(std::to_string(c.invalid_count)).append(",\n");
        out.append("      \"parse_error_count\": ").append(std::to_string(c.parse_error_count)).append(",\n");
        out.append("      \"type_mismatch_count\": ").append(std::to_string(c.type_mismatch_count)).append(",\n");
        out.append("      \"null_pct\": "); append_json_double(out, c.null_pct, false); out.append(",\n");
        out.append("      \"unique_approx\": ").append(std::to_string(c.unique_approx)).append(",\n");
        out.append("      \"unique_exact\": ").append(std::to_string(c.unique_exact)).append(",\n");
        out.append("      \"mean\": "); if (is_num && c.valid_count > 0) append_json_double(out, c.mean); else out.append("null"); out.append(",\n");
        out.append("      \"std\": "); if (is_num && c.valid_count >= 2) append_json_double(out, c.stddev); else out.append("null"); out.append(",\n");
        out.append("      \"val_min\": "); if (is_num && c.valid_count > 0) append_json_double(out, c.val_min); else out.append("null"); out.append(",\n");
        out.append("      \"val_max\": "); if (is_num && c.valid_count > 0) append_json_double(out, c.val_max); else out.append("null"); out.append(",\n");
        out.append("      \"top_values\": [");
        for (size_t j = 0; j < c.top_values.size(); ++j) {
            if (j > 0) out.append(", ");
            escape_json_to(c.top_values[j], out);
        }
        out.append("],\n");
        out.append("      \"histogram_bins\": [");
        for (size_t j = 0; j < c.histogram_bins.size(); ++j) {
            if (j > 0) out.append(", ");
            out.append(std::to_string(c.histogram_bins[j]));
        }
        out.append("]\n");
        out.append("    }");
        if (i + 1 < columns.size()) out.append(",");
        out.append("\n");
    }
    out.append("  ],\n");
    out.append("  \"correlations\": [\n");
    for (size_t i = 0; i < correlations.size(); ++i) {
        const auto& cr = correlations[i];
        out.append("    {");
        out.append("\"col_a\": "); escape_json_to(cr.col_a, out); out.append(", ");
        out.append("\"col_b\": "); escape_json_to(cr.col_b, out); out.append(", ");
        out.append("\"r\": "); append_json_double(out, cr.r); out.append(", ");
        out.append("\"direction\": "); escape_json_to(cr.direction, out); out.append(", ");
        out.append("\"strength\": "); escape_json_to(cr.strength, out);
        out.append("}");
        if (i + 1 < correlations.size()) out.append(",");
        out.append("\n");
    }
    out.append("  ]\n");
    out.append("}\n");
    return out;
}

} // namespace zedda
