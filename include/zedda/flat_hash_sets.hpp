#pragma once

#include <algorithm>
#include <array>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <string>
#include <string_view>
#include <type_traits>
#include <utility>
#include <vector>

namespace zedda {

inline uint64_t hash_bits64(uint64_t x) noexcept {
    x ^= x >> 33;
    x *= 0xff51afd7ed558ccdULL;
    x ^= x >> 33;
    x *= 0xc4ceb9fe1a85ec53ULL;
    x ^= x >> 33;
    return x;
}

inline uint64_t hash_string_fnv_mix64(std::string_view s) noexcept {
    const uint8_t* p = reinterpret_cast<const uint8_t*>(s.data());
    size_t n = s.size();
    uint64_t h = 0x9e3779b97f4a7c15ULL ^ (static_cast<uint64_t>(n) * 0xbf58476d1ce4e5b9ULL);
    while (n >= 8) {
        uint64_t w = 0;
        std::memcpy(&w, p, 8);
        h = hash_bits64(h ^ w);
        p += 8;
        n -= 8;
    }
    if (n > 0) {
        uint64_t tail = 0;
        std::memcpy(&tail, p, n);
        h = hash_bits64(h ^ tail);
    }
    return hash_bits64(h ^ static_cast<uint64_t>(s.size()));
}

template <typename T>
struct FlatScalarTraits;

template <>
struct FlatScalarTraits<int64_t> {
    static inline int64_t canonical(int64_t v) noexcept { return v; }
    static inline bool equal(int64_t a, int64_t b) noexcept { return a == b; }
    static inline uint64_t hash(int64_t v) noexcept {
        return hash_bits64(static_cast<uint64_t>(v));
    }
};

template <>
struct FlatScalarTraits<uint64_t> {
    static inline uint64_t canonical(uint64_t v) noexcept { return v; }
    static inline bool equal(uint64_t a, uint64_t b) noexcept { return a == b; }
    static inline uint64_t hash(uint64_t v) noexcept { return hash_bits64(v); }
};

template <>
struct FlatScalarTraits<double> {
    static inline double canonical(double v) noexcept { return (v == 0.0) ? 0.0 : v; }
    static inline bool equal(double a, double b) noexcept {
        return a == b || (std::isnan(a) && std::isnan(b));
    }
    static inline uint64_t hash(double v) noexcept {
        v = canonical(v);
        uint64_t bits = 0;
        std::memcpy(&bits, &v, sizeof(double));
        return hash_bits64(bits);
    }
};

/// Contiguous, cache-friendly open-addressed set for numeric keys.
/// Avoids per-element heap allocations (uses inline small storage up to 16 keys,
/// then a dense items vector indexed by a flat power-of-two bucket table).
template <typename T>
class FlatScalarSet {
public:
    static constexpr size_t SMALL_CAP = 16;

    size_t size() const noexcept {
        return buckets_.empty() ? static_cast<size_t>(small_n_) : items_.size();
    }

    bool empty() const noexcept { return size() == 0; }

    void clear() noexcept {
        small_n_ = 0;
        std::vector<T>().swap(items_);
        std::vector<int32_t>().swap(buckets_);
    }

    const T* begin() const noexcept {
        return buckets_.empty() ? small_.data() : items_.data();
    }

    const T* end() const noexcept {
        return buckets_.empty() ? (small_.data() + small_n_)
                                : (items_.data() + items_.size());
    }

    size_t count(T raw_val) const noexcept {
        const T val = FlatScalarTraits<T>::canonical(raw_val);
        if (buckets_.empty()) {
            for (uint8_t i = 0; i < small_n_; ++i) {
                if (FlatScalarTraits<T>::equal(small_[i], val)) return 1;
            }
            return 0;
        }
        const uint64_t h = FlatScalarTraits<T>::hash(val);
        const size_t mask = buckets_.size() - 1;
        size_t b = static_cast<size_t>(h) & mask;
        while (true) {
            const int32_t idx = buckets_[b];
            if (idx < 0) return 0;
            if (FlatScalarTraits<T>::equal(items_[static_cast<size_t>(idx)], val)) {
                return 1;
            }
            b = (b + 1) & mask;
        }
    }

    bool insert(T raw_val) {
        const T val = FlatScalarTraits<T>::canonical(raw_val);
        if (buckets_.empty()) {
            for (uint8_t i = 0; i < small_n_; ++i) {
                if (FlatScalarTraits<T>::equal(small_[i], val)) return false;
            }
            if (small_n_ < SMALL_CAP) {
                small_[small_n_++] = val;
                return true;
            }
            promote_from_small();
        }

        const uint64_t h = FlatScalarTraits<T>::hash(val);
        const size_t mask = buckets_.size() - 1;
        size_t b = static_cast<size_t>(h) & mask;
        while (true) {
            const int32_t idx = buckets_[b];
            if (idx < 0) {
                if ((items_.size() + 1) * 10 > buckets_.size() * 7) {
                    rehash(buckets_.size() * 2);
                    const size_t new_mask = buckets_.size() - 1;
                    b = static_cast<size_t>(h) & new_mask;
                    while (buckets_[b] >= 0) {
                        b = (b + 1) & new_mask;
                    }
                }
                const int32_t slot = static_cast<int32_t>(items_.size());
                items_.push_back(val);
                buckets_[b] = slot;
                return true;
            }
            if (FlatScalarTraits<T>::equal(items_[static_cast<size_t>(idx)], val)) {
                return false;
            }
            b = (b + 1) & mask;
        }
    }

private:
    std::array<T, SMALL_CAP> small_{};
    uint8_t small_n_ = 0;
    std::vector<T> items_;
    std::vector<int32_t> buckets_;

