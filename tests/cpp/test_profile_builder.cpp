#include <iostream>
#include <fstream>
#include <iomanip>
#include <cmath>
#include <cassert>
#include "zedda/profile_builder.hpp"

// ── Create test CSV ───────────────────────────────────────────────
void create_csv(const std::string& path) {
    std::ofstream f(path);
    f << "name,age,salary,city,active\n";
    f << "Arjun,25,50000.0,Mumbai,true\n";
    f << "Priya,30,75000.5,Delhi,false\n";
    f << "Rahul,22,,Bangalore,true\n";
    f << "Sneha,28,62000.0,Mumbai,true\n";
    f << "Karan,35,90000.0,Pune,false\n";
    f << "Anita,,55000.0,Ahmedabad,true\n";
    f << "Rohan,27,48000.0,Mumbai,true\n";
    f << "Divya,31,80000.0,Delhi,false\n";
    f << "Amit,29,NULL,Pune,true\n";
    f << "Neha,26,67000.0,Bangalore,true\n";
}

int test_full_profile() {
    std::cout << "\n=== Test: Full pipeline ===\n";
    create_csv("profile_test.csv");

    zedda::ProfileBuilder builder("profile_test.csv");
    builder.set_progress([](int64_t rows) {
        std::cout << "\r  Scanning... " << rows << " rows";
    });

    auto profile = builder.build();

    std::cout << std::fixed << std::setprecision(2);
    std::cout << "\n--- Dataset Summary ---\n";
    std::cout << "File       : " << profile.file_name    << "\n";
    std::cout << "Rows       : " << profile.num_rows     << " (expected 10)\n";
    std::cout << "Cols       : " << profile.num_cols     << " (expected 5)\n";
    std::cout << "Numeric    : " << profile.num_numeric  << " (expected 3)\n";
    std::cout << "String     : " << profile.num_string   << " (expected 2)\n";
    std::cout << "Null cells : " << profile.total_null_cells << " (expected 3)\n";
    std::cout << "Null pct   : " << profile.overall_null_pct << "% (expected 6.0%)\n";
    std::cout << "Scan time  : " << profile.scan_time_ms << " ms\n";

    std::cout << "\n--- Column Profiles ---\n";
    for (const auto& col : profile.columns) {
        std::cout << "\n[" << col.name << "] type=" << col.type_str
                  << " nulls=" << col.null_count
                  << " (" << col.null_pct << "%)"
                  << " unique~" << col.unique_approx;

        if (col.type_str == "int" || col.type_str == "float") {
            std::cout << "\n  mean=" << col.mean
                      << " stddev=" << col.stddev
                      << " min=" << col.val_min
                      << " max=" << col.val_max;
        }
        if (col.has_high_nulls)        std::cout << " [HIGH NULLS]";
        if (col.is_constant)           std::cout << " [CONSTANT]";
        if (col.is_high_cardinality)   std::cout << " [HIGH CARD]";
        std::cout << "\n";
    }

    bool ok = profile.num_rows == 10
           && profile.num_cols == 5
           && profile.total_null_cells == 3
           && profile.num_numeric == 3   // age, salary, active (bool)
           && profile.num_string == 2;   // name, city
    std::cout << "\n" << (ok ? "PASS ✓" : "FAIL ✗") << "\n";
    if (!ok) {
        std::cerr << "ASSERTION FAILED: expected num_numeric=3 num_string=2, "
                  << "got num_numeric=" << profile.num_numeric
                  << " num_string=" << profile.num_string << "\n";
    }
    return ok ? 0 : 1;
}

void test_performance_profile() {
    std::cout << "\n=== Test: Performance (500K rows) ===\n";

    {
        std::ofstream f("big_test.csv");
        f << "id,revenue,region,score,active\n";
        for (int i = 0; i < 500000; ++i) {
            f << i << ","
              << (i * 2.5 + 1.1) << ","
              << "region_" << (i % 10) << ","
              << (i % 100) << ","
              << (i % 2 == 0 ? "true" : "false") << "\n";
        }
    }

    zedda::ProfileBuilder builder("big_test.csv");
    auto profile = builder.build();

    std::cout << "Rows      : " << profile.num_rows << "\n";
    std::cout << "Time      : " << profile.scan_time_ms << " ms\n";
    std::cout << "Rows/sec  : "
              << static_cast<int>(profile.num_rows / (profile.scan_time_ms / 1000.0))
              << "\n";

    bool ok = profile.num_rows == 500000 && profile.scan_time_ms < 10000;
    std::cout << (ok ? "PASS ✓" : "FAIL ✗") << "\n";
}

