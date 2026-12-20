// The encrypted RetroAchievements token DuckStation keeps in its settings.
#ifndef EMULIBRARY_TOKENBOX_HPP
#define EMULIBRARY_TOKENBOX_HPP

#include <string>

namespace emulib {

// The identifier DuckStation salts its key with. Empty when this machine has none.
std::string machine_key();

// What DuckStation writes for a login token: base64 of AES-128-CBC, with key
// and IV from a SHA-256 chain over the machine's identifier and the username.
std::string duckstation_token(const std::string &token, const std::string &username, const std::string &machine);

// One AES-128 block; both are 16 bytes.
std::string aes128_encrypt(const std::string &key, const std::string &block);

}  // namespace emulib

#endif
