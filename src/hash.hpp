// File digests.
#ifndef EMULIBRARY_HASH_HPP
#define EMULIBRARY_HASH_HPP

#include "support.hpp"

namespace emulib {

// Lower-case hex.
std::string md5_stream(std::istream &stream);
std::string sha256_stream(std::istream &stream);
std::string sha256_text(const std::string &text);
std::string sha256_file(const fs::path &file);  // empty when unreadable

}  // namespace emulib

#endif