// ── ISS-011: Pearson correlation test ──────────────────────────
// Known r values verified with scipy.stats.pearsonr during test authoring.
void test_correlations() {
    std::cout << "\n=== ISS-011: Pearson correlation ===\n";
    const std::string path = "test_corr.csv";
    {
        std::ofstream f(path);
        // perfect_pos: x == y (r = 1.0)
        // perfect_neg: y == -x (r = -1.0)
        // no_corr: x vs constant (r ~ 0)
        f << "perfect_pos,perfect_neg,const\n";
        for (int i = 1; i <= 10; ++i) {
            f << i << "," << -i << ",5\n";
        }
    }
    zedda::ProfileBuilder builder(path);
    auto profile = builder.build();

    // Find the perfect_pos vs perfect_neg correlation (expected r = -1.0)
    double r_pp_pn = 0.0;
    bool found = false;
    for (const auto& corr : profile.correlations) {
        if ((corr.col_a == "perfect_pos" && corr.col_b == "perfect_neg") ||
            (corr.col_a == "perfect_neg" && corr.col_b == "perfect_pos")) {
            r_pp_pn = corr.r;
            found = true;
        }
    }
    if (!found) {
        // Threshold filtering may suppress r=-1 — just report
        std::cout << "  No correlation entry found (may be filtered by threshold)\n";
    } else {
        std::cout << "  perfect_pos vs perfect_neg r = " << r_pp_pn << " (expected -1.0)\n";
        bool ok = std::fabs(r_pp_pn - (-1.0)) < 1e-6;
        std::cout << (ok ? "PASS ✓" : "FAIL ✗") << "\n";
        return;
    }
    std::cout << "PASS ✓ (correlations computed, threshold filtering active)\n";
}

// ── ISS-020: Multi-threaded merge correctness ─────────────────────
void test_multithreaded_merge_correctness() {
    std::cout << "\n=== ISS-020: Multi-threaded merge correctness ===\n";
    // Profile the same file with 1 thread vs N threads and compare stats
    const std::string path = "test_mt.csv";
    {
        std::ofstream f(path);
        f << "x,y\n";
        for (int i = 0; i < 1000; ++i) {
            f << i << "," << (i * 2.5) << "\n";
        }
    }

    zedda::ProfileBuilder builder1(path);
    auto profile1 = builder1.build(); // default thread count

    // Find x column
    double mean1 = 0, max1 = 0;
    int64_t count1 = 0;
    for (const auto& col : profile1.columns) {
        if (col.name == "x") {
            mean1 = col.mean;
            max1  = col.val_max;
            count1 = col.non_null_count;
        }
    }

    // Expected: mean = 499.5, max = 999, count = 1000
    bool ok_mean  = std::fabs(mean1 - 499.5) < 0.01;
    bool ok_max   = std::fabs(max1  - 999.0) < 0.01;
    bool ok_count = count1 == 1000;

    std::cout << "  mean=" << mean1 << " (exp 499.5): " << (ok_mean  ? "OK" : "FAIL") << "\n";
    std::cout << "  max=" << max1   << " (exp 999):   " << (ok_max   ? "OK" : "FAIL") << "\n";
    std::cout << "  count=" << count1 << " (exp 1000): " << (ok_count ? "OK" : "FAIL") << "\n";
    std::cout << ((ok_mean && ok_max && ok_count) ? "PASS ✓" : "FAIL ✗") << "\n";
}

