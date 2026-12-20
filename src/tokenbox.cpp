#include "tokenbox.hpp"

#include "hash.hpp"

#include <array>
#include <cstdint>
#include <cstdio>

#if defined(_WIN32)
#  include <windows.h>
#else
#  include <unistd.h>
#endif
#if defined(__APPLE__)
#  include <time.h>
#  include <uuid/uuid.h>
extern "C" int gethostuuid(uuid_t id, const struct timespec *wait);
#endif

namespace emulib {

namespace {

uint8_t rotate(uint8_t value, int bits) { return static_cast<uint8_t>(value << bits | value >> (8 - bits)); }
uint8_t doubled(uint8_t value) { return static_cast<uint8_t>(value << 1 ^ (value & 0x80 ? 0x1b : 0)); }

// The substitution box, worked out rather than transcribed.
const std::array<uint8_t, 256> &sbox() {
    static const std::array<uint8_t, 256> box = [] {
        std::array<uint8_t, 256> exp{}, log{}, out{};
        uint8_t value = 1;
        for (int i = 0; i < 255; ++i) {
            exp[static_cast<size_t>(i)] = value;
            log[value] = static_cast<uint8_t>(i);
            value = static_cast<uint8_t>(value ^ doubled(value));
        }
        for (size_t i = 0; i < 256; ++i) {
            const uint8_t inverse = i == 0 ? 0 : exp[(255u - log[i]) % 255u];
            out[i] = static_cast<uint8_t>(inverse ^ rotate(inverse, 1) ^ rotate(inverse, 2) ^ rotate(inverse, 3) ^ rotate(inverse, 4) ^ 0x63);
        }
        return out;
    }();
    return box;
}

std::string from_hex(const std::string &hex) {
    std::string out;
    for (size_t i = 0; i + 1 < hex.size(); i += 2) out.push_back(static_cast<char>(std::stoi(hex.substr(i, 2), nullptr, 16)));
    return out;
}

std::string base64(const std::string &data) {
    static const char digits[] = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    std::string out;
    for (size_t i = 0; i < data.size(); i += 3) {
        uint32_t group = 0;
        for (size_t k = 0; k < 3; ++k) group = group << 8 | (i + k < data.size() ? static_cast<uint8_t>(data[i + k]) : 0u);
        for (size_t k = 0; k < 4; ++k) out.push_back(i + k > data.size() ? '=' : digits[group >> (18 - 6 * k) & 63]);
    }
    return out;
}

}  // namespace

std::string aes128_encrypt(const std::string &key, const std::string &block) {
    std::array<uint8_t, 176> keys{};
    for (size_t i = 0; i < 16; ++i) keys[i] = static_cast<uint8_t>(key.at(i));
    uint8_t round_constant = 1;
    for (size_t i = 16; i < keys.size(); i += 4) {
        std::array<uint8_t, 4> word = {keys[i - 4], keys[i - 3], keys[i - 2], keys[i - 1]};
        if (i % 16 == 0) {
            word = {static_cast<uint8_t>(sbox()[word[1]] ^ round_constant), sbox()[word[2]], sbox()[word[3]], sbox()[word[0]]};
            round_constant = doubled(round_constant);
        }
        for (size_t k = 0; k < 4; ++k) keys[i + k] = static_cast<uint8_t>(keys[i + k - 16] ^ word[k]);
    }
    std::array<uint8_t, 16> state{};
    for (size_t i = 0; i < 16; ++i) state[i] = static_cast<uint8_t>(static_cast<uint8_t>(block.at(i)) ^ keys[i]);
    for (size_t round = 1; round <= 10; ++round) {
        std::array<uint8_t, 16> next{};
        for (size_t i = 0; i < 16; ++i) next[i] = sbox()[state[(i + 4 * (i % 4)) % 16]];  // SubBytes and ShiftRows
        for (size_t c = 0; c < 16 && round != 10; c += 4) {
            const std::array<uint8_t, 4> in = {next[c], next[c + 1], next[c + 2], next[c + 3]};
            const uint8_t all = static_cast<uint8_t>(in[0] ^ in[1] ^ in[2] ^ in[3]);
            for (size_t k = 0; k < 4; ++k) {
                next[c + k] = static_cast<uint8_t>(in[k] ^ all ^ doubled(static_cast<uint8_t>(in[k] ^ in[(k + 1) % 4])));
            }
        }
        for (size_t i = 0; i < 16; ++i) state[i] = static_cast<uint8_t>(next[i] ^ keys[round * 16 + i]);
    }
    return std::string(state.begin(), state.end());
}

std::string machine_key() {
#if defined(_WIN32)
    char value[128];
    DWORD size = sizeof value;
    if (RegGetValueA(HKEY_LOCAL_MACHINE, "SOFTWARE\\Microsoft\\Cryptography", "MachineGuid",
                     RRF_RT_REG_SZ | RRF_SUBKEY_WOW6464KEY, nullptr, value, &size) != ERROR_SUCCESS) return {};
    return value;
#elif defined(__APPLE__)
    uuid_t id;
    const struct timespec wait = {0, 0};
    if (gethostuuid(id, &wait) != 0) return {};
    std::string out;
    for (const unsigned char byte : id) {
        char text[3];
        std::snprintf(text, sizeof text, "%02x", byte);
        out += text;
    }
    return out;
#elif defined(__ANDROID__)
    return {};
#else
    // DuckStation uses the file as it is, newline included.
    const std::string id = read_file("/etc/machine-id");
    if (!id.empty()) return id;
    char text[9];
    std::snprintf(text, sizeof text, "%08X", static_cast<unsigned>(::gethostid()));
    return text;
#endif
}

std::string duckstation_token(const std::string &token, const std::string &username, const std::string &machine) {
    std::string key = from_hex(sha256_text(machine + username));
    for (int i = 0; i < 100; ++i) key = from_hex(sha256_text(key));
    std::string data = token, out, previous = key.substr(16, 16);
    data.resize((data.size() + 15) / 16 * 16, '\0');
    for (size_t at = 0; at < data.size(); at += 16) {
        for (size_t i = 0; i < 16; ++i) previous[i] = static_cast<char>(previous[i] ^ data[at + i]);
        previous = aes128_encrypt(key.substr(0, 16), previous);
        out += previous;
    }
    return base64(out);
}

}  // namespace emulib
