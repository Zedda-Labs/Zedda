#pragma once

#include <array>
#include <string>
#include <vector>
#include <cstdint>
#include "zedda/column_accumulator.hpp"
#include "zedda/correlation_engine.hpp"

namespace zedda {

// ─────────────────────────────────────────────────────────────────
//  ColumnProfile — everything we know about one column
// ─────────────────────────────────────────────────────────────────
struct ColumnProfile {
    // identity
    std::string name;
    std::string type_str;       // "int", "float", "str", etc.

    // legacy counts
    int64_t total_count    = 0;
    int64_t null_count     = 0;
    int64_t non_null_count = 0;
    int64_t unique_approx  = 0; // HyperLogLog estimate
    double  null_pct       = 0.0;
    double  unique_pct     = 0.0;
    int64_t type_mismatch_count = 0;
    double  type_mismatch_pct   = 0.0;

    // canonical counts (added for v0.5)
    int64_t valid_count       = 0;
    int64_t missing_count     = 0;
    int64_t invalid_count     = 0;
    int64_t parse_error_count = 0;
    std::vector<std::string> unsupported_types;

    // numeric stats (only for int/float cols)
    double mean     = 0.0;
    double stddev   = 0.0;
    double variance = 0.0;
    double skewness = 0.0;
    double kurtosis = 0.0;
    double val_min  = 0.0;
    double val_max  = 0.0;
    
    // ── Exact integer tracking ──────────────────
    bool is_pure_int64 = false;
    int64_t exact_int_min = 0;
    int64_t exact_int_max = 0;
    int64_t exact_int_sum = 0;
    bool exact_int_sum_overflowed = false;
    bool exact_numeric_overflowed = false;
    double range    = 0.0;

    // string stats (only for str cols)
    int64_t min_str_len  = 0;
    int64_t max_str_len  = 0;
    double  mean_str_len = 0.0;

    // health flags (for report highlighting)
    bool has_high_nulls    = false;  // null_pct > 20%
    bool is_constant       = false;  // unique_approx == 1
    bool is_high_cardinality = false; // unique_pct > 90%

    // ── Histogram bins (numeric cols only) ───────────────────────
    // 16 equal-width bins spanning [val_min, val_max].
    // Computed from a per-thread reservoir sample merged after all
    // threads finish — no second file read required.
    // All zeros for non-numeric or all-null columns.
    static constexpr int HIST_BINS = 16;
    std::array<int64_t, 16> histogram_bins = {};

    // ── Distinct string values (string cols, low-cardinality) ────
    // Populated when unique_approx <= DISTINCT_VALUES_CAP (100).
    // Empty for numeric cols or high-cardinality string cols.
    // Used by compare() to name exact new categories.
    std::vector<std::string> top_values;

    // ── Exact unique count ────────────────────────────────────────
    // Overrides unique_approx (HLL estimate) when exact counting
    // is possible.  For string cols: populated whenever
    // !distinct_overflowed.  For numeric cols: populated when
    // the merged exact_numeric_values set did not overflow.
    int64_t unique_exact       = -1;   // -1 = not computed
    bool    exact_unique_valid = false;
};

// ─────────────────────────────────────────────────────────────────
//  DatasetProfile — the complete EDA result
// ─────────────────────────────────────────────────────────────────
struct DatasetProfile {
    // file info
    std::string file_path;
    std::string file_name;

    // shape
    int64_t num_rows    = 0;
    int64_t num_cols    = 0;
    int64_t num_numeric = 0;
    int64_t num_string  = 0;

    // overall health
    double overall_null_pct      = 0.0;
    int64_t total_null_cells     = 0;
    int64_t total_cells          = 0;

    // timing
    double scan_time_ms = 0.0;
    bool is_sampled = false;

    // per-column profiles
    std::vector<ColumnProfile> columns;

    // true pearson correlations (computed in single pass)
    std::vector<CorrelationResult> correlations;

    // FIX PERF-1: Set to true when correlation was skipped because the
    // number of numeric columns exceeded the threshold. Python layer
    // displays a yellow warning when this is true.
    bool correlation_skipped = false;

    // Fast native C++ JSON serialization (bypasses nanobind proxy overhead)
    std::string to_json(int indent = 2) const;
};

} // namespace zedda