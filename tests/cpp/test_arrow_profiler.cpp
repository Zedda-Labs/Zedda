// ─────────────────────────────────────────────────────────────────────────────
//  test_arrow_profiler.cpp — Regression tests for ArrowProfiler
//
//  ISS-001: Column-count mismatch must throw, not OOB.
//  ISS-012: This file's existence closes the "no C++ test" finding.
// ─────────────────────────────────────────────────────────────────────────────

#include "zedda/arrow_profiler.hpp"
#include <cassert>
#include <cstdio>
#include <cstring>
#include <stdexcept>
#include <string>
#include <vector>

// ── Helpers to build minimal Arrow C Data Interface structs ─────────────────

// Dummy release callback (no-op, we manage memory manually in tests)
static void dummy_release_schema(struct ArrowSchema* schema) {
    (void)schema;
}
static void dummy_release_array(struct ArrowArray* array) {
    (void)array;
}

// Build a minimal ArrowSchema with N int32 children
struct TestSchema {
    ArrowSchema root;
    std::vector<ArrowSchema> children;
    std::vector<ArrowSchema*> child_ptrs;
    std::vector<std::string> child_names;

    TestSchema(int n) : children(n), child_names(n) {
        for (int i = 0; i < n; ++i) {
            child_names[i] = "col" + std::to_string(i);
            children[i].format = "i";  // int32
            children[i].name = child_names[i].c_str();
            children[i].metadata = nullptr;
            children[i].flags = 0;
            children[i].n_children = 0;
            children[i].children = nullptr;
            children[i].dictionary = nullptr;
            children[i].release = dummy_release_schema;
            children[i].private_data = nullptr;
        }
        child_ptrs.resize(n);
        for (int i = 0; i < n; ++i) {
            child_ptrs[i] = &children[i];
        }

        root.format = "+s";  // struct
        root.name = "root";
        root.metadata = nullptr;
        root.flags = 0;
        root.n_children = n;
        root.children = child_ptrs.data();
        root.dictionary = nullptr;
        root.release = dummy_release_schema;
        root.private_data = nullptr;
    }
};

// Build a minimal ArrowArray with N int32 children, each with `num_rows` rows
struct TestArray {
    ArrowArray root;
    std::vector<ArrowArray> children;
    std::vector<ArrowArray*> child_ptrs;
    std::vector<std::vector<int32_t>> data_buffers;
    std::vector<std::vector<const void*>> buffer_ptrs;

    TestArray(int n, int64_t num_rows) : children(n), data_buffers(n), buffer_ptrs(n) {
        for (int i = 0; i < n; ++i) {
            data_buffers[i].resize(num_rows, i + 1);  // fill with column index + 1
            buffer_ptrs[i] = { nullptr, data_buffers[i].data() };

            children[i].length = num_rows;
            children[i].null_count = 0;
            children[i].offset = 0;
            children[i].n_buffers = 2;
            children[i].n_children = 0;
            children[i].buffers = buffer_ptrs[i].data();
            children[i].children = nullptr;
            children[i].dictionary = nullptr;
            children[i].release = dummy_release_array;
            children[i].private_data = nullptr;
        }
        child_ptrs.resize(n);
        for (int i = 0; i < n; ++i) {
            child_ptrs[i] = &children[i];
        }

        root.length = num_rows;
        root.null_count = 0;
        root.offset = 0;
        root.n_buffers = 1;
        root.n_children = n;
        const void* null_buf = nullptr;
        // We need a stable pointer for buffers
        root.buffers = &null_buf;  // will be overwritten below
        root.children = child_ptrs.data();
        root.dictionary = nullptr;
        root.release = dummy_release_array;
        root.private_data = nullptr;
    }
};

// ── Tests ───────────────────────────────────────────────────────────────────

