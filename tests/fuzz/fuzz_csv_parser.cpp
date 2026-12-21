// libFuzzer harness for the CSV streaming line parser, type inference,
// numeric/bool/null parsers, SIMD scanners, and column accumulators.
#include <algorithm>
#include <cstddef>
#include <cstdint>
#include <deque>
#include <string>
#include <string_view>
#include <vector>

#include "zedda/column_accumulator.hpp"
#include "zedda/hyperloglog.hpp"
#include "zedda/parsing_utils.hpp"
#include "zedda/stream_reader.hpp"

extern "C" int LLVMFuzzerTestOneInput(const uint8_t* data, size_t size) {
    if (size == 0) return 0;

    const char* chars = reinterpret_cast<const char*>(data);
    zedda::ScanFn scanner = zedda::get_active_scanner();

    // Exercise low-level SIMD scanner over raw buffer.
    size_t pos = 0;
    while (pos < size) {
        size_t next_pos = scanner(chars, size, pos, ',', '"');
        if (next_pos >= size) break;
        pos = next_pos + 1;
    }

    // Derive dialect variant from first fuzz byte while always testing commas/quotes.
    static constexpr char kDelims[] = {',', '\t', ';', '|'};
    static constexpr char kQuotes[] = {'"', '\''};
    static constexpr char kEscapes[] = {'\0', '\\'};
    const char delim = kDelims[data[0] & 0x3u];
    const char quote = kQuotes[(data[0] >> 2) & 0x1u];
    const char escape = kEscapes[(data[0] >> 3) & 0x1u];

    std::vector<std::string_view> fields;
    std::deque<std::string> storage;
    static constexpr size_t kMaxFuzzedCols = 32;
    std::vector<zedda::ColumnAccumulator> accs(kMaxFuzzedCols);
    std::vector<zedda::HyperLogLog> hlls(kMaxFuzzedCols);

    size_t line_start = 0;
    while (line_start < size) {
        size_t line_end = line_start;
        while (line_end < size && chars[line_end] != '\n' && chars[line_end] != '\r') {
            ++line_end;
        }
        std::string_view line(chars + line_start, line_end - line_start);

        fields.clear();
        zedda::CsvStreamReader::parse_csv_line_sv(
            line, delim, quote, escape, scanner, fields, storage
        );

        const size_t n_cols = std::min(fields.size(), kMaxFuzzedCols);
        for (size_t c = 0; c < n_cols; ++c) {
            const std::string_view f = fields[c];
            auto& acc = accs[c];

            if (zedda::fast_is_null(f.data(), f.size())) {
                acc.update_null();
                continue;
            }

            zedda::ColumnType inferred = zedda::fast_detect_type(f.data(), f.size());
            (void)zedda::fast_looks_like_datetime(f.data(), f.size());
            if (acc.type == zedda::ColumnType::UNKNOWN) {
                acc.type = inferred;
            }

            hlls[c].add(f.data(), f.size());

            int64_t ival = 0;
            uint64_t uval = 0;
            bool is_u = false;
            if (zedda::fast_atoi64(f.data(), f.size(), ival, uval, is_u)) {
                if (is_u) {
                    acc.update_uint64(uval);
                } else {
                    acc.update_int64(ival);
                }
            } else {
                double dval = 0.0;
                if (zedda::fast_atod(f.data(), f.size(), dval)) {
                    acc.update(dval);
                } else {
                    double bval = zedda::fast_parse_bool(f.data(), f.size());
                    if (bval >= 0.0) {
                        acc.update(bval);
                    } else {
                        acc.update_string(f);
                    }
                }
            }
        }

        if (storage.size() > 4096) {
            storage.clear();
        }

        if (line_end < size && chars[line_end] == '\r' && line_end + 1 < size
            && chars[line_end + 1] == '\n') {
            line_start = line_end + 2;
        } else {
            line_start = line_end + 1;
        }
    }

    for (size_t c = 0; c < kMaxFuzzedCols; ++c) {
        accs[c].finalize();
        (void)hlls[c].count();
    }
    return 0;
}