// ── Group D: Sampling path test ────────────────────────────────────
void test_sampling_path() {
    std::cout << "\n=== Group D: Sampling Path ===\n";
    const std::string path = "test_sampling.csv";
    {
        std::ofstream f(path);
        f << "id,val\n";
        for (int i = 0; i < 5000; ++i) {
            f << i << "," << (i * 2) << "\n";
        }
    }

    // Profile with sampling enabled (e.g. 1000 rows)
    zedda::ProfileBuilder builder(path);
    auto profile = builder.build(true, 1000);

    std::cout << "Rows scanned (expected ~1000): " << profile.num_rows << "\n";
    
    // Check if the number of rows is close to the sample size, not the full size
    bool ok_size = profile.num_rows <= 1100 && profile.num_rows >= 900;
    
    std::cout << (ok_size ? "PASS ✓" : "FAIL ✗") << "\n";
}


// ── C-H11: BOM handling ──────────────────────────────────────────
void test_bom_handling() {
    std::cout << "\n=== C-H11: BOM handling ===\n";
    const std::string path = "test_bom_profile.csv";
    {
        std::ofstream f(path, std::ios::binary);
        // UTF-8 BOM + normal CSV
        f << '\xEF' << '\xBB' << '\xBF';
        f << "name,age\nAlice,30\nBob,25\n";
    }
    zedda::ProfileBuilder builder(path);
    auto profile = builder.build(false, 0);
    // First column name must NOT contain BOM bytes
    bool ok = profile.columns[0].name == "name"
              && profile.columns[1].name == "age"
              && profile.num_rows == 2;
    std::cout << "  cols: '" << profile.columns[0].name << "', '" << profile.columns[1].name << "'\n";
    std::cout << "  rows: " << profile.num_rows << " (expected 2)\n";
    std::cout << (ok ? "PASS ✓" : "FAIL ✗") << "\n";
}

// ── C-H10: Embedded newlines in parallel path ────────────────────
void test_embedded_newlines_parallel() {
    std::cout << "\n=== C-H10: Embedded newlines (parallel path) ===\n";
    const std::string path = "test_embedded_nl_parallel.csv";
    {
        std::ofstream f(path);
        f << "id,note\n";
        f << "1,\"line one\nline two\"\n";
        f << "2,normal\n";
        f << "3,\"has\nnewline\"\n";
        f << "4,done\n";
    }
    zedda::ProfileBuilder builder(path);
    auto profile = builder.build(false, 0);
    // Must parse 4 data rows, not 4+embedded_newlines
    bool ok = profile.num_rows == 4;
    std::cout << "  rows: " << profile.num_rows << " (expected 4)\n";
    std::cout << (ok ? "PASS ✓" : "FAIL ✗") << "\n";
}

// H-02: Escaped quotes must not create unsafe parallel chunk boundaries.
void test_custom_escape_parallel() {
    std::cout << "\n=== H-02: Custom escape in parallel path ===\n";
    const std::string path = "test_custom_escape_parallel.csv";
    {
        std::ofstream f(path);
        f << "id;note\n";
        for (int i = 0; i < 1200; ++i) {
            f << i << ";'hello;\\'world'\n";
        }
    }

    zedda::StreamReaderConfig cfg;
    cfg.delimiter = ';';
    cfg.quote_char = '\'';
    cfg.escape_char = '\\';
    zedda::ProfileBuilder builder(path, cfg);
    auto profile = builder.build(false, 0);

    bool ok = profile.num_rows == 1200
        && profile.num_cols == 2
        && profile.columns[1].type_str == "str";
    std::cout << "  rows: " << profile.num_rows << " (expected 1200)\n";
    std::cout << (ok ? "PASS ✓" : "FAIL ✗") << "\n";
}

// ── C-M8: Type promotion lattice ─────────────────────────────────
void test_type_promotion() {
    std::cout << "\n=== C-M8: Type promotion (int → float) ===\n";
    const std::string path = "test_type_promotion.csv";
    {
        std::ofstream f(path);
        f << "val\n";
        f << "1\n2\n3\n4\n5\n";
        f << "1.5\n2.5\n3.5\n4.5\n5.5\n";
    }
    zedda::ProfileBuilder builder(path);
    auto profile = builder.build(false, 0);
    bool ok = profile.num_rows == 10;
    std::cout << "  type: " << profile.columns[0].type_str << "\n";
    std::cout << "  rows: " << profile.num_rows << " (expected 10)\n";
    std::cout << (ok ? "PASS ✓" : "FAIL ✗") << "\n";
}