// ISS-001: Consuming a batch with mismatched column count must throw
static void test_column_count_mismatch_throws() {
    printf("  test_column_count_mismatch_throws ... ");

    zedda::ArrowProfiler profiler("test.csv", 10);

    // First batch: 3 columns — should succeed
    TestSchema schema3(3);
    TestArray array3(3, 5);
    profiler.consume_batch(
        reinterpret_cast<uintptr_t>(&schema3.root),
        reinterpret_cast<uintptr_t>(&array3.root)
    );

    // Second batch: 5 columns — should throw runtime_error
    TestSchema schema5(5);
    TestArray array5(5, 5);
    bool threw = false;
    try {
        profiler.consume_batch(
            reinterpret_cast<uintptr_t>(&schema5.root),
            reinterpret_cast<uintptr_t>(&array5.root)
        );
    } catch (const std::runtime_error& e) {
        threw = true;
        // Verify error message mentions the expected/actual counts
        std::string msg = e.what();
        if (msg.find("3") == std::string::npos || msg.find("5") == std::string::npos) {
            fprintf(stderr, "Expected '3' and '5' in mismatch message: %s\n", msg.c_str());
            std::abort();
        }
    }
    if (!threw) {
        fprintf(stderr, "Expected runtime_error for column count mismatch\n");
        std::abort();
    }

    printf("PASS\n");
}

// ISS-001: Array with different n_children than Schema must throw (Issue 80)
static void test_mismatched_schema_and_array_throws() {
    printf("  test_mismatched_schema_and_array_throws ... ");

    zedda::ArrowProfiler profiler("test.csv", 10);
    
    // First batch: 3 columns (matches)
    TestSchema schema3(3);
    TestArray array3(3, 5);
    profiler.consume_batch(
        reinterpret_cast<uintptr_t>(&schema3.root),
        reinterpret_cast<uintptr_t>(&array3.root)
    );

    // Second batch: schema says 3, but array has 4 columns (too many)
    TestArray array4(4, 5);
    bool threw1 = false;
    try {
        profiler.consume_batch(
            reinterpret_cast<uintptr_t>(&schema3.root),
            reinterpret_cast<uintptr_t>(&array4.root)
        );
    } catch (const std::runtime_error&) { threw1 = true; }
    if (!threw1) {
        fprintf(stderr, "Expected runtime_error for array having too many columns\n");
        std::abort();
    }

    // Third batch: schema says 3, but array has 2 columns (too few)
    TestArray array2(2, 5);
    bool threw2 = false;
    try {
        profiler.consume_batch(
            reinterpret_cast<uintptr_t>(&schema3.root),
            reinterpret_cast<uintptr_t>(&array2.root)
        );
    } catch (const std::runtime_error&) { threw2 = true; }
    if (!threw2) {
        fprintf(stderr, "Expected runtime_error for array having too few columns\n");
        std::abort();
    }

    printf("PASS\n");
}

// Basic smoke test: consume a valid batch and finalize
static void test_basic_profiling_works() {
    printf("  test_basic_profiling_works ... ");

    zedda::ArrowProfiler profiler("test.csv", 5);

    TestSchema schema(2);
    TestArray array(2, 5);
    profiler.consume_batch(
        reinterpret_cast<uintptr_t>(&schema.root),
        reinterpret_cast<uintptr_t>(&array.root)
    );

    auto profile = profiler.finalize();
    assert(profile.num_cols == 2);
    assert(profile.columns.size() == 2);

    printf("PASS\n");
}

// Null pointer validation
static void test_null_pointer_throws() {
    printf("  test_null_pointer_throws ... ");

    zedda::ArrowProfiler profiler("test.csv", 5);

    bool threw = false;
    try {
        profiler.consume_batch(0, 0);
    } catch (const std::runtime_error&) {
        threw = true;
    }
    if (!threw) {
        fprintf(stderr, "Expected runtime_error for null pointers\n");
        std::abort();
    }

    printf("PASS\n");
}

