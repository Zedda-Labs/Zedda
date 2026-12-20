#include "zedda/arrow_profiler.hpp"
#include <cstring>
#include <stdexcept>
#include <iostream>
#include <cmath>
#include <limits>
#include <algorithm>

namespace zedda {

namespace {

inline bool arrow_is_null(const uint8_t* validity_bitmap, int64_t index) noexcept {
    if (!validity_bitmap) return false;
    const uint64_t uidx = static_cast<uint64_t>(index);
    return (validity_bitmap[uidx >> 3] & (1u << (uidx & 7u))) == 0;
}

double float16_to_double(uint16_t h) {
    uint32_t sign = (h >> 15) & 0x1;
    uint32_t exp  = (h >> 10) & 0x1f;
    uint32_t frac =  h        & 0x3ff;
    float val;
    if (exp == 0) {
        if (frac == 0) {
            val = sign ? -0.0f : 0.0f;
        } else {
            exp = 1;
            while ((frac & 0x400) == 0) { frac <<= 1; exp--; }
            frac &= 0x3ff;
            uint32_t f32 = (sign << 31) | ((exp + 112) << 23) | (frac << 13);
            std::memcpy(&val, &f32, 4);
        }
    } else if (exp == 31) {
        uint32_t f32 = (sign << 31) | 0x7f800000 | (frac << 13);
        std::memcpy(&val, &f32, 4);
    } else {
        uint32_t f32 = (sign << 31) | ((exp + 112) << 23) | (frac << 13);
        std::memcpy(&val, &f32, 4);
    }
    return static_cast<double>(val);
}

template <typename IntT>
void consume_int_col(
    struct ArrowArray* child,
    const uint8_t* validity_bitmap,
    int64_t num_rows,
    const void* buf1,
    ColumnAccumulator& acc,
    HyperLogLog& hll)
{
    const IntT* data = reinterpret_cast<const IntT*>(buf1);
    if (data == nullptr || child->offset < 0 || num_rows <= 0) {
        for (int64_t i = 0; i < num_rows; ++i) acc.update_null();
        return;
    }
    const IntT* base = data + child->offset;
    if (!validity_bitmap) {
        for (int64_t i = 0; i < num_rows; ++i) {
            int64_t v = static_cast<int64_t>(base[i]);
            if (acc.update_int64_track(v)) {
                hll.add(static_cast<double>(v));
            }
        }
        return;
    }
    const int64_t off = child->offset;
    for (int64_t i = 0; i < num_rows; ++i) {
        int64_t idx = i + off;
        if (arrow_is_null(validity_bitmap, idx)) {
            acc.update_null();
        } else {
            int64_t v = static_cast<int64_t>(data[idx]);
            if (acc.update_int64_track(v)) {
                hll.add(static_cast<double>(v));
            }
        }
    }
}

template <typename OffsetT>
void consume_varlen_col(
    struct ArrowArray* child,
    const uint8_t* validity_bitmap,
    int64_t num_rows,
    ColumnAccumulator& acc,
    HyperLogLog& hll)
{
    const OffsetT* offsets = (child->buffers && child->n_buffers > 1 && child->buffers[1])
        ? reinterpret_cast<const OffsetT*>(child->buffers[1]) : nullptr;
    const char* str_data = (child->buffers && child->n_buffers > 2 && child->buffers[2])
        ? reinterpret_cast<const char*>(child->buffers[2]) : nullptr;
    if (offsets == nullptr || child->offset < 0 || num_rows <= 0) {
        for (int64_t i = 0; i < num_rows; ++i) acc.update_null();
        return;
    }
    static const uint64_t kEmptyStrHash = HyperLogLog::hash_string(std::string_view(""));
    const int64_t off = child->offset;

    auto consume_cell = [&](int64_t adj_i) {
        const OffsetT start = offsets[adj_i];
        const OffsetT end = offsets[adj_i + 1];
        if (start < 0 || end < start) {
            acc.update_null();
            return;
        }
        const OffsetT len = end - start;
        if (str_data != nullptr && len > 0) {
            std::string_view sv(str_data + start, static_cast<size_t>(len));
            const uint64_t h = HyperLogLog::hash_string(sv);
            if (acc.update_string_sv_hashed(sv, h)) {
                hll.add_hash(h);
            }
        } else if (len == 0) {
            if (acc.update_string_sv_hashed(std::string_view(""), kEmptyStrHash)) {
                hll.add_hash(kEmptyStrHash);
            }
        } else {
            acc.update_null();
        }
    };

    if (!validity_bitmap) {
        for (int64_t i = 0; i < num_rows; ++i) {
            consume_cell(i + off);
        }
        return;
    }

    for (int64_t i = 0; i < num_rows; ++i) {
        const int64_t adj_i = i + off;
        if (arrow_is_null(validity_bitmap, adj_i)) {
            acc.update_null();
        } else {
            consume_cell(adj_i);
        }
    }
}

void consume_string_view_col(
    struct ArrowArray* child,
    const uint8_t* validity_bitmap,
    int64_t num_rows,
    ColumnAccumulator& acc,
    HyperLogLog& hll)
{
    const uint8_t* views = (child->buffers && child->n_buffers > 1 && child->buffers[1])
        ? reinterpret_cast<const uint8_t*>(child->buffers[1]) : nullptr;
    if (views == nullptr || child->offset < 0 || num_rows <= 0) {
        for (int64_t i = 0; i < num_rows; ++i) acc.update_null();
        return;
    }
    const int64_t num_variadic = (child->n_buffers > 3) ? (child->n_buffers - 3) : 0;
    const int64_t* var_lengths = (child->n_buffers > 2 && child->buffers[child->n_buffers - 1])
        ? reinterpret_cast<const int64_t*>(child->buffers[child->n_buffers - 1]) : nullptr;
    static const uint64_t kEmptyStrHash = HyperLogLog::hash_string(std::string_view(""));
    const int64_t off = child->offset;

    for (int64_t i = 0; i < num_rows; ++i) {
        const int64_t adj_i = i + off;
        if (arrow_is_null(validity_bitmap, adj_i)) {
            acc.update_null();
            continue;
        }
        const uint8_t* v = views + static_cast<size_t>(adj_i) * 16;
        int32_t len = 0;
        std::memcpy(&len, v, 4);
        if (len < 0) {
            acc.update_null();
            continue;
        }
        if (len == 0) {
            if (acc.update_string_sv_hashed(std::string_view(""), kEmptyStrHash)) {
                hll.add_hash(kEmptyStrHash);
            }
            continue;
        }
        std::string_view sv;
        if (len <= 12) {
            sv = std::string_view(reinterpret_cast<const char*>(v + 4), static_cast<size_t>(len));
        } else {
            int32_t buf_idx = -1;
            int32_t buf_off = -1;
            std::memcpy(&buf_idx, v + 8, 4);
            std::memcpy(&buf_off, v + 12, 4);
            if (buf_idx < 0 || static_cast<int64_t>(buf_idx) >= num_variadic || buf_off < 0) {
                acc.update_null();
                continue;
            }
            const void* vbuf = child->buffers[2 + buf_idx];
            if (vbuf == nullptr) {
                acc.update_null();
                continue;
            }
            if (var_lengths != nullptr) {
                int64_t end_off = static_cast<int64_t>(buf_off) + static_cast<int64_t>(len);
                if (end_off > var_lengths[buf_idx]) {
                    acc.update_null();
                    continue;
                }
            }
            sv = std::string_view(reinterpret_cast<const char*>(vbuf) + buf_off, static_cast<size_t>(len));
        }
        const uint64_t h = HyperLogLog::hash_string(sv);
        if (acc.update_string_sv_hashed(sv, h)) {
            hll.add_hash(h);
        }
    }
}

bool parse_decimal_format(std::string_view fmt, int& scale_out, int& bits_out) {
    if (fmt.size() < 5 || fmt.substr(0, 2) != "d:") return false;
    std::string_view rest = fmt.substr(2);
    size_t c1 = rest.find(',');
    if (c1 == std::string_view::npos) return false;
    std::string_view after_prec = rest.substr(c1 + 1);
    size_t c2 = after_prec.find(',');
    std::string_view scale_sv = (c2 == std::string_view::npos) ? after_prec : after_prec.substr(0, c2);
    int64_t scale_val = 0;
    bool neg = false;
    size_t idx = 0;
    if (idx < scale_sv.size() && scale_sv[idx] == '-') {
        neg = true;
        ++idx;
    }
    if (idx >= scale_sv.size()) return false;
    for (; idx < scale_sv.size(); ++idx) {
        char ch = scale_sv[idx];
        if (ch < '0' || ch > '9') return false;
        scale_val = scale_val * 10 + (ch - '0');
    }
    scale_out = static_cast<int>(neg ? -scale_val : scale_val);
    bits_out = 128;
    if (c2 != std::string_view::npos) {
        std::string_view bw = after_prec.substr(c2 + 1);
        if (bw == "256") bits_out = 256;
    }
    return true;
}

inline double decode_decimal_bytes(const uint8_t* ptr, int bits, double scale_mul) {
    if (bits == 256) {
        uint64_t limbs[4];
        std::memcpy(limbs, ptr, 32);
        const bool is_neg = (static_cast<int64_t>(limbs[3]) < 0);
        uint64_t mag[4];
        if (is_neg) {
            uint64_t carry = 1;
            for (int k = 0; k < 4; ++k) {
                uint64_t inv = ~limbs[k] + carry;
                carry = (inv < carry) ? 1 : 0;
                mag[k] = inv;
            }
        } else {
            for (int k = 0; k < 4; ++k) mag[k] = limbs[k];
        }
        double val = static_cast<double>(mag[0])
            + std::ldexp(static_cast<double>(mag[1]), 64)
            + std::ldexp(static_cast<double>(mag[2]), 128)
            + std::ldexp(static_cast<double>(mag[3]), 192);
        if (is_neg) val = -val;
        return val * scale_mul;
    }
    uint64_t lo = 0;
    int64_t hi = 0;
    std::memcpy(&lo, ptr, 8);
    std::memcpy(&hi, ptr + 8, 8);
    const bool is_neg = (hi < 0);
    uint64_t abs_lo = lo;
    uint64_t abs_hi = static_cast<uint64_t>(hi);
    if (is_neg) {
        abs_lo = ~lo + 1;
        abs_hi = ~static_cast<uint64_t>(hi) + (abs_lo == 0 ? 1ULL : 0ULL);
    }
    double val = static_cast<double>(abs_lo) + std::ldexp(static_cast<double>(abs_hi), 64);
    if (is_neg) val = -val;
    return val * scale_mul;
}

template <typename FloatT>
void consume_float_col(
    struct ArrowArray* child,
    const uint8_t* validity_bitmap,
    int64_t num_rows,
    const void* buf1,
    ColumnAccumulator& acc,
    HyperLogLog& hll)
{
    const FloatT* data = reinterpret_cast<const FloatT*>(buf1);
    if (data == nullptr || child->offset < 0 || num_rows <= 0) {
        for (int64_t i = 0; i < num_rows; ++i) acc.update_null();
        return;
    }
    const FloatT* base = data + child->offset;
    if (!validity_bitmap) {
        for (int64_t i = 0; i < num_rows; ++i) {
            double val = static_cast<double>(base[i]);
            if (acc.update_track(val)) hll.add(val);
        }
        return;
    }
    const int64_t off = child->offset;
    for (int64_t i = 0; i < num_rows; ++i) {
        int64_t idx = i + off;
        if (arrow_is_null(validity_bitmap, idx)) {
            acc.update_null();
        } else {
            double val = static_cast<double>(data[idx]);
            if (acc.update_track(val)) hll.add(val);
        }
    }
}

enum class ArrowNumFormat { I8, U8, I16, U16, I32, U32, I64, U64, F16, F32, F64, NONE };

ArrowNumFormat get_num_format(std::string_view fmt) {
    if (fmt == "c") return ArrowNumFormat::I8;
    if (fmt == "C") return ArrowNumFormat::U8;
    if (fmt == "s") return ArrowNumFormat::I16;
    if (fmt == "S") return ArrowNumFormat::U16;
    if (fmt == "i") return ArrowNumFormat::I32;
    if (fmt == "I") return ArrowNumFormat::U32;
    if (fmt == "l") return ArrowNumFormat::I64;
    if (fmt == "L") return ArrowNumFormat::U64;
    if (fmt == "e") return ArrowNumFormat::F16;
    if (fmt == "f") return ArrowNumFormat::F32;
    if (fmt == "g") return ArrowNumFormat::F64;
    return ArrowNumFormat::NONE;
}

double read_arrow_numeric(ArrowNumFormat nf, const void* raw, int64_t idx) {
    switch (nf) {
        case ArrowNumFormat::I8:  return static_cast<double>(reinterpret_cast<const int8_t*>(raw)[idx]);
        case ArrowNumFormat::U8:  return static_cast<double>(reinterpret_cast<const uint8_t*>(raw)[idx]);
        case ArrowNumFormat::I16: return static_cast<double>(reinterpret_cast<const int16_t*>(raw)[idx]);
        case ArrowNumFormat::U16: return static_cast<double>(reinterpret_cast<const uint16_t*>(raw)[idx]);
        case ArrowNumFormat::I32: return static_cast<double>(reinterpret_cast<const int32_t*>(raw)[idx]);
        case ArrowNumFormat::U32: return static_cast<double>(reinterpret_cast<const uint32_t*>(raw)[idx]);
        case ArrowNumFormat::I64: return static_cast<double>(reinterpret_cast<const int64_t*>(raw)[idx]);
        case ArrowNumFormat::U64: return static_cast<double>(reinterpret_cast<const uint64_t*>(raw)[idx]);
        case ArrowNumFormat::F16: return float16_to_double(reinterpret_cast<const uint16_t*>(raw)[idx]);
        case ArrowNumFormat::F32: return static_cast<double>(reinterpret_cast<const float*>(raw)[idx]);
        case ArrowNumFormat::F64: return reinterpret_cast<const double*>(raw)[idx];
        case ArrowNumFormat::NONE: return 0.0;
    }
    return 0.0;
}

ColumnType classify_arrow_format(std::string_view fmt) {
    if (fmt == "c" || fmt == "C" || fmt == "s" || fmt == "S" ||
        fmt == "i" || fmt == "I" || fmt == "l" || fmt == "L") {
        return ColumnType::INTEGER;
    }
    if (fmt == "e" || fmt == "f" || fmt == "g" ||
        (fmt.length() >= 5 && fmt.substr(0, 2) == "d:")) {
        return ColumnType::FLOAT;
    }
    if (fmt == "b") {
        return ColumnType::BOOLEAN;
    }
    if (fmt == "u" || fmt == "U" || fmt == "z" || fmt == "Z" ||
        fmt == "vu" || fmt == "vz") {
        return ColumnType::STRING;
    }
    if (fmt.length() >= 2 &&
        (fmt.substr(0, 2) == "td" || fmt.substr(0, 2) == "tt" ||
         fmt.substr(0, 2) == "ts" || fmt.substr(0, 2) == "tD" ||
         fmt.substr(0, 2) == "ti")) {
        return ColumnType::DATETIME;
    }
    return ColumnType::UNKNOWN;
}

template <typename IntT>
bool read_signed_dict_index(const void* raw, int64_t idx, int64_t& out_idx) {
    out_idx = static_cast<int64_t>(reinterpret_cast<const IntT*>(raw)[idx]);
    return out_idx >= 0;
}

template <typename UIntT>
bool read_unsigned_dict_index(const void* raw, int64_t idx, int64_t& out_idx) {
    uint64_t v = static_cast<uint64_t>(reinterpret_cast<const UIntT*>(raw)[idx]);
    if (v > static_cast<uint64_t>(std::numeric_limits<int64_t>::max())) return false;
    out_idx = static_cast<int64_t>(v);
    return true;
}

bool extract_dict_index(ArrowNumFormat nf, const void* raw, int64_t idx, int64_t& out_idx) {
    switch (nf) {
        case ArrowNumFormat::I8:  return read_signed_dict_index<int8_t>(raw, idx, out_idx);
        case ArrowNumFormat::U8:  return read_unsigned_dict_index<uint8_t>(raw, idx, out_idx);
        case ArrowNumFormat::I16: return read_signed_dict_index<int16_t>(raw, idx, out_idx);
        case ArrowNumFormat::U16: return read_unsigned_dict_index<uint16_t>(raw, idx, out_idx);
        case ArrowNumFormat::I32: return read_signed_dict_index<int32_t>(raw, idx, out_idx);
        case ArrowNumFormat::U32: return read_unsigned_dict_index<uint32_t>(raw, idx, out_idx);
        case ArrowNumFormat::I64: return read_signed_dict_index<int64_t>(raw, idx, out_idx);
        case ArrowNumFormat::U64: return read_unsigned_dict_index<uint64_t>(raw, idx, out_idx);
        default: return false;
    }
}

template <typename OffsetT>
void consume_dict_varlen(
    struct ArrowArray* child,
    struct ArrowArray* dict_arr,
    ArrowNumFormat index_nf,
    const uint8_t* validity_bitmap,
    int64_t num_rows,
    ColumnAccumulator& acc,
    HyperLogLog& hll)
{
    const void* idx_raw = (child->n_buffers > 1 && child->buffers) ? child->buffers[1] : nullptr;
    const OffsetT* offsets = (dict_arr && dict_arr->n_buffers > 1 && dict_arr->buffers)
        ? reinterpret_cast<const OffsetT*>(dict_arr->buffers[1]) : nullptr;
    const char* str_data = (dict_arr && dict_arr->n_buffers > 2 && dict_arr->buffers)
        ? reinterpret_cast<const char*>(dict_arr->buffers[2]) : nullptr;
    const uint8_t* dict_valid = (dict_arr && dict_arr->n_buffers > 0 && dict_arr->buffers)
        ? reinterpret_cast<const uint8_t*>(dict_arr->buffers[0]) : nullptr;

    if (!idx_raw || !offsets || dict_arr->length <= 0 || child->offset < 0 || dict_arr->offset < 0 || num_rows <= 0) {
        for (int64_t i = 0; i < num_rows; ++i) acc.update_null();
        return;
    }

    static const uint64_t kEmptyStrHash = HyperLogLog::hash_string(std::string_view(""));
    const int64_t dict_len = dict_arr->length;
    const int64_t dict_off = dict_arr->offset;
    std::vector<std::string_view> dict_views(static_cast<size_t>(dict_len));
    std::vector<uint64_t> dict_hashes(static_cast<size_t>(dict_len), kEmptyStrHash);
    std::vector<uint8_t> dict_is_null(static_cast<size_t>(dict_len), 0);

    for (int64_t d = 0; d < dict_len; ++d) {
        const int64_t adj_d = d + dict_off;
        if (dict_valid && arrow_is_null(dict_valid, adj_d)) {
            dict_is_null[static_cast<size_t>(d)] = 1;
            continue;
        }
        const OffsetT start = offsets[adj_d];
        const OffsetT end = offsets[adj_d + 1];
        if (start < 0 || end < start) {
            dict_is_null[static_cast<size_t>(d)] = 1;
            continue;
        }
        const OffsetT len = end - start;
        if (str_data != nullptr && len > 0) {
            std::string_view sv(str_data + start, static_cast<size_t>(len));
            dict_views[static_cast<size_t>(d)] = sv;
            dict_hashes[static_cast<size_t>(d)] = HyperLogLog::hash_string(sv);
        } else if (len > 0) {
            dict_is_null[static_cast<size_t>(d)] = 1;
        }
    }

    const int64_t off = child->offset;
    for (int64_t i = 0; i < num_rows; ++i) {
        const int64_t adj_i = i + off;
        if (validity_bitmap && arrow_is_null(validity_bitmap, adj_i)) {
            acc.update_null();
            continue;
        }
        int64_t didx = -1;
        if (!extract_dict_index(index_nf, idx_raw, adj_i, didx) || didx < 0 || didx >= dict_len) {
            acc.update_null();
            continue;
        }
        const size_t ud = static_cast<size_t>(didx);
        if (dict_is_null[ud]) {
            acc.update_null();
        } else if (acc.update_string_sv_hashed(dict_views[ud], dict_hashes[ud])) {
            hll.add_hash(dict_hashes[ud]);
        }
    }
}

void consume_dict_col(
    struct ArrowArray* child,
    struct ArrowArray* dict_arr,
    ArrowNumFormat index_nf,
    ColumnType semantic_type,
    std::string_view val_fmt,
    const uint8_t* validity_bitmap,
    int64_t num_rows,
    ColumnAccumulator& acc,
    HyperLogLog& hll)
{
    if (!dict_arr || index_nf == ArrowNumFormat::NONE) {
        for (int64_t i = 0; i < num_rows; ++i) acc.update_null();
        return;
    }
    if (semantic_type == ColumnType::STRING && (val_fmt == "u" || val_fmt == "z")) {
        consume_dict_varlen<int32_t>(child, dict_arr, index_nf, validity_bitmap, num_rows, acc, hll);
        return;
    }
    if (semantic_type == ColumnType::STRING && (val_fmt == "U" || val_fmt == "Z")) {
        consume_dict_varlen<int64_t>(child, dict_arr, index_nf, validity_bitmap, num_rows, acc, hll);
        return;
    }

    const void* idx_raw = (child->n_buffers > 1 && child->buffers) ? child->buffers[1] : nullptr;
    const void* dict_buf1 = (dict_arr->n_buffers > 1 && dict_arr->buffers) ? dict_arr->buffers[1] : nullptr;
    const uint8_t* dict_valid = (dict_arr->n_buffers > 0 && dict_arr->buffers)
        ? reinterpret_cast<const uint8_t*>(dict_arr->buffers[0]) : nullptr;
    if (!idx_raw || !dict_buf1 || dict_arr->length <= 0) {
        for (int64_t i = 0; i < num_rows; ++i) acc.update_null();
        return;
    }

    const int64_t off = child->offset;
    const int64_t dict_len = dict_arr->length;
    const int64_t dict_off = dict_arr->offset;
    const ArrowNumFormat val_nf = get_num_format(val_fmt);

    for (int64_t i = 0; i < num_rows; ++i) {
        const int64_t adj_i = i + off;
        if (validity_bitmap && arrow_is_null(validity_bitmap, adj_i)) {
            acc.update_null();
            continue;
        }
        int64_t didx = -1;
        if (!extract_dict_index(index_nf, idx_raw, adj_i, didx) || didx < 0 || didx >= dict_len) {
            acc.update_null();
            continue;
        }
        const int64_t adj_d = didx + dict_off;
        if (dict_valid && arrow_is_null(dict_valid, adj_d)) {
            acc.update_null();
            continue;
        }
        if (semantic_type == ColumnType::INTEGER) {
            if (val_nf == ArrowNumFormat::U64) {
                uint64_t uv = reinterpret_cast<const uint64_t*>(dict_buf1)[adj_d];
                if (acc.update_uint64_track(uv)) hll.add(uv);
            } else {
                int64_t iv = 0;
                switch (val_nf) {
                    case ArrowNumFormat::I8:  iv = reinterpret_cast<const int8_t*>(dict_buf1)[adj_d]; break;
                    case ArrowNumFormat::U8:  iv = reinterpret_cast<const uint8_t*>(dict_buf1)[adj_d]; break;
                    case ArrowNumFormat::I16: iv = reinterpret_cast<const int16_t*>(dict_buf1)[adj_d]; break;
                    case ArrowNumFormat::U16: iv = reinterpret_cast<const uint16_t*>(dict_buf1)[adj_d]; break;
                    case ArrowNumFormat::I32: iv = reinterpret_cast<const int32_t*>(dict_buf1)[adj_d]; break;
                    case ArrowNumFormat::U32: iv = reinterpret_cast<const uint32_t*>(dict_buf1)[adj_d]; break;
                    case ArrowNumFormat::I64: iv = reinterpret_cast<const int64_t*>(dict_buf1)[adj_d]; break;
                    default: iv = 0; break;
                }
                if (acc.update_int64_track(iv)) hll.add(iv);
            }
        } else if (semantic_type == ColumnType::FLOAT) {
            double dv = read_arrow_numeric(val_nf, dict_buf1, adj_d);
            if (acc.update_track(dv)) hll.add(dv);
        } else if (semantic_type == ColumnType::BOOLEAN) {
            const uint8_t* bits = reinterpret_cast<const uint8_t*>(dict_buf1);
            uint64_t bit_i = static_cast<uint64_t>(adj_d);
            double bv = (bits[bit_i >> 3] & (1u << (bit_i & 7u))) ? 1.0 : 0.0;
            if (acc.update_track(bv)) hll.add(bv);
        } else if (semantic_type == ColumnType::DATETIME) {
            int64_t tv = (val_fmt == "tdD" || val_fmt == "tts" || val_fmt == "ttm")
                ? static_cast<int64_t>(reinterpret_cast<const int32_t*>(dict_buf1)[adj_d])
                : reinterpret_cast<const int64_t*>(dict_buf1)[adj_d];
            if (acc.update_int64_track(tv)) hll.add(tv);
        } else {
            acc.update_null();
        }
    }
}

} // namespace

ArrowProfiler::ArrowProfiler(const std::string& file_name, int64_t total_rows, bool correlate)
    : file_name_(file_name), total_rows_(total_rows), correlate_(correlate) {}
// FIX C-L5: Destructor declared as = default in header (no out-of-line definition needed).

bool ArrowProfiler::is_null(const uint8_t* validity_bitmap, int64_t index) {
    return arrow_is_null(validity_bitmap, index);
}

void ArrowProfiler::initialize_columns(struct ArrowSchema* schema) {
    int64_t num_cols = schema->n_children;
    accs_.resize(num_cols);
    hlls_.resize(num_cols);
    col_to_corr_idx_.assign(num_cols, -1);
    corr_col_indices_.clear();
    format_strings_.resize(num_cols);
    is_dictionary_.assign(num_cols, false);
    dict_value_formats_.resize(num_cols);
    unsupported_types_.resize(num_cols);

    int64_t numeric_cols = 0;
    for (int64_t i = 0; i < num_cols; ++i) {
        struct ArrowSchema* child = schema->children[i];
        accs_[i].name = child->name ? child->name : "";
        format_strings_[i] = child->format ? child->format : "";

        if (child->dictionary != nullptr && child->dictionary->format != nullptr) {
            is_dictionary_[i] = true;
            dict_value_formats_[i] = child->dictionary->format;
            ColumnType dict_type = classify_arrow_format(dict_value_formats_[i]);
            accs_[i].type = dict_type;
            if (dict_type == ColumnType::UNKNOWN) {
                unsupported_types_[i] = "dict<" + dict_value_formats_[i] + ">";
            }
            continue;
        }

        std::string_view fmt(format_strings_[i]);
        ColumnType col_type = classify_arrow_format(fmt);
        accs_[i].type = col_type;
        if (col_type == ColumnType::INTEGER || col_type == ColumnType::FLOAT) {
            if (get_num_format(fmt) != ArrowNumFormat::NONE) {
                col_to_corr_idx_[i] = static_cast<int64_t>(corr_col_indices_.size());
                corr_col_indices_.push_back(static_cast<size_t>(i));
            }
            ++numeric_cols;
        } else if (col_type == ColumnType::UNKNOWN) {
            unsupported_types_[i] = format_strings_[i];
        }
    }

    // Skip O(n^2) correlation matrix above MAX_CORR_NUMERIC_COLS numeric columns unless correlate=true.
    if (!skip_correlation_overridden_) {
        skip_correlation_ = !correlate_ && (numeric_cols > MAX_CORR_NUMERIC_COLS);
    }
    if (!skip_correlation_) {
        const size_t k_corr = corr_col_indices_.size();
        pair_accs_.resize(pair_count(k_corr));
        for (size_t a = 0; a < k_corr; ++a) {
            for (size_t b = a + 1; b < k_corr; ++b) {
                auto& pa = pair_accs_[pair_idx(a, b, k_corr)];
                pa.col_i = static_cast<int>(corr_col_indices_[a]);
                pa.col_j = static_cast<int>(corr_col_indices_[b]);
            }
        }
    }
    
    initialized_ = true;
}

void ArrowProfiler::consume_batch(uintptr_t schema_ptr, uintptr_t array_ptr) {
    if (finalized_) {
        throw std::runtime_error("[zedda] Cannot consume batch after profiler is finalized");
    }

    // SEC-C07: Validate Arrow pointers before dereferencing
    if (schema_ptr == 0 || array_ptr == 0) {
        throw std::runtime_error("[zedda] Null Arrow schema/array pointer passed to consume_batch");
    }

    struct ArrowSchema* schema = reinterpret_cast<struct ArrowSchema*>(schema_ptr);
    struct ArrowArray* array = reinterpret_cast<struct ArrowArray*>(array_ptr);

    // SEC-C07: Validate release callbacks (null release = already consumed or invalid)
    if (schema->release == nullptr) {
        throw std::runtime_error("[zedda] Arrow schema has null release callback — already consumed or invalid");
    }
    if (array->release == nullptr) {
        throw std::runtime_error("[zedda] Arrow array has null release callback — already consumed or invalid");
    }

    // RAII guard to ensure Arrow C Data interface release callbacks are invoked
    // exactly once after consumption, preventing PyArrow buffer memory leaks.
    struct ArrowReleaseGuard {
        struct ArrowSchema* sch;
        struct ArrowArray* arr;
        ~ArrowReleaseGuard() {
            if (arr && arr->release) {
                arr->release(arr);
            }
            if (sch && sch->release) {
                sch->release(sch);
            }
        }
    } release_guard{schema, array};

    // SEC-C07: Validate column count consistency
    if (!initialized_ && schema->n_children != array->n_children) {
        throw std::runtime_error(
            "[zedda] Arrow schema/array column count mismatch: schema=" +
            std::to_string(schema->n_children) + " array=" +
            std::to_string(array->n_children));
    }
    
    if (!initialized_) {
        initialize_columns(schema);
    }

    if (initialized_) {
        if (static_cast<size_t>(schema->n_children) != accs_.size() ||
            static_cast<size_t>(array->n_children) != accs_.size()) {

            throw std::runtime_error(
                "[zedda] Arrow batch column count mismatch: schema=" +
                std::to_string(schema->n_children) +
                " array=" +
                std::to_string(array->n_children) +
                " expected=" +
                std::to_string(accs_.size()));
        }

        // SEC-C07 / Task 2.7: Validate schema compatibility across batches
        for (int64_t i = 0; i < schema->n_children; ++i) {
            struct ArrowSchema* child = schema->children[i];
            std::string name = child->name ? child->name : "";
            std::string fmt = child->format ? child->format : "";
            if (name != accs_[i].name || fmt != format_strings_[i]) {
                throw std::runtime_error(
                    "[zedda] Arrow batch schema mismatch at column " + std::to_string(i) +
                    ": expected name='" + accs_[i].name + "', format='" + format_strings_[i] +
                    "'; got name='" + name + "', format='" + fmt + "'");
            }
        }
    }

    int64_t num_rows = array->length;
    if (num_rows < 0) {
        throw std::runtime_error("[zedda] Negative Arrow batch length");
    }
    rows_processed_ += num_rows;

    for (int64_t col = 0; col < array->n_children; ++col) {
        struct ArrowArray* child = array->children[col];
        if (child == nullptr || child->offset < 0) {
            for (int64_t i = 0; i < num_rows; ++i) accs_[col].update_null();
            continue;
        }
        ColumnType type = accs_[col].type;
        std::string_view fmt = format_strings_[col];

        const uint8_t* validity_bitmap = nullptr;
        if (child->n_buffers > 0 && child->buffers != nullptr && child->buffers[0] != nullptr) {
            validity_bitmap = reinterpret_cast<const uint8_t*>(child->buffers[0]);
        }

        if (child->null_count == num_rows) {
            for (int64_t i = 0; i < num_rows; ++i) accs_[col].update_null();
            continue;
        }

        // Dictionary-encoded arrays (e.g. Pandas/Polars Categorical) store index format on
        // child->format and dictionary payload on child->dictionary.
        if (is_dictionary_[col]) {
            consume_dict_col(
                child,
                child->dictionary,
                get_num_format(fmt),
                type,
                dict_value_formats_[col],
                validity_bitmap,
                num_rows,
                accs_[col],
                hlls_[col]
            );
            continue;
        }

        // We only parse types we care about natively, others become UNKNOWN/NULL equivalent.
        // FIX C-H5: Add explicit branches for int8/16/uint32/64 (c,C,s,S,I,L),
        // float16 (e), boolean (b), and datetime (t*).
        if (type == ColumnType::INTEGER) {
            const void* buf1 = (child->buffers && child->n_buffers > 1) ? child->buffers[1] : nullptr;
            if (fmt == "i")      consume_int_col<int32_t>(child, validity_bitmap, num_rows, buf1, accs_[col], hlls_[col]);
            else if (fmt == "l") consume_int_col<int64_t>(child, validity_bitmap, num_rows, buf1, accs_[col], hlls_[col]);
            else if (fmt == "c") consume_int_col<int8_t>(child, validity_bitmap, num_rows, buf1, accs_[col], hlls_[col]);
            else if (fmt == "C") consume_int_col<uint8_t>(child, validity_bitmap, num_rows, buf1, accs_[col], hlls_[col]);
            else if (fmt == "s") consume_int_col<int16_t>(child, validity_bitmap, num_rows, buf1, accs_[col], hlls_[col]);
            else if (fmt == "S") consume_int_col<uint16_t>(child, validity_bitmap, num_rows, buf1, accs_[col], hlls_[col]);
            else if (fmt == "I") consume_int_col<uint32_t>(child, validity_bitmap, num_rows, buf1, accs_[col], hlls_[col]);
            else if (fmt == "L") { // uint64
                const uint64_t* data = reinterpret_cast<const uint64_t*>(buf1);
                for (int64_t i = 0; i < num_rows; ++i) {
                    int64_t idx = i + child->offset;
                    if (is_null(validity_bitmap, idx) || data == nullptr) accs_[col].update_null();
                    else if (accs_[col].update_uint64_track(data[idx])) {
                        hlls_[col].add(static_cast<double>(data[idx]));
                    }
                }
            } else {
                for (int64_t i = 0; i < num_rows; ++i) accs_[col].update_null();
            }
        } else if (type == ColumnType::FLOAT) {
            const void* buf1 = (child->buffers && child->n_buffers > 1) ? child->buffers[1] : nullptr;
            if (fmt == "f") { // float32
                consume_float_col<float>(child, validity_bitmap, num_rows, buf1, accs_[col], hlls_[col]);
            } else if (fmt == "g") { // float64
                consume_float_col<double>(child, validity_bitmap, num_rows, buf1, accs_[col], hlls_[col]);
            } else if (fmt == "e") { // float16
                const uint16_t* data = reinterpret_cast<const uint16_t*>(buf1);
                for (int64_t i = 0; i < num_rows; ++i) {
                    if (is_null(validity_bitmap, i + child->offset) || data == nullptr) accs_[col].update_null();
                    else {
                        double val = float16_to_double(data[i + child->offset]);
                        if (accs_[col].update_track(val)) hlls_[col].add(val);
                    }
                }
            } else if (fmt.size() >= 5 && fmt.substr(0, 2) == "d:") {
                int dec_scale = 0;
                int dec_bits = 128;
                if (buf1 && parse_decimal_format(fmt, dec_scale, dec_bits) && child->offset >= 0) {
                    const uint8_t* data = reinterpret_cast<const uint8_t*>(buf1);
                    const double scale_mul = std::pow(10.0, -dec_scale);
                    const size_t stride = (dec_bits == 256) ? 32 : 16;
                    for (int64_t i = 0; i < num_rows; ++i) {
                        int64_t idx = i + child->offset;
                        if (is_null(validity_bitmap, idx)) {
                            accs_[col].update_null();
                        } else {
                            double val = decode_decimal_bytes(data + static_cast<size_t>(idx) * stride, dec_bits, scale_mul);
                            if (accs_[col].update_track(val)) hlls_[col].add(val);
                        }
                    }
                } else {
                    for (int64_t i = 0; i < num_rows; ++i) accs_[col].update_null();
                }
            } else {
                for (int64_t i = 0; i < num_rows; ++i) accs_[col].update_null();
            }
        } else if (type == ColumnType::BOOLEAN && fmt == "b") {
            // FIX C-H5: Handle boolean columns (was silently all-null).
            const uint8_t* data = (child->buffers && child->n_buffers > 1) ? reinterpret_cast<const uint8_t*>(child->buffers[1]) : nullptr;
            for (int64_t i = 0; i < num_rows; ++i) {
                if (is_null(validity_bitmap, i + child->offset) || data == nullptr) accs_[col].update_null();
                else {
                    uint64_t bit_i = static_cast<uint64_t>(i + child->offset);
                    double val = (data[bit_i >> 3] & (1u << (bit_i & 7u))) ? 1.0 : 0.0;
                    if (accs_[col].update_track(val)) hlls_[col].add(val);
                }
            }
        } else if (type == ColumnType::DATETIME) {
            const void* buf1 = (child->buffers && child->n_buffers > 1) ? child->buffers[1] : nullptr;
            if (fmt == "tdD" || fmt == "tts" || fmt == "ttm" || fmt == "tiM") {
                // 32-bit physical width
                const int32_t* data = reinterpret_cast<const int32_t*>(buf1);
                for (int64_t i = 0; i < num_rows; ++i) {
                    if (is_null(validity_bitmap, i + child->offset) || data == nullptr) accs_[col].update_null();
                    else {
                        int64_t val = static_cast<int64_t>(data[i + child->offset]);
                        if (accs_[col].update_int64_track(val)) hlls_[col].add(val);
                    }
                }
            } else if (fmt == "tin") {
                // 16-byte MonthDayNano interval
                const uint8_t* data = reinterpret_cast<const uint8_t*>(buf1);
                for (int64_t i = 0; i < num_rows; ++i) {
                    int64_t idx = i + child->offset;
                    if (is_null(validity_bitmap, idx) || data == nullptr) {
                        accs_[col].update_null();
                    } else {
                        uint64_t lo = 0, hi = 0;
                        const uint8_t* item = data + static_cast<size_t>(idx) * 16;
                        std::memcpy(&lo, item, 8);
                        std::memcpy(&hi, item + 8, 8);
                        int64_t folded = static_cast<int64_t>(lo ^ (hi * 0x9e3779b97f4a7c15ULL));
                        if (accs_[col].update_int64_track(folded)) hlls_[col].add(folded);
                    }
                }
            } else {
                // 64-bit physical width (tdm, ttu, ttn, ts..., tD..., tiD)
                const int64_t* data = reinterpret_cast<const int64_t*>(buf1);
                for (int64_t i = 0; i < num_rows; ++i) {
                    if (is_null(validity_bitmap, i + child->offset) || data == nullptr) accs_[col].update_null();
                    else {
                        int64_t val = data[i + child->offset];
                        if (accs_[col].update_int64_track(val)) hlls_[col].add(val);
                    }
                }
            }
        } else if (type == ColumnType::STRING && (fmt == "u" || fmt == "z")) {
            consume_varlen_col<int32_t>(child, validity_bitmap, num_rows, accs_[col], hlls_[col]);
        } else if (type == ColumnType::STRING && (fmt == "U" || fmt == "Z")) {
            consume_varlen_col<int64_t>(child, validity_bitmap, num_rows, accs_[col], hlls_[col]);
        } else if (type == ColumnType::STRING && (fmt == "vu" || fmt == "vz")) {
            consume_string_view_col(child, validity_bitmap, num_rows, accs_[col], hlls_[col]);
        } else {
            // Unhandled types — record as null and log a warning.
            // FIX C-L4: Only warn once per format string to prevent log spam
            // (was 1000× identical warnings for long batch streams).
            std::string fmt_key(fmt);
            if (warned_formats_.find(fmt_key) == warned_formats_.end()) {
                warned_formats_.insert(fmt_key);
                std::cerr << "[zedda warning] Column '" << (schema->children[col]->name ? schema->children[col]->name : "unknown")
                          << "' has unsupported Arrow format '" << fmt
                          << "' - falling back to all-null processing.\n";
            }
            for (int64_t i = 0; i < num_rows; ++i) accs_[col].update_null();
        }
    }

    // ── Update Pair Accumulators for Correlation (SEC-C01: skip if wide) ──
    if (!skip_correlation_ && num_rows > 0) {
        struct ActiveNumCol {
            size_t         col_idx;
            ArrowNumFormat nf;
            const uint8_t* valid;
            const void*    raw;
            int64_t        offset;
        };
        const size_t ncols = accs_.size();
        std::vector<ActiveNumCol> active_cols;
        active_cols.reserve(ncols);
        for (size_t i = 0; i < ncols; ++i) {
            if (is_dictionary_[i] || col_to_corr_idx_[i] < 0) continue;
            struct ArrowArray* child_i = array->children[i];
            if (!child_i || child_i->offset < 0 || child_i->null_count == num_rows) continue;
            ArrowNumFormat nf_i = get_num_format(format_strings_[i]);
            if (nf_i == ArrowNumFormat::NONE || !child_i->buffers || child_i->n_buffers < 2 || !child_i->buffers[1]) continue;
            const uint8_t* val_i = (child_i->n_buffers > 0 && child_i->buffers[0])
                ? reinterpret_cast<const uint8_t*>(child_i->buffers[0]) : nullptr;
            active_cols.push_back({i, nf_i, val_i, child_i->buffers[1], child_i->offset});
        }

        const size_t k = active_cols.size();
        const size_t k_corr = corr_col_indices_.size();
        if (k >= 2) {
            static constexpr int64_t CORR_SLICE = 256;
            const size_t slice_stride = static_cast<size_t>(std::min(num_rows, CORR_SLICE));
            std::vector<double> slice_vals(k * slice_stride);
            std::vector<uint8_t> slice_ok(k * slice_stride);
            std::vector<uint8_t> slice_has_bad(k);

            auto fill_typed_slice = [&](const ActiveNumCol& col, int64_t start, size_t n,
                                        double* dst, uint8_t* ok) -> bool {
                auto convert_int = [&](auto* typed_ptr) -> bool {
                    const auto* src = typed_ptr + col.offset + start;
                    if (!col.valid) {
                        for (size_t r = 0; r < n; ++r) {
                            dst[r] = static_cast<double>(src[r]);
                        }
                        return false;
                    }
                    bool bad = false;
                    const int64_t base_idx = col.offset + start;
                    for (size_t r = 0; r < n; ++r) {
                        if (arrow_is_null(col.valid, base_idx + static_cast<int64_t>(r))) {
                            ok[r] = 0;
                            bad = true;
                        } else {
                            ok[r] = 1;
                            dst[r] = static_cast<double>(src[r]);
                        }
                    }
                    return bad;
                };
                auto convert_float = [&](auto* typed_ptr) -> bool {
                    const auto* src = typed_ptr + col.offset + start;
                    bool bad = false;
                    if (!col.valid) {
                        for (size_t r = 0; r < n; ++r) {
                            double v = static_cast<double>(src[r]);
                            dst[r] = v;
                            if (std::isfinite(v)) {
                                ok[r] = 1;
                            } else {
                                ok[r] = 0;
                                bad = true;
                            }
                        }
                        return bad;
                    }
                    const int64_t base_idx = col.offset + start;
                    for (size_t r = 0; r < n; ++r) {
                        if (arrow_is_null(col.valid, base_idx + static_cast<int64_t>(r))) {
                            ok[r] = 0;
                            bad = true;
                        } else {
                            double v = static_cast<double>(src[r]);
                            dst[r] = v;
                            if (std::isfinite(v)) {
                                ok[r] = 1;
                            } else {
                                ok[r] = 0;
                                bad = true;
                            }
                        }
                    }
                    return bad;
                };

                switch (col.nf) {
                    case ArrowNumFormat::I8:  return convert_int(reinterpret_cast<const int8_t*>(col.raw));
                    case ArrowNumFormat::U8:  return convert_int(reinterpret_cast<const uint8_t*>(col.raw));
                    case ArrowNumFormat::I16: return convert_int(reinterpret_cast<const int16_t*>(col.raw));
                    case ArrowNumFormat::U16: return convert_int(reinterpret_cast<const uint16_t*>(col.raw));
                    case ArrowNumFormat::I32: return convert_int(reinterpret_cast<const int32_t*>(col.raw));
                    case ArrowNumFormat::U32: return convert_int(reinterpret_cast<const uint32_t*>(col.raw));
                    case ArrowNumFormat::I64: return convert_int(reinterpret_cast<const int64_t*>(col.raw));
                    case ArrowNumFormat::U64: return convert_int(reinterpret_cast<const uint64_t*>(col.raw));
                    case ArrowNumFormat::F32: return convert_float(reinterpret_cast<const float*>(col.raw));
                    case ArrowNumFormat::F64: return convert_float(reinterpret_cast<const double*>(col.raw));
                    case ArrowNumFormat::F16: {
                        const auto* src = reinterpret_cast<const uint16_t*>(col.raw) + col.offset + start;
                        const int64_t base_idx = col.offset + start;
                        bool bad = false;
                        for (size_t r = 0; r < n; ++r) {
                            if (arrow_is_null(col.valid, base_idx + static_cast<int64_t>(r))) {
                                ok[r] = 0;
                                bad = true;
                            } else {
                                double v = float16_to_double(src[r]);
                                dst[r] = v;
                                if (std::isfinite(v)) {
                                    ok[r] = 1;
                                } else {
                                    ok[r] = 0;
                                    bad = true;
                                }
                            }
                        }
                        return bad;
                    }
                    case ArrowNumFormat::NONE: return true;
                }
                return true;
            };

            for (int64_t start = 0; start < num_rows; start += CORR_SLICE) {
                const size_t n = static_cast<size_t>(std::min(CORR_SLICE, num_rows - start));
                for (size_t a = 0; a < k; ++a) {
                    slice_has_bad[a] = fill_typed_slice(
                        active_cols[a], start, n,
                        &slice_vals[a * slice_stride],
                        &slice_ok[a * slice_stride]
                    ) ? 1 : 0;
                }
                for (size_t a = 0; a < k; ++a) {
                    const double* va = &slice_vals[a * slice_stride];
                    const uint8_t* oka = &slice_ok[a * slice_stride];
                    const bool bad_a = (slice_has_bad[a] != 0);
                    const int64_t ci = col_to_corr_idx_[active_cols[a].col_idx];
                    for (size_t b = a + 1; b < k; ++b) {
                        const int64_t cj = col_to_corr_idx_[active_cols[b].col_idx];
                        const size_t lo_c = static_cast<size_t>(std::min(ci, cj));
                        const size_t hi_c = static_cast<size_t>(std::max(ci, cj));
                        auto& pa = pair_accs_[pair_idx(lo_c, hi_c, k_corr)];
                        const double* vb = &slice_vals[b * slice_stride];
                        if (!bad_a && !slice_has_bad[b]) {
                            pa.update_block_clean(va, vb, n);
                        } else if (!bad_a) {
                            const uint8_t* okb = &slice_ok[b * slice_stride];
                            for (size_t r = 0; r < n; ++r) {
                                if (okb[r]) pa.update(va[r], vb[r]);
                            }
                        } else if (!slice_has_bad[b]) {
                            for (size_t r = 0; r < n; ++r) {
                                if (oka[r]) pa.update(va[r], vb[r]);
                            }
                        } else {
                            const uint8_t* okb = &slice_ok[b * slice_stride];
                            for (size_t r = 0; r < n; ++r) {
                                if (oka[r] && okb[r]) pa.update(va[r], vb[r]);
                            }
                        }
                    }
                }
            }
        }
    } // end skip_correlation_ guard

    // NOTE: Do NOT call schema->release() or array->release() here.
    // PyArrow set those release callbacks and owns the memory.
    // Calling release() from C++ would cause a double-free / crash.
    // PyArrow frees the structs when the Python batch object is GC'd.
}

DatasetProfile ArrowProfiler::finalize() {
    if (finalized_) {
        return cached_profile_;
    }

    DatasetProfile profile;
    profile.file_name = file_name_;
    profile.file_path = file_name_;
    profile.num_rows = total_rows_;
    profile.num_cols = accs_.size();
    profile.scan_time_ms = 0;
    profile.is_sampled = (rows_processed_ > 0 && rows_processed_ < total_rows_);
    profile.correlation_skipped = skip_correlation_;

    int64_t total_null_cells = 0;
    for (size_t i = 0; i < accs_.size(); ++i) {
        accs_[i].finalize();
        
        ColumnProfile cp;
        cp.name = accs_[i].name;
        cp.type_str = column_type_str(accs_[i].type);
        cp.total_count = accs_[i].count;
        cp.null_count = accs_[i].null_count;
        cp.non_null_count = accs_[i].non_null_count();
        cp.null_pct = accs_[i].null_pct;
        cp.unique_approx = hlls_[i].count();
        cp.unique_pct = (accs_[i].valid_count > 0)
            ? (100.0 * cp.unique_approx / accs_[i].valid_count)
            : 0.0;
        
        // Add new canonical counters
        cp.valid_count = accs_[i].valid_count;
        cp.missing_count = accs_[i].null_count;
        cp.invalid_count = accs_[i].invalid_count;
        cp.parse_error_count = accs_[i].parse_error_count;
        if (!unsupported_types_[i].empty()) {
            cp.unsupported_types.push_back(unsupported_types_[i]);
        }
        
        if (accs_[i].type == ColumnType::INTEGER || accs_[i].type == ColumnType::FLOAT || accs_[i].type == ColumnType::BOOLEAN) {
            cp.mean = accs_[i].mean;
            cp.stddev = accs_[i].stddev;
            cp.variance = accs_[i].variance;
            cp.skewness = accs_[i].skewness;
            cp.kurtosis = accs_[i].kurtosis;
            if (cp.valid_count > 0) {
                cp.val_min = accs_[i].val_min;
                cp.val_max = accs_[i].val_max;
                cp.range = accs_[i].range();
                
                cp.is_pure_int64 = accs_[i].is_pure_int64;
                cp.exact_numeric_overflowed = accs_[i].exact_numeric_overflowed;
                if (accs_[i].is_pure_int64) {
                    cp.exact_int_min = accs_[i].exact_int_min;
                    cp.exact_int_max = accs_[i].exact_int_max;
                    cp.exact_int_sum = accs_[i].exact_int_sum;
                    cp.exact_int_sum_overflowed = accs_[i].exact_int_sum_overflowed;
                }
            }
        }
        
        if (accs_[i].type == ColumnType::STRING || accs_[i].type == ColumnType::DATETIME) {
            // Only populate string-length stats when string lengths were actually measured;
            // binary Arrow DATETIME tracks numeric timestamps and never touches min_str_len (INT64_MAX).
            if (cp.valid_count > 0 && accs_[i].min_str_len != std::numeric_limits<int64_t>::max()) {
                cp.min_str_len = accs_[i].min_str_len;
                cp.max_str_len = accs_[i].max_str_len;
                cp.mean_str_len = accs_[i].mean_str_len;
            }
        }
        
        cp.has_high_nulls = cp.null_pct > 20.0;

        // ── Histogram bins (numeric cols, from merged reservoir) ───
        if ((accs_[i].type == ColumnType::INTEGER || accs_[i].type == ColumnType::FLOAT)
            && !accs_[i].histogram_reservoir.empty()
            && cp.val_max > cp.val_min) {
            double range_v = cp.val_max - cp.val_min;
            std::array<int64_t, 16> bins = {};
            for (double v : accs_[i].histogram_reservoir) {
                int idx = static_cast<int>((v - cp.val_min) / range_v * 16);
                if (idx >= 16) idx = 15;
                if (idx < 0)  idx = 0;
                ++bins[idx];
            }
            cp.histogram_bins = bins;
        } else if ((accs_[i].type == ColumnType::INTEGER || accs_[i].type == ColumnType::FLOAT)
                   && cp.val_min == cp.val_max && cp.valid_count > 0) {
            cp.histogram_bins[0] = cp.valid_count;
        }

        // ── Distinct string / datetime values / top_values ────────────────
        if (accs_[i].type == ColumnType::STRING && !accs_[i].distinct_overflowed) {
            cp.unique_exact       = static_cast<int64_t>(accs_[i].distinct_values.size());
            cp.exact_unique_valid = true;
            cp.unique_approx      = cp.unique_exact;
            cp.unique_pct = (cp.valid_count > 0)
                ? 100.0 * static_cast<double>(cp.unique_exact) / cp.valid_count
                : 0.0;
            cp.top_values = extract_top_strings(accs_[i].distinct_values, 100);
        } else if (accs_[i].type == ColumnType::DATETIME && !accs_[i].exact_integer_overflowed) {
            cp.unique_exact       = static_cast<int64_t>(accs_[i].exact_int_values.size());
            cp.exact_unique_valid = true;
            cp.unique_approx      = cp.unique_exact;
            cp.unique_pct = (cp.valid_count > 0)
                ? 100.0 * static_cast<double>(cp.unique_exact) / cp.valid_count
                : 0.0;
        }

        // ── Exact numeric unique count ──────────────────────
        if (accs_[i].type == ColumnType::INTEGER) {
            if (!accs_[i].exact_integer_overflowed) {
                cp.unique_exact = static_cast<int64_t>(
                    accs_[i].exact_int_values.size() + accs_[i].exact_uint_values.size());
                cp.exact_unique_valid = true;
                cp.unique_approx      = cp.unique_exact;
                cp.unique_pct = (cp.valid_count > 0)
                    ? 100.0 * static_cast<double>(cp.unique_exact) / cp.valid_count
                    : 0.0;
                cp.top_values = extract_top_integers(accs_[i].exact_int_values, accs_[i].exact_uint_values, 100);
            }
        } else if (accs_[i].type == ColumnType::FLOAT) {
            if (!accs_[i].exact_numeric_overflowed) {
                cp.unique_exact       = static_cast<int64_t>(accs_[i].exact_numeric_values.size());
                cp.exact_unique_valid = true;
                cp.unique_approx      = cp.unique_exact;
                cp.unique_pct = (cp.valid_count > 0)
                    ? 100.0 * static_cast<double>(cp.unique_exact) / cp.valid_count
                    : 0.0;
                cp.top_values = extract_top_doubles(accs_[i].exact_numeric_values, 100);
            }
        }
        
        total_null_cells += cp.null_count;
        cp.is_constant = (cp.valid_count > 0) && (cp.unique_approx == 1);
        cp.is_high_cardinality = cp.unique_pct > 90.0;
        
        if (cp.type_str == "int" || cp.type_str == "float" || cp.type_str == "bool") {
            profile.num_numeric++;
        } else {
            profile.num_string++;
        }
        
        profile.columns.push_back(std::move(cp));
    }
    
    // Compute pearson correlations (SEC-C01: skip if wide)
    if (!skip_correlation_) {
        const size_t k_corr = corr_col_indices_.size();
        for (size_t a = 0; a < k_corr; ++a) {
            const size_t i = corr_col_indices_[a];
            for (size_t b = a + 1; b < k_corr; ++b) {
                const size_t j = corr_col_indices_[b];
                auto& pa = pair_accs_[pair_idx(a, b, k_corr)];
                double r = pa.pearson_r();
                // Correlation threshold 0.5 (Moderate Effect Size)
                // Justification: In EDA, we want to surface potential relationships 
                // for further investigation. According to Cohen's standard (1988), 
                // |r| >= 0.5 represents a "large" effect size in social sciences, 
                // and a "moderate" effect in hard sciences. This strikes a balance 
                // between missing weak signals and surfacing spurious noise.
                if (!std::isnan(r) && std::abs(r) >= 0.5) {
                    CorrelationResult cr;
                    cr.col_a = accs_[i].name;
                    cr.col_b = accs_[j].name;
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

    const int64_t denom_rows = (rows_processed_ > 0) ? rows_processed_ : profile.num_rows;
    const int64_t examined_cells = denom_rows * profile.num_cols;
    profile.total_cells = profile.num_rows * profile.num_cols;
    profile.total_null_cells = total_null_cells;
    profile.overall_null_pct = (examined_cells > 0)
        ? (100.0 * static_cast<double>(total_null_cells) / static_cast<double>(examined_cells))
        : 0.0;

    // FIX C-L18: Release the O(N²) pair_accs_ memory now that correlations
    // have been computed. Previously 64 MB stayed allocated until ~ArrowProfiler.
    pair_accs_.clear();
    pair_accs_.shrink_to_fit();
    col_to_corr_idx_.clear();
    corr_col_indices_.clear();

    finalized_ = true;
    cached_profile_ = profile;

    return profile;
}

} // namespace zedda