    void promote_from_small() {
        items_.assign(small_.data(), small_.data() + small_n_);
        small_n_ = 0;
        rehash(64);
    }

    void rehash(size_t new_cap) {
        buckets_.assign(new_cap, -1);
        const size_t mask = new_cap - 1;
        for (size_t i = 0; i < items_.size(); ++i) {
            const uint64_t h = FlatScalarTraits<T>::hash(items_[i]);
            size_t b = static_cast<size_t>(h) & mask;
            while (buckets_[b] >= 0) {
                b = (b + 1) & mask;
            }
            buckets_[b] = static_cast<int32_t>(i);
        }
    }
};

/// Contiguous byte-arena flat string set supporting zero-allocation string_view lookup.
class FlatStringSet {
public:
    static constexpr size_t SMALL_CAP = 16;

    struct Entry {
        size_t off;
        size_t len;
        uint64_t hash;
    };

    struct const_iterator {
        const char* arena = nullptr;
        const Entry* ptr = nullptr;

        std::string_view operator*() const noexcept {
            return (ptr->len == 0) ? std::string_view{}
                                   : std::string_view(arena + ptr->off, ptr->len);
        }
        const_iterator& operator++() noexcept {
            ++ptr;
            return *this;
        }
        bool operator!=(const const_iterator& o) const noexcept { return ptr != o.ptr; }
        bool operator==(const const_iterator& o) const noexcept { return ptr == o.ptr; }
    };

    size_t size() const noexcept { return entries_.size(); }
    bool empty() const noexcept { return entries_.empty(); }

    void clear() noexcept {
        std::string().swap(arena_);
        std::vector<Entry>().swap(entries_);
        std::vector<int32_t>().swap(buckets_);
    }

    const_iterator begin() const noexcept { return {arena_.data(), entries_.data()}; }
    const_iterator end() const noexcept {
        return {arena_.data(), entries_.data() + entries_.size()};
    }

    size_t count(std::string_view sv) const noexcept {
        const uint64_t h = hash_string_fnv_mix64(sv);
        return contains_with_hash(sv, h) ? 1 : 0;
    }

    bool insert(std::string_view sv) {
        return insert_with_hash(sv, hash_string_fnv_mix64(sv));
    }

    bool emplace(std::string_view sv) { return insert(sv); }

    bool insert_with_hash(std::string_view sv, uint64_t h) {
        if (buckets_.empty()) {
            for (const Entry& e : entries_) {
                if (entry_matches(e, sv, h)) return false;
            }
            if (entries_.size() < SMALL_CAP) {
                append_entry(sv, h);
                return true;
            }
            rehash(64);
        }

        const size_t mask = buckets_.size() - 1;
        size_t b = static_cast<size_t>(h) & mask;
        while (true) {
            const int32_t idx = buckets_[b];
            if (idx < 0) {
                if ((entries_.size() + 1) * 10 > buckets_.size() * 7) {
                    rehash(buckets_.size() * 2);
                    const size_t new_mask = buckets_.size() - 1;
                    b = static_cast<size_t>(h) & new_mask;
                    while (buckets_[b] >= 0) {
                        b = (b + 1) & new_mask;
                    }
                }
                const int32_t slot = static_cast<int32_t>(entries_.size());
                append_entry(sv, h);
                buckets_[b] = slot;
                return true;
            }
            if (entry_matches(entries_[static_cast<size_t>(idx)], sv, h)) {
                return false;
            }
            b = (b + 1) & mask;
        }
    }

private:
    std::string arena_;
    std::vector<Entry> entries_;
    std::vector<int32_t> buckets_;

    inline bool entry_matches(const Entry& e, std::string_view sv, uint64_t h) const noexcept {
        return e.hash == h && e.len == sv.size()
            && (e.len == 0 || std::memcmp(arena_.data() + e.off, sv.data(), e.len) == 0);
    }

    bool contains_with_hash(std::string_view sv, uint64_t h) const noexcept {
        if (buckets_.empty()) {
            for (const Entry& e : entries_) {
                if (entry_matches(e, sv, h)) return true;
            }
            return false;
        }
        const size_t mask = buckets_.size() - 1;
        size_t b = static_cast<size_t>(h) & mask;
        while (true) {
            const int32_t idx = buckets_[b];
            if (idx < 0) return false;
            if (entry_matches(entries_[static_cast<size_t>(idx)], sv, h)) return true;
            b = (b + 1) & mask;
        }
    }