// Multiple valid batches with same schema should succeed
static void test_multiple_same_schema_batches() {
    printf("  test_multiple_same_schema_batches ... ");

    zedda::ArrowProfiler profiler("test.csv", 20);

    TestSchema schema(3);
    TestArray array1(3, 5);
    TestArray array2(3, 5);

    profiler.consume_batch(
        reinterpret_cast<uintptr_t>(&schema.root),
        reinterpret_cast<uintptr_t>(&array1.root)
    );
    profiler.consume_batch(
        reinterpret_cast<uintptr_t>(&schema.root),
        reinterpret_cast<uintptr_t>(&array2.root)
    );

    auto profile = profiler.finalize();
    assert(profile.num_cols == 3);

    printf("PASS\n");
}

static void test_genuine_null_remains_null() {
    printf("  test_genuine_null_remains_null ... ");

    zedda::ArrowProfiler profiler("test.csv", 2);
    TestSchema schema(1);
    TestArray array(1, 2);
    uint8_t validity[] = {0x01};  // first row valid, second row null
    array.buffer_ptrs[0][0] = validity;
    array.children[0].null_count = 1;
    profiler.consume_batch(
        reinterpret_cast<uintptr_t>(&schema.root),
        reinterpret_cast<uintptr_t>(&array.root)
    );

    auto profile = profiler.finalize();
    assert(profile.columns[0].null_count == 1);
    assert(profile.columns[0].non_null_count == 1);
    assert(profile.columns[0].unsupported_types.empty());

    printf("PASS\n");
}

static void test_unsupported_format_is_reported() {
    printf("  test_unsupported_format_is_reported ... ");

    for (const char* format : {"+m", "+w"}) {
        zedda::ArrowProfiler profiler("test.arrow", 5);
        TestSchema schema(1);
        schema.children[0].format = format;  // map and union-like unsupported formats
        TestArray array(1, 5);
        profiler.consume_batch(
            reinterpret_cast<uintptr_t>(&schema.root),
            reinterpret_cast<uintptr_t>(&array.root)
        );

        auto profile = profiler.finalize();
        assert(profile.columns[0].unsupported_types.size() == 1);
        assert(profile.columns[0].unsupported_types[0] == format);
        assert(profile.columns[0].null_count == 5);
    }

    printf("PASS\n");
}

static void require_ap(bool cond, const char* msg) {
    if (!cond) {
        fprintf(stderr, "ASSERTION FAILED: %s\n", msg);
        std::abort();
    }
}

static void test_large_integer_identity_is_exact() {
    printf("  test_large_integer_identity_is_exact ... ");

    zedda::ColumnAccumulator accumulator;
    accumulator.type = zedda::ColumnType::INTEGER;
    accumulator.update_int64(9007199254740992LL);
    accumulator.update_int64(9007199254740993LL);
    accumulator.update_int64(9007199254740994LL);
    accumulator.update_uint64(9007199254740992ULL);
    accumulator.update_uint64(9007199254740993ULL);
    accumulator.update_uint64(18446744073709551615ULL);
    accumulator.finalize();

    require_ap(accumulator.exact_int_values.size() + accumulator.exact_uint_values.size() == 4,
               "Expected 4 distinct large integer values");
    require_ap(!accumulator.exact_integer_overflowed, "Expected exact_integer_overflowed=false");

    printf("PASS\n");
}

static void test_integer_cardinality_cap_and_memory_bounded() {
    printf("  test_integer_cardinality_cap_and_memory_bounded ... ");

    // Under cap: 500 distinct values
    zedda::ColumnAccumulator acc_small;
    acc_small.type = zedda::ColumnType::INTEGER;
    for (int64_t i = 0; i < 500; ++i) {
        acc_small.update_int64(i);
    }
    require_ap(acc_small.exact_int_values.size() == 500, "Expected 500 exact_int_values");
    require_ap(!acc_small.exact_integer_overflowed, "Expected exact_integer_overflowed=false under cap");

    // Over cap: 1,000,000 distinct values
    zedda::ColumnAccumulator acc_large;
    acc_large.type = zedda::ColumnType::INTEGER;
    for (int64_t i = 0; i < 1'000'000; ++i) {
        acc_large.update_int64(i);
    }
    require_ap(acc_large.exact_integer_overflowed, "Expected exact_integer_overflowed=true over cap");
    require_ap(acc_large.exact_int_values.empty(), "Expected exact_int_values cleared");
    require_ap(acc_large.exact_uint_values.empty(), "Expected exact_uint_values cleared");

    printf("PASS\n");
}

