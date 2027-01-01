// Streaming equivalent of public/movie.js. Keep offsets 64-bit even for a
// trailing moov. Never remux a movie just to change its display matrix.
#pragma once
#include <algorithm>
#include <array>
#include <cstdint>
#include <stdexcept>
#include <string>

namespace display {
using Bytes = std::array<uint8_t, 36>;
using Matrix = std::array<int32_t, 4>;
struct Patch { int64_t offset; Bytes data; int tracks; };
struct Box { int64_t body, end; };

inline void check(bool valid)
{
    if (!valid) throw std::runtime_error("MP4 结构、视频轨道或已有显示矩阵不支持安全修改");
}
inline uint32_t word(const uint8_t *p)
{
    return uint32_t(p[0]) << 24 | uint32_t(p[1]) << 16 | uint32_t(p[2]) << 8 | p[3];
}

// read(offset, data, size) must read exactly size bytes or throw.
template<class Read>
Patch make(Read read, int64_t size, int op)
{
    int budget = 100000;
    auto each = [&](Box parent, auto handle) {
        for (int64_t pos = parent.body; pos < parent.end;) {
            uint8_t data[16];
            check(--budget >= 0 && parent.end - pos >= 8);
            read(pos, data, 8);
            uint64_t length = word(data);
            int header = 8;
            if (length == 1) {
                check(parent.end - pos >= 16);
                read(pos + 8, data + 8, 8);
                header = 16;
                length = (uint64_t(word(data + 8)) << 32) | word(data + 12);
            } else if (length == 0) length = parent.end - pos;
            check(length >= uint64_t(header) && length <= uint64_t(parent.end - pos));
            const std::string type(reinterpret_cast<char *>(data + 4), 4);
            check(type != "moof" && type != "mvex");
            handle(type, Box{pos + header, pos + int64_t(length)});
            pos += int64_t(length);
        }
    };
    auto one = [&](Box parent, const char *name) {
        Box found{};
        each(parent, [&](const std::string &type, Box current) {
            if (type != name) return;
            check(found.end == 0);
            found = current;
        });
        check(found.end != 0);
        return found;
    };
    auto matrixOffset = [&](Box box, int v0, int required) {
        uint8_t version;
        check(box.end > box.body);
        read(box.body, &version, 1);
        int skip = v0 + (version ? 12 : 0);
        check(version <= 1 && box.end - box.body >= skip + required);
        return box.body + skip;
    };
    constexpr int unit = 65536;
    constexpr int scale = 1 << 30;
    constexpr Matrix operations[] = {{1, 0, 0, 1}, {0, 1, -1, 0}, {-1, 0, 0, -1},
                                     {0, -1, 1, 0}, {-1, 0, 0, 1}, {1, 0, 0, -1}};
    check(op >= 1 && op <= 5);
    auto moov = one({0, size}, "moov");
    uint8_t data[44];
    read(matrixOffset(one(moov, "mvhd"), 36, 36), data, 36);
    for (int j = 0; j < 9; j++)
        check(word(data + j * 4) == uint32_t(j == 8 ? scale : (j == 0 || j == 4) ? unit : 0));

    Patch patch{};
    each(moov, [&](const std::string &type, Box track) {
        if (type != "trak") return;
        ++patch.tracks;
        auto handler = one(one(track, "mdia"), "hdlr");
        check(handler.end - handler.body >= 12);
        read(handler.body + 8, data, 4);
        if (word(data) != 0x76696465) return;  // vide
        check(!patch.offset);
        patch.offset = matrixOffset(one(track, "tkhd"), 40, 44);
        read(patch.offset, data, 44);
        auto elem = [&](int j) {
            int32_t raw = static_cast<int32_t>(word(data + j * 4));
            check(raw == unit || raw == 0 || raw == -unit);
            return raw / unit;
        };
        int a = elem(0), b = elem(1), c = elem(3), d = elem(4);
        check(!word(data + 8) && !word(data + 20) && word(data + 32) == scale);
        check(a*a + b*b == 1 && c*c + d*d == 1 && a*c + b*d == 0);
        uint32_t width = word(data + 36), height = word(data + 40);
        check(width && height && width <= INT32_MAX && height <= INT32_MAX);
        auto shift = [&](int x, int y) { return x < 0 ? width : y < 0 ? height : 0u; };
        uint32_t tx = word(data + 24), ty = word(data + 28);
        bool anchored = tx || ty;
        check(!anchored || (tx == shift(a, c) && ty == shift(b, d)));
        const auto &m = operations[op];
        int u = a*m[0] + b*m[2], v = a*m[1] + b*m[3];
        int x = c*m[0] + d*m[2], y = c*m[1] + d*m[3];
        int32_t values[] = {u*unit, v*unit, 0, x*unit, y*unit, 0,
            int32_t(anchored ? shift(u, x) : 0), int32_t(anchored ? shift(v, y) : 0), scale};
        for (int j = 0; j < 36; j++)
            patch.data[j] = uint8_t(uint32_t(values[j/4]) >> (24 - 8 * (j % 4)));
    });
    check(patch.offset != 0);
    return patch;
}
} // namespace display