    inline void append_entry(std::string_view sv, uint64_t h) {
        const size_t off = arena_.size();
        if (!sv.empty()) {
            arena_.append(sv.data(), sv.size());
        }
        entries_.push_back(Entry{off, sv.size(), h});
    }

    void rehash(size_t new_cap) {
        buckets_.assign(new_cap, -1);
        const size_t mask = new_cap - 1;
        for (size_t i = 0; i < entries_.size(); ++i) {
            size_t b = static_cast<size_t>(entries_[i].hash) & mask;
            while (buckets_[b] >= 0) {
                b = (b + 1) & mask;
            }
            buckets_[b] = static_cast<int32_t>(i);
        }
    }
};

/// Maintain lexicographically smallest `cap` values without O(N log N) full sort.
inline std::vector<std::string> extract_top_strings(const FlatStringSet& set, size_t cap = 100) {
    std::vector<std::string> out;
    if (set.empty() || cap == 0) return out;
    if (set.size() <= cap) {
        out.reserve(set.size());
        for (std::string_view sv : set) {
            out.emplace_back(sv);
        }
        std::sort(out.begin(), out.end());
        return out;
    }

    std::vector<std::string_view> heap;
    heap.reserve(cap);
    for (std::string_view sv : set) {
        if (heap.size() < cap) {
            heap.push_back(sv);
            if (heap.size() == cap) {
                std::make_heap(heap.begin(), heap.end());
            }
        } else if (sv < heap.front()) {
            std::pop_heap(heap.begin(), heap.end());
            heap.back() = sv;
            std::push_heap(heap.begin(), heap.end());
        }
    }
    std::sort(heap.begin(), heap.end());
    out.reserve(heap.size());
    for (std::string_view sv : heap) {
        out.emplace_back(sv);
    }
    return out;
}

template <typename UIntOrInt>
inline std::string_view format_int_to_buf(UIntOrInt v, char* buf, size_t buf_len) noexcept {
    bool neg = false;
    uint64_t mag = 0;
    if constexpr (std::is_signed_v<UIntOrInt>) {
        if (v < 0) {
            neg = true;
            mag = 0ULL - static_cast<uint64_t>(v);
        } else {
            mag = static_cast<uint64_t>(v);
        }
    } else {
        mag = static_cast<uint64_t>(v);
    }
    size_t pos = buf_len;
    do {
        buf[--pos] = static_cast<char>('0' + (mag % 10));
        mag /= 10;
    } while (mag != 0);
    if (neg) {
        buf[--pos] = '-';
    }
    return std::string_view(buf + pos, buf_len - pos);
}

inline std::vector<std::string> extract_top_integers(
    const FlatScalarSet<int64_t>& int_set,
    const FlatScalarSet<uint64_t>& uint_set,
    size_t cap = 100)
{
    std::vector<std::string> out;
    const size_t total = int_set.size() + uint_set.size();
    if (total == 0 || cap == 0) return out;
    out.reserve(std::min(total, cap));

    char buf[32];
    auto push_sv = [&](std::string_view sv) {
        if (out.size() < cap) {
            out.emplace_back(sv);
            if (out.size() == cap && total > cap) {
                std::make_heap(out.begin(), out.end());
            }
        } else if (sv < std::string_view(out.front())) {
            std::pop_heap(out.begin(), out.end());
            out.back().assign(sv.data(), sv.size());
            std::push_heap(out.begin(), out.end());
        }
    };

    for (int64_t v : int_set) {
        push_sv(format_int_to_buf(v, buf, sizeof(buf)));
    }
    for (uint64_t v : uint_set) {
        push_sv(format_int_to_buf(v, buf, sizeof(buf)));
    }
    std::sort(out.begin(), out.end());
    return out;
}

inline std::vector<std::string> extract_top_doubles(
    const FlatScalarSet<double>& set,
    size_t cap = 100)
{
    std::vector<std::string> out;
    if (set.empty() || cap == 0) return out;
    out.reserve(std::min(set.size(), cap));

    const size_t total = set.size();
    char buf[512];
    for (double v : set) {
        if (v == 0.0) v = 0.0;  // avoid "-0"
        int n = std::snprintf(buf, sizeof(buf), "%.15g", v);
        std::string tmp;
        std::string_view sv;
        if (n > 0 && static_cast<size_t>(n) < sizeof(buf)) {
            for (int k = 0; k < n; ++k) {
                if (buf[k] == ',') buf[k] = '.';
            }
            sv = std::string_view(buf, static_cast<size_t>(n));
        } else {
            tmp = std::to_string(v);
            sv = tmp;
        }
        if (out.size() < cap) {
            out.emplace_back(sv);
            if (out.size() == cap && total > cap) {
                std::make_heap(out.begin(), out.end());
            }
        } else if (sv < std::string_view(out.front())) {
            std::pop_heap(out.begin(), out.end());
            out.back().assign(sv.data(), sv.size());
            std::push_heap(out.begin(), out.end());
        }
    }
    std::sort(out.begin(), out.end());
    return out;
}

} // namespace zedda