static void test_wide_correlate_flag() {
    printf("  test_wide_correlate_flag ... ");

    constexpr int ncols = 55;
    constexpr int64_t nrows = 8;
    TestSchema schema(ncols);
    TestArray array(ncols, nrows);
    for (int r = 0; r < nrows; ++r) {
        array.data_buffers[0][r] = r;
        array.data_buffers[1][r] = 2 * r;
    }

    zedda::ArrowProfiler prof_default("wide.parquet", nrows, false);
    prof_default.consume_batch(
        reinterpret_cast<uintptr_t>(&schema.root),
        reinterpret_cast<uintptr_t>(&array.root)
    );
    auto res_default = prof_default.finalize();
    require_ap(res_default.correlation_skipped, "Expected wide correlation_skipped=true");
    require_ap(res_default.correlations.empty(), "Expected empty correlations when correlate=false");

    zedda::ArrowProfiler prof_forced("wide.parquet", nrows, true);
    prof_forced.consume_batch(
        reinterpret_cast<uintptr_t>(&schema.root),
        reinterpret_cast<uintptr_t>(&array.root)
    );
    auto res_forced = prof_forced.finalize();
    require_ap(!res_forced.correlation_skipped, "Expected correlation_skipped=false when correlate=true");
    require_ap(!res_forced.correlations.empty(), "Expected correlations when correlate=true");

    printf("PASS\n");
}

static void test_small_int_correlations_and_binary() {
    printf("  test_small_int_correlations_and_binary ... ");

    // Build schema with int8 ("c"), uint16 ("S"), and binary ("z")
    std::vector<ArrowSchema> children(3);
    const char* names[3] = {"i8", "u16", "bin"};
    const char* fmts[3] = {"c", "S", "z"};
    ArrowSchema* child_ptrs[3];
    for (int i = 0; i < 3; ++i) {
        children[i] = ArrowSchema{
            fmts[i], names[i], nullptr, 0, 0, nullptr, nullptr, dummy_release_schema, nullptr
        };
        child_ptrs[i] = &children[i];
    }
    ArrowSchema root_s{"+s", "root", nullptr, 0, 3, child_ptrs, nullptr, dummy_release_schema, nullptr};

    int8_t i8_data[4] = {1, 2, 3, 4};
    uint16_t u16_data[4] = {10, 20, 30, 40};
    int32_t bin_offsets[5] = {0, 1, 2, 3, 3};
    const char bin_bytes[] = "abc";

    const void* b0[2] = {nullptr, i8_data};
    const void* b1[2] = {nullptr, u16_data};
    const void* b2[3] = {nullptr, bin_offsets, bin_bytes};
    ArrowArray arr_children[3] = {
        {4, 0, 0, 2, 0, b0, nullptr, nullptr, dummy_release_array, nullptr},
        {4, 0, 0, 2, 0, b1, nullptr, nullptr, dummy_release_array, nullptr},
        {4, 0, 0, 3, 0, b2, nullptr, nullptr, dummy_release_array, nullptr},
    };
    ArrowArray* arr_ptrs[3] = {&arr_children[0], &arr_children[1], &arr_children[2]};
    const void* root_buf[1] = {nullptr};
    ArrowArray root_a{4, 0, 0, 1, 3, root_buf, arr_ptrs, nullptr, dummy_release_array, nullptr};

    zedda::ArrowProfiler profiler("types.arrow", 4, false);
    profiler.consume_batch(reinterpret_cast<uintptr_t>(&root_s), reinterpret_cast<uintptr_t>(&root_a));
    auto res = profiler.finalize();

    require_ap(res.columns[2].type_str == "str", "Expected binary column type_str == str");
    require_ap(res.columns[2].unique_exact == 4, "Expected binary column unique_exact == 4");
    require_ap(res.correlations.size() == 1, "Expected 1 correlation pair between i8 and u16");
    require_ap(res.correlations[0].col_a == "i8", "Expected col_a == i8");
    require_ap(res.correlations[0].col_b == "u16", "Expected col_b == u16");

    printf("PASS\n");
}