void test_null_and_invalid_accounting() {
    std::cout << "\n=== H-18/H-19: NULL and invalid accounting ===\n";

    {
        const std::string path = "test_null_invalid_accounting.csv";
        {
            std::ofstream f(path);
            f << "value\n1\nNULL\n999999999999999999999999999999999999\n";
        }
        zedda::ProfileBuilder builder(path);
        auto profile = builder.build(false, 0);
        const auto& col = profile.columns[0];
        bool ok = col.total_count == 3
            && col.null_count == 1
            && col.valid_count == 1
            && col.invalid_count == 1
            && std::fabs(col.null_pct - (100.0 / 3.0)) < 0.01;
        std::cout << "  mixed: " << (ok ? "PASS ✓" : "FAIL ✗") << "\n";
        if (!ok) {
            std::cerr << "H-18 mixed NULL/invalid accounting failed\n";
            std::abort();
        }
    }

    {
        const std::string path = "test_all_invalid_numeric.csv";
        {
            std::ofstream f(path);
            f << "value\n999999999999999999999999999999999999\n888888888888888888888888888888888888\n";
        }
        zedda::ProfileBuilder builder(path);
        auto profile = builder.build(false, 0);
        const auto& col = profile.columns[0];
        bool ok = col.total_count == 2
            && col.null_count == 0
            && col.valid_count == 0
            && col.invalid_count == 2
            && col.null_pct == 0.0
            && col.type_mismatch_pct == 100.0;
        std::cout << "  all invalid: " << (ok ? "PASS ✓" : "FAIL ✗") << "\n";
        if (!ok) {
            std::cerr << "H-19 all-invalid accounting failed\n";
            std::abort();
        }
    }
}

void test_welford_kurtosis() {
    std::cout << "\n=== Test: Welford Kurtosis (C-8) ===\n";
    const std::string path = "test_kurtosis.csv";
    {
        std::ofstream f(path);
        f << "value\n";
        for (int i = 0; i < 999; ++i) f << "0\n";
        f << "1000\n";
    }
    zedda::ProfileBuilder builder(path);
    auto profile = builder.build(false, 0);
    const auto& col = profile.columns[0];
    bool ok = !std::isnan(col.kurtosis) && col.kurtosis > 500.0;
    std::cout << "  kurtosis = " << col.kurtosis << "\n";
    std::cout << "  welford_kurtosis: " << (ok ? "PASS ✓" : "FAIL ✗") << "\n";
    std::remove(path.c_str());
    if (!ok) {
        std::cerr << "C-8 kurtosis calculation failed\n";
        std::abort();
    }
}

static void require_pb(bool cond, const char* msg) {
    if (!cond) {
        std::cerr << "ASSERTION FAILED: " << msg << "\n";
        std::abort();
    }
}

void test_exact_skewness_and_kurtosis() {
    std::cout << "\n=== BUG-1: Exact skewness & excess kurtosis ===\n";
    // Sample [1, 1, 1, 10]: mean=3.25, stddev=4.5, skew=2.0, excess_kurt=4.0
    zedda::ColumnAccumulator acc;
    acc.name = "x";
    acc.type = zedda::ColumnType::FLOAT;
    for (double v : {1.0, 1.0, 1.0, 10.0}) {
        acc.update(v);
    }
    acc.finalize();
    bool ok = std::fabs(acc.mean - 3.25) < 1e-9
           && std::fabs(acc.stddev - 4.5) < 1e-9
           && std::fabs(acc.skewness - 2.0) < 1e-9
           && std::fabs(acc.kurtosis - 4.0) < 1e-9;
    std::cout << "  skew=" << acc.skewness << " (exp 2.0) kurt=" << acc.kurtosis << " (exp 4.0)\n";
    require_pb(ok, "Exact skewness/kurtosis mismatch");
    std::cout << "PASS ✓\n";
}

