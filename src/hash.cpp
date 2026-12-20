#include "hash.hpp"

#include <array>
#include <cmath>
#include <cstdint>

namespace emulib {

std::string md5_stream(std::istream &stream) {
    static const std::array<uint32_t, 64> k = [] {
        std::array<uint32_t, 64> out{};
        for (size_t i = 0; i < 64; ++i) {
            out[i] = static_cast<uint32_t>(std::floor(std::fabs(std::sin(static_cast<double>(i + 1))) * 4294967296.0));
        }
        return out;
    }();
    static constexpr int shifts[4][4] = {{7, 12, 17, 22}, {5, 9, 14, 20}, {4, 11, 16, 23}, {6, 10, 15, 21}};
    std::array<uint32_t, 4> h = {0x67452301, 0xefcdab89, 0x98badcfe, 0x10325476};
    const auto block = [&](const unsigned char *data) {
        std::array<uint32_t, 16> w{};
        for (size_t i = 0; i < 16; ++i) {
            w[i] = uint32_t(data[i * 4]) | uint32_t(data[i * 4 + 1]) << 8 |
                   uint32_t(data[i * 4 + 2]) << 16 | uint32_t(data[i * 4 + 3]) << 24;
        }
        auto [a, b, c, d] = h;
        for (uint32_t i = 0; i < 64; ++i) {
            uint32_t f = 0, g = 0;
            if (i < 16) f = (b & c) | (~b & d), g = i;
            else if (i < 32) f = (d & b) | (~d & c), g = (5 * i + 1) % 16;
            else if (i < 48) f = b ^ c ^ d, g = (3 * i + 5) % 16;
            else f = c ^ (b | ~d), g = (7 * i) % 16;
            const uint32_t sum = a + f + k[i] + w[g];
            const int shift = shifts[i / 16][i % 4];
            a = d;
            d = c;
            c = b;
            b += (sum << shift) | (sum >> (32 - shift));
        }
        h[0] += a, h[1] += b, h[2] += c, h[3] += d;
    };
    std::vector<unsigned char> buffer(1 << 20);
    uint64_t total = 0;
    while (true) {
        stream.read(reinterpret_cast<char *>(buffer.data()), static_cast<std::streamsize>(buffer.size()));
        const size_t held = static_cast<size_t>(stream.gcount());
        total += held;
        size_t at = 0;
        for (; at + 64 <= held; at += 64) block(buffer.data() + at);
        if (held == buffer.size()) continue;
        std::vector<unsigned char> tail(buffer.data() + at, buffer.data() + held);
        tail.push_back(0x80);
        while (tail.size() % 64 != 56) tail.push_back(0);
        for (int shift = 0; shift < 64; shift += 8) tail.push_back(static_cast<unsigned char>((total * 8) >> shift));
        for (size_t i = 0; i < tail.size(); i += 64) block(tail.data() + i);
        break;
    }
    std::ostringstream out;
    for (const uint32_t word : h) {
        for (int shift = 0; shift < 32; shift += 8) {
            out << std::hex << std::setw(2) << std::setfill('0') << ((word >> shift) & 0xff);
        }
    }
    return out.str();
}

std::string sha256_stream(std::istream &stream) {
    static constexpr std::array<uint32_t, 64> k = {
        0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
        0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
        0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
        0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
        0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
        0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
        0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
        0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2};
    std::array<uint32_t, 8> h = {0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a,
                                 0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19};
    const auto rotate = [](uint32_t value, int bits) { return (value >> bits) | (value << (32 - bits)); };
    const auto block = [&](const unsigned char *data) {
        std::array<uint32_t, 64> w{};
        for (size_t i = 0; i < 16; ++i) {
            w[i] = uint32_t(data[i * 4]) << 24 | uint32_t(data[i * 4 + 1]) << 16 |
                   uint32_t(data[i * 4 + 2]) << 8 | uint32_t(data[i * 4 + 3]);
        }
        for (size_t i = 16; i < 64; ++i) {
            const uint32_t a = rotate(w[i - 15], 7) ^ rotate(w[i - 15], 18) ^ (w[i - 15] >> 3);
            const uint32_t b = rotate(w[i - 2], 17) ^ rotate(w[i - 2], 19) ^ (w[i - 2] >> 10);
            w[i] = w[i - 16] + a + w[i - 7] + b;
        }
        auto v = h;
        for (size_t i = 0; i < 64; ++i) {
            const uint32_t s1 = rotate(v[4], 6) ^ rotate(v[4], 11) ^ rotate(v[4], 25);
            const uint32_t t1 = v[7] + s1 + ((v[4] & v[5]) ^ (~v[4] & v[6])) + k[i] + w[i];
            const uint32_t s0 = rotate(v[0], 2) ^ rotate(v[0], 13) ^ rotate(v[0], 22);
            const uint32_t t2 = s0 + ((v[0] & v[1]) ^ (v[0] & v[2]) ^ (v[1] & v[2]));
            v = {t1 + t2, v[0], v[1], v[2], v[3] + t1, v[4], v[5], v[6]};
        }
        for (size_t i = 0; i < 8; ++i) h[i] += v[i];
    };
    std::vector<unsigned char> buffer(1 << 20);
    uint64_t total = 0;
    size_t held = 0;
    while (true) {
        stream.read(reinterpret_cast<char *>(buffer.data()), static_cast<std::streamsize>(buffer.size()));
        held = static_cast<size_t>(stream.gcount());
        total += held;
        size_t at = 0;
        for (; at + 64 <= held; at += 64) block(buffer.data() + at);
        if (held < buffer.size()) {
            std::vector<unsigned char> tail(buffer.begin() + static_cast<std::ptrdiff_t>(at),
                                            buffer.begin() + static_cast<std::ptrdiff_t>(held));
            tail.push_back(0x80);
            while (tail.size() % 64 != 56) tail.push_back(0);
            for (int shift = 56; shift >= 0; shift -= 8) tail.push_back(static_cast<unsigned char>((total * 8) >> shift));
            for (size_t i = 0; i < tail.size(); i += 64) block(tail.data() + i);
            break;
        }
    }
    if (stream.bad()) return {};
    std::ostringstream out;
    for (const uint32_t word : h) out << std::hex << std::setw(8) << std::setfill('0') << word;
    return out.str();
}

std::string sha256_text(const std::string &text) {
    std::istringstream stream(text);
    return sha256_stream(stream);
}

std::string sha256_file(const fs::path &file) {
    std::ifstream stream(file, std::ios::binary);
    return stream ? sha256_stream(stream) : std::string();
}

}  // namespace emulib