static void test_dictionary_categorical_and_datetime_and_sampled_nulls() {
    printf("  test_dictionary_categorical_and_datetime_and_sampled_nulls ... ");

    // Build dictionary string schema ("i" indices -> "u" dictionary values) + timestamp ("tsn:UTC") + nullable int
    ArrowSchema dict_val_schema{"u", nullptr, nullptr, 0, 0, nullptr, nullptr, dummy_release_schema, nullptr};
    ArrowSchema col_cat{"i", "cat", nullptr, 0, 0, nullptr, &dict_val_schema, dummy_release_schema, nullptr};
    ArrowSchema col_dt{"tsn:UTC", "dt", nullptr, 0, 0, nullptr, nullptr, dummy_release_schema, nullptr};
    ArrowSchema col_num{"l", "val", nullptr, 0, 0, nullptr, nullptr, dummy_release_schema, nullptr};
    ArrowSchema* child_ptrs[3] = {&col_cat, &col_dt, &col_num};
    ArrowSchema root_s{"+s", "root", nullptr, 0, 3, child_ptrs, nullptr, dummy_release_schema, nullptr};

    // Dictionary values: ["red", "green", "blue"]
    int32_t dict_offsets[4] = {0, 3, 8, 12};
    const char dict_bytes[] = "redgreenblue";
    const void* dict_bufs[3] = {nullptr, dict_offsets, dict_bytes};
    ArrowArray dict_arr{3, 0, 0, 3, 0, dict_bufs, nullptr, nullptr, dummy_release_array, nullptr};

    // 4 sampled rows out of 100 total_rows; col_num has 2 nulls (50% in sample)
    int32_t cat_idx[4] = {0, 1, 2, 0};
    int64_t dt_vals[4] = {1704067200000000000LL, 1704153600000000000LL, 1704240000000000000LL, 1704067200000000000LL};
    uint8_t num_valid[1] = {0x03}; // rows 0,1 valid; rows 2,3 null
    int64_t num_vals[4] = {10, 20, 0, 0};

    const void* c0_bufs[2] = {nullptr, cat_idx};
    const void* c1_bufs[2] = {nullptr, dt_vals};
    const void* c2_bufs[2] = {num_valid, num_vals};
    ArrowArray arr_children[3] = {
        {4, 0, 0, 2, 0, c0_bufs, nullptr, &dict_arr, dummy_release_array, nullptr},
        {4, 0, 0, 2, 0, c1_bufs, nullptr, nullptr, dummy_release_array, nullptr},
        {4, 2, 0, 2, 0, c2_bufs, nullptr, nullptr, dummy_release_array, nullptr},
    };
    ArrowArray* arr_ptrs[3] = {&arr_children[0], &arr_children[1], &arr_children[2]};
    const void* root_buf[1] = {nullptr};
    ArrowArray root_a{4, 0, 0, 1, 3, root_buf, arr_ptrs, nullptr, dummy_release_array, nullptr};

    zedda::ArrowProfiler profiler("sampled.parquet", 100, false);
    profiler.consume_batch(reinterpret_cast<uintptr_t>(&root_s), reinterpret_cast<uintptr_t>(&root_a));
    auto res = profiler.finalize();

    // Dictionary categorical resolves to string, not int
    require_ap(res.columns[0].type_str == "str", "Expected dict col type_str == str");
    require_ap(res.columns[0].unique_exact == 3, "Expected dict col unique_exact == 3");
    require_ap(res.columns[0].min_str_len == 3 && res.columns[0].max_str_len == 5, "Expected dict col str lens");

    // DATETIME resolves distinct timestamps (not 0) and doesn't leak INT64_MAX min_str_len
    require_ap(res.columns[1].type_str == "datetime", "Expected datetime type_str");
    require_ap(res.columns[1].unique_exact == 3, "Expected datetime unique_exact == 3");
    require_ap(res.columns[1].min_str_len == 0, "Expected datetime min_str_len == 0 (not INT64_MAX)");

    // Sampled overall_null_pct divides over examined cells (2 / (4 * 3) = 16.67%), not total_rows (100 * 3)
    require_ap(res.is_sampled, "Expected is_sampled == true");
    require_ap(res.overall_null_pct > 15.0 && res.overall_null_pct < 18.0,
               "Expected overall_null_pct over examined sample rows (~16.67%)");

    printf("PASS\n");
}