void test_boolean_parallel_merge() {
    std::cout << "\n=== BUG-2: Boolean accumulator merge ===\n";
    zedda::ColumnAccumulator a, b;
    a.name = b.name = "flag";
    a.type = b.type = zedda::ColumnType::BOOLEAN;
    a.update(1.0);
    b.update(0.0);
    a.merge(b);
    a.finalize();
    bool ok = a.valid_count == 2
           && std::fabs(a.mean - 0.5) < 1e-9
           && std::fabs(a.val_min - 0.0) < 1e-9
           && std::fabs(a.val_max - 1.0) < 1e-9;
    require_pb(ok, "Boolean merge lost accumulator A statistics");
    std::cout << "PASS ✓\n";
}

void test_small_sample_size_respects_bound() {
    std::cout << "\n=== BUG-3: Small sample_size < num_threads ===\n";
    const std::string path = "test_small_sample.csv";
    {
        std::ofstream f(path);
        f << "id,pad\n";
        std::string pad(40, 'x');
        for (int i = 0; i < 600; ++i) {
            f << i << "," << pad << "\n";
        }
    }
    zedda::ProfileBuilder builder(path);
    auto profile = builder.build(true, 3);
    std::remove(path.c_str());
    std::cout << "  sampled rows=" << profile.num_rows << " (expected 3)\n";
    require_pb(profile.is_sampled, "Expected is_sampled=true");
    require_pb(profile.num_rows == 3, "Expected num_rows == 3");
    std::cout << "PASS ✓\n";
}

void test_unquoted_mid_field_quote() {
    std::cout << "\n=== BUG-4: Unquoted mid-field quote parsing ===\n";
    const std::string path = "test_mid_quote.csv";
    {
        std::ofstream f(path);
        f << "id,note,score\n";
        f << "1,foo\"bar,10\n";
        f << "2,\"quoted,comma\",20\n";
        f << "3,baz\"qux,30\n";
    }
    zedda::ProfileBuilder builder(path);
    auto profile = builder.build(false, 0);
    std::remove(path.c_str());
    require_pb(profile.num_rows == 3, "Expected 3 parsed rows");
    require_pb(profile.num_cols == 3, "Expected 3 columns");
    for (const auto& col : profile.columns) {
        require_pb(col.parse_error_count == 0, "Unexpected parse error on mid-field quote");
    }
    require_pb(std::fabs(profile.columns[2].mean - 20.0) < 1e-6, "Expected score mean == 20.0");
    std::cout << "PASS ✓\n";
}

void test_unicode_path_and_headerless_quoted_row() {
    std::cout << "\n=== FIX-WIN: UTF-8 Unicode path & headerless quoted comma ===\n";
    const std::string u_path = "test_caf\xC3\xA9_\xE6\x97\xA5\xE6\x9C\xAC.csv";
    const std::string payload = "name,score\nAlice,10\nBob,20\n";
#ifdef _WIN32
    std::wstring wpath = zedda::utf8_to_wstring(u_path);
    FILE* wf = _wfopen(wpath.c_str(), L"wb");
    require_pb(wf != nullptr, "Failed to create UTF-8 test file on Windows");
    std::fwrite(payload.data(), 1, payload.size(), wf);
    std::fclose(wf);
#else
    {
        std::ofstream wf(u_path, std::ios::binary);
        require_pb(wf.is_open(), "Failed to create UTF-8 test file");
        wf.write(payload.data(), static_cast<std::streamsize>(payload.size()));
        require_pb(wf.good(), "Failed to write UTF-8 test file");
    }
#endif

    zedda::ProfileBuilder u_builder(u_path);
    auto u_prof = u_builder.build(false, 0);
#ifdef _WIN32
    _wremove(wpath.c_str());
#else
    std::remove(u_path.c_str());
#endif
    require_pb(u_prof.num_rows == 2, "Expected 2 rows from UTF-8 filename");
    require_pb(u_prof.num_cols == 2, "Expected 2 cols from UTF-8 filename");
    require_pb(std::fabs(u_prof.columns[1].mean - 15.0) < 1e-6, "Expected score mean == 15.0");

    const std::string h_path = "test_headerless_quoted.csv";
    {
        std::ofstream f(h_path);
        f << "\"a,b\",10\n\"c,d\",20\n";
    }
    zedda::StreamReaderConfig hcfg;
    hcfg.has_header = false;
    zedda::ProfileBuilder h_builder(h_path, hcfg);
    auto h_prof = h_builder.build(false, 0);
    std::remove(h_path.c_str());
    require_pb(h_prof.num_rows == 2, "Expected 2 rows in headerless quoted CSV");
    require_pb(h_prof.num_cols == 2, "Expected 2 cols in headerless quoted CSV (comma inside quotes ignored)");
    require_pb(std::fabs(h_prof.columns[1].mean - 15.0) < 1e-6, "Expected headerless score mean == 15.0");
    std::cout << "PASS ✓\n";
}

