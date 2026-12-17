#ifndef EMULIBRARY_EMULIBRARY_H
#define EMULIBRARY_EMULIBRARY_H

#include <stddef.h>

#ifdef __cplusplus
extern "C" {
#endif

#if defined(_WIN32)
#  define EMULIB_EXPORT __declspec(dllexport)
#elif defined(__GNUC__) || defined(__clang__)
#  define EMULIB_EXPORT __attribute__((visibility("default")))
#else
#  define EMULIB_EXPORT
#endif

typedef struct EmuLibraryHandle EmuLibraryHandle;

/* ABI version. */
EMULIB_EXPORT int emulibrary_abi_version(void);

/* Library version string; owned by the library. */
EMULIB_EXPORT const char *emulibrary_version(void);

/*
 * Create a library handle.
 *
 * config_json may be NULL or a JSON object with:
 *   home, data_dir, state_dir, config_file, emulation_root, create_layout
 * Relative/missing values are derived from the host.
 * Returns NULL on failure; emulibrary_last_error() has the reason.
 */
EMULIB_EXPORT EmuLibraryHandle *emulibrary_create(const char *config_json);

EMULIB_EXPORT void emulibrary_destroy(EmuLibraryHandle *handle);

/*
 * Invoke a method with an optional JSON payload.
 *
 * Returns a newly allocated UTF-8 JSON string:
 *   {"ok":true,"data":...}
 *   {"ok":false,"error":{"code":"...","message":"..."}}
 * The caller must release it with emulibrary_free_string().
 */
EMULIB_EXPORT char *emulibrary_call(EmuLibraryHandle *handle,
                                    const char *method,
                                    const char *payload_json);

EMULIB_EXPORT void emulibrary_free_string(char *value);

/* Thread-local last error, or "" when there is none. */
EMULIB_EXPORT const char *emulibrary_last_error(void);

#ifdef __cplusplus
}
#endif

#endif