void test_part2_modern_types_offsets_and_compact_corr() {
    printf("  test_part2_modern_types_offsets_and_compact_corr... ");
    // Build schema: sv (vu string_view), dec (d:10,2), dur (tDu), pad_str (u), int_a (l), int_b (l)
    // Slice offset = 1 on string_view (3 logical rows out of 4 backing items)
    ArrowSchema s_cols[6] = {
        {"vu", "sv", nullptr, 0, 0, nullptr, nullptr, dummy_release_schema, nullptr},
        {"d:10,2", "dec", nullptr, 0, 0, nullptr, nullptr, dummy_release_schema, nullptr},
        {"tDu", "dur", nullptr, 0, 0, nullptr, nullptr, dummy_release_schema, nullptr},
        {"u", "bad_var", nullptr, 0, 0, nullptr, nullptr, dummy_release_schema, nullptr},
        {"l", "int_a", nullptr, 0, 0, nullptr, nullptr, dummy_release_schema, nullptr},
        {"l", "int_b", nullptr, 0, 0, nullptr, nullptr, dummy_release_schema, nullptr},
    };
    ArrowSchema* s_ptrs[6] = {&s_cols[0], &s_cols[1], &s_cols[2], &s_cols[3], &s_cols[4], &s_cols[5]};
    ArrowSchema root_s{"+s", nullptr, nullptr, 0, 6, s_ptrs, nullptr, dummy_release_schema, nullptr};

    // sv backing items (4 items, batch sliced at offset=1 => "hi", "long_variadic_string!", "hi")
    struct View16 {
        int32_t size;
        uint8_t rest[12];
    };
    const char variadic[] = "long_variadic_string!";
    int64_t var_lens[1] = {static_cast<int64_t>(sizeof(variadic) - 1)};
    View16 sv_views[4]{};
    // item 0 (skipped by offset=1): inline "skip"
    sv_views[0].size = 4;
    memcpy(sv_views[0].rest, "skip", 4);
    // item 1: inline "hi"
    sv_views[1].size = 2;
    memcpy(sv_views[1].rest, "hi", 2);
    // item 2: out-of-line len=21, prefix "long", buf_idx=0, offset=0
    sv_views[2].size = 21;
    memcpy(sv_views[2].rest, "long", 4);
    int32_t b_idx = 0, b_off = 0;
    memcpy(sv_views[2].rest + 4, &b_idx, 4);
    memcpy(sv_views[2].rest + 8, &b_off, 4);
    // item 3: inline "hi"
    sv_views[3].size = 2;
    memcpy(sv_views[3].rest, "hi", 2);
    const void* sv_bufs[4] = {nullptr, sv_views, variadic, var_lens};

    // dec: 1234 (12.34), -5678 (-56.78), 1234 (12.34)
    uint8_t dec_bytes[48]{};
    auto set_i128 = [](uint8_t* dst, int64_t v) {
        uint64_t lo = static_cast<uint64_t>(v);
        int64_t hi = (v < 0) ? -1LL : 0LL;
        memcpy(dst, &lo, 8);
        memcpy(dst + 8, &hi, 8);
    };
    set_i128(dec_bytes, 1234);
    set_i128(dec_bytes + 16, -5678);
    set_i128(dec_bytes + 32, 1234);
    const void* dec_bufs[2] = {nullptr, dec_bytes};

    // dur (3 rows)
    int64_t dur_vals[3] = {1000, 2000, 1000};
    const void* dur_bufs[2] = {nullptr, dur_vals};

    // bad_var: malformed decreasing offset at row 1 (start=5, end=2 => treated cleanly as null!)
    int32_t bad_offs[4] = {0, 5, 2, 4};
    const char bad_bytes[] = "hello!!";
    const void* bad_bufs[3] = {nullptr, bad_offs, bad_bytes};

    // int_a, int_b perfectly correlated (r = 1.0)
    int64_t ia[3] = {1, 2, 3};
    int64_t ib[3] = {10, 20, 30};
    const void* ia_bufs[2] = {nullptr, ia};
    const void* ib_bufs[2] = {nullptr, ib};

    ArrowArray a_cols[6] = {
        {3, 0, 1, 4, 0, sv_bufs, nullptr, nullptr, dummy_release_array, nullptr},
        {3, 0, 0, 2, 0, dec_bufs, nullptr, nullptr, dummy_release_array, nullptr},
        {3, 0, 0, 2, 0, dur_bufs, nullptr, nullptr, dummy_release_array, nullptr},
        {3, 0, 0, 3, 0, bad_bufs, nullptr, nullptr, dummy_release_array, nullptr},
        {3, 0, 0, 2, 0, ia_bufs, nullptr, nullptr, dummy_release_array, nullptr},
        {3, 0, 0, 2, 0, ib_bufs, nullptr, nullptr, dummy_release_array, nullptr},
    };
    ArrowArray* a_ptrs[6] = {&a_cols[0], &a_cols[1], &a_cols[2], &a_cols[3], &a_cols[4], &a_cols[5]};
    const void* root_buf[1] = {nullptr};
    ArrowArray root_a{3, 0, 0, 1, 6, root_buf, a_ptrs, nullptr, dummy_release_array, nullptr};

    zedda::ArrowProfiler profiler("modern.arrow", 3, true);
    profiler.consume_batch(reinterpret_cast<uintptr_t>(&root_s), reinterpret_cast<uintptr_t>(&root_a));
    auto res = profiler.finalize();

    require_ap(res.columns[0].type_str == "str", "Expected vu type_str == str");
    require_ap(res.columns[0].unique_exact == 2, "Expected sliced vu unique_exact == 2 (hi, long...)");
    require_ap(res.columns[0].min_str_len == 2 && res.columns[0].max_str_len == 21, "Expected vu min/max lens");

    require_ap(res.columns[1].type_str == "float", "Expected decimal128 type_str == float");
    require_ap(res.columns[1].valid_count == 3, "Expected decimal128 valid_count == 3");
    require_ap(std::abs(res.columns[1].val_min - (-56.78)) < 1e-6 && std::abs(res.columns[1].val_max - 12.34) < 1e-6,
               "Expected exact decimal128 min/max");

    require_ap(res.columns[2].type_str == "datetime", "Expected duration type_str == datetime");
    require_ap(res.columns[2].unique_exact == 2, "Expected duration unique_exact == 2");

    require_ap(res.columns[3].null_count == 1 && res.columns[3].valid_count == 2,
               "Expected decreasing offset row handled safely as null");

    require_ap(!res.correlations.empty() && std::abs(res.correlations[0].r - 1.0) < 1e-9,
               "Expected int_a <-> int_b r == 1.0 under numeric-only pair_accs_");

    printf("PASS\n");
}

int main() {
    printf("test_arrow_profiler:\n");
    test_column_count_mismatch_throws();
    test_mismatched_schema_and_array_throws();
    test_basic_profiling_works();
    test_null_pointer_throws();
    test_genuine_null_remains_null();
    test_multiple_same_schema_batches();
    test_unsupported_format_is_reported();
    test_large_integer_identity_is_exact();
    test_integer_cardinality_cap_and_memory_bounded();
    test_wide_correlate_flag();
    test_small_int_correlations_and_binary();
    test_dictionary_categorical_and_datetime_and_sampled_nulls();
    test_part2_modern_types_offsets_and_compact_corr();
    printf("All arrow_profiler tests passed.\n");
    return 0;
}