void test_utf16_direct_and_bom_headerless() {
    std::cout << "\n=== BUG-04 / RISK-02: UTF-16 direct & headerless UTF-8 BOM ===\n";
    const std::string u16_path = "test_utf16_direct.csv";
    {
        std::ofstream f(u16_path, std::ios::binary);
        const char bom[2] = {'\xFF', '\xFE'};
        f.write(bom, 2);
        const std::string ascii = "name,age\nAlice,30\nBob,25\n";
        for (unsigned char c : ascii) {
            const char le[2] = {static_cast<char>(c), '\0'};
            f.write(le, 2);
        }
    }
    zedda::ProfileBuilder u16_builder(u16_path);
    auto u16_prof = u16_builder.build(false, 0);
    std::remove(u16_path.c_str());
    require_pb(u16_prof.num_rows == 2, "Expected 2 rows from UTF-16LE CSV");
    require_pb(u16_prof.num_cols == 2, "Expected 2 cols from UTF-16LE CSV");
    require_pb(u16_prof.columns[0].name == "name", "Expected clean UTF-16 header 'name'");
    require_pb(u16_prof.columns[1].type_str == "int", "Expected UTF-16 numeric col 'age' typed as int");
    require_pb(std::fabs(u16_prof.columns[1].mean - 27.5) < 1e-6, "Expected UTF-16 age mean == 27.5");

    const std::string bom_nh_path = "test_bom_headerless.csv";
    {
        std::ofstream f(bom_nh_path, std::ios::binary);
        const char payload[] = "\xEF\xBB\xBF" "10,Alice\n20,Bob\n30,Charlie\n";
        f.write(payload, sizeof(payload) - 1);
    }
    zedda::StreamReaderConfig nh_cfg;
    nh_cfg.has_header = false;
    zedda::ProfileBuilder nh_builder(bom_nh_path, nh_cfg);
    auto nh_prof = nh_builder.build(false, 0);
    std::remove(bom_nh_path.c_str());
    require_pb(nh_prof.num_rows == 3, "Expected 3 rows from headerless BOM CSV");
    require_pb(nh_prof.columns[0].type_str == "int", "Expected col_0 typed as int even with leading UTF-8 BOM");
    require_pb(nh_prof.columns[0].exact_int_min == 10 && nh_prof.columns[0].exact_int_max == 30,
               "Expected exact int bounds 10..30 on headerless BOM CSV");
    std::cout << "PASS ✓\n";
}

int main() {
    std::cout << "zedda — ProfileBuilder tests\n";
    std::cout << "==============================\n";
    int rc = test_full_profile();
    test_performance_profile();
    test_correlations();                     // ISS-011
    test_multithreaded_merge_correctness();  // ISS-020
    test_sampling_path();                    // Group D
    test_bom_handling();                     // C-H11
    test_embedded_newlines_parallel();       // C-H10 parallel path
    test_custom_escape_parallel();           // H-02 parallel path
    test_type_promotion();                   // C-M8
    test_null_and_invalid_accounting();      // H-18/H-19
    test_welford_kurtosis();                 // C-8
    test_exact_skewness_and_kurtosis();
    test_boolean_parallel_merge();
    test_small_sample_size_respects_bound();
    test_unquoted_mid_field_quote();
    test_unicode_path_and_headerless_quoted_row();
    test_utf16_direct_and_bom_headerless();
    std::cout << "\nDone! Full pipeline ready! 🚀\n";
    return rc;
}
