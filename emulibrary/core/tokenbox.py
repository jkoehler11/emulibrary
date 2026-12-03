"""The one encrypted RetroAchievements token an emulator keeps in its settings.

DuckStation does not store the Connect API login token as text: it derives a
256-bit key from this machine's identifier and the username, then writes the
token as base64 of AES-128-CBC ciphertext with the second half of that key as
the IV (``src/core/achievements.cpp``, ``EncryptLoginToken``).  Writing the token
the way DuckStation expects therefore needs AES, which the standard library does
not provide, so this module carries the one block cipher it needs.

Only encryption is implemented: EmuLibrary writes the token and reads whether a
token exists, never the token itself.  The cipher is checked against the FIPS-197
and NIST SP 800-38A vectors in the tests, and against DuckStation's own
``aes.cpp``.
"""

from __future__ import annotations

import base64
import hashlib
import platform

BLOCK = 16
ROUNDS = 10
EXTRA_KEY_ROUNDS = 100

# Ciphers the catalogue may name in a retroachievements block.
CIPHERS = ("duckstation",)


def _rotl8(value: int, shift: int) -> int:
    return ((value << shift) | (value >> (8 - shift))) & 0xFF


def _build_sbox() -> list[int]:
    """The AES substitution box, generated rather than transcribed."""
    exp = [0] * 512
    log = [0] * 256
    value = 1
    for index in range(255):
        exp[index] = value
        log[value] = index
        value ^= (value << 1) ^ (0x1B if value & 0x80 else 0)
        value &= 0xFF
    for index in range(255, 512):
        exp[index] = exp[index - 255]
    sbox = [0] * 256
    for byte in range(256):
        inverse = 0 if byte == 0 else exp[255 - log[byte]]
        sbox[byte] = (inverse ^ _rotl8(inverse, 1) ^ _rotl8(inverse, 2)
                      ^ _rotl8(inverse, 3) ^ _rotl8(inverse, 4) ^ 0x63)
    return sbox


SBOX = _build_sbox()
RCON = (0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1B, 0x36)


def _expand_key(key: bytes) -> list[list[int]]:
    if len(key) != 16:
        raise ValueError("AES-128 needs a 16-byte key")
    words = [list(key[i:i + 4]) for i in range(0, 16, 4)]
    for index in range(4, 4 * (ROUNDS + 1)):
        word = list(words[index - 1])
        if index % 4 == 0:
            word = word[1:] + word[:1]
            word = [SBOX[byte] for byte in word]
            word[0] ^= RCON[index // 4 - 1]
        words.append([words[index - 4][i] ^ word[i] for i in range(4)])
    return [sum(words[round * 4:round * 4 + 4], []) for round in range(ROUNDS + 1)]


def _xtime(value: int) -> int:
    value <<= 1
    return (value ^ 0x1B) & 0xFF if value & 0x100 else value


def _mix_column(column: list[int]) -> list[int]:
    a, b, c, d = column
    total = a ^ b ^ c ^ d
    return [
        a ^ total ^ _xtime(a ^ b),
        b ^ total ^ _xtime(b ^ c),
        c ^ total ^ _xtime(c ^ d),
        d ^ total ^ _xtime(d ^ a),
    ]


def encrypt_block(block: bytes, round_keys: list[list[int]]) -> bytes:
    if len(block) != BLOCK:
        raise ValueError("AES needs a 16-byte block")
    state = [byte ^ round_keys[0][index] for index, byte in enumerate(block)]
    for round in range(1, ROUNDS + 1):
        state = [SBOX[byte] for byte in state]
        # ShiftRows: the state is column-major, so row r rotates by r columns.
        shifted = list(state)
        for row in range(1, 4):
            for column in range(4):
                shifted[row + 4 * column] = state[row + 4 * ((column + row) % 4)]
        if round != ROUNDS:
            shifted = sum((_mix_column(shifted[4 * c:4 * c + 4]) for c in range(4)), [])
        state = [byte ^ round_keys[round][index] for index, byte in enumerate(shifted)]
    return bytes(state)


def encrypt_cbc(key: bytes, iv: bytes, data: bytes) -> bytes:
    """AES-128-CBC with the caller's padding already applied."""
    if len(key) != 16 or len(iv) != BLOCK:
        raise ValueError("AES-128-CBC needs a 16-byte key and IV")
    if len(data) % BLOCK:
        raise ValueError("the plaintext must be a whole number of blocks")
    round_keys = _expand_key(key)
    out = bytearray()
    previous = iv
    for offset in range(0, len(data), BLOCK):
        block = bytes(a ^ b for a, b in zip(data[offset:offset + BLOCK], previous))
        previous = encrypt_block(block, round_keys)
        out += previous
    return bytes(out)


def machine_key() -> str:
    """The identifier DuckStation salts its token key with, or "" if unknown.

    Linux reads ``/etc/machine-id`` and falls back to ``gethostid(3)`` the way
    DuckStation does; Windows reads the registry ``MachineGuid``; macOS asks
    ``gethostuuid(2)``.  A host that has none cannot have a token written for it.
    """
    system = platform.system()
    try:
        if system == "Linux":
            try:
                with open("/etc/machine-id", encoding="utf-8") as handle:
                    return handle.read()
            except OSError:
                pass
            import ctypes

            libc = ctypes.CDLL(None)
            libc.gethostid.restype = ctypes.c_long
            return "%08X" % (libc.gethostid() & 0xFFFFFFFF)
        if system == "Windows":
            import winreg

            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography") as handle:
                value, _kind = winreg.QueryValueEx(handle, "MachineGuid")
            return str(value)
        if system == "Darwin":
            import ctypes

            libc = ctypes.CDLL(None)
            uuid = (ctypes.c_ubyte * 16)()

            class Timespec(ctypes.Structure):
                _fields_ = [("tv_sec", ctypes.c_long), ("tv_nsec", ctypes.c_long)]

            wait = Timespec(0, 0)
            if libc.gethostuuid(uuid, ctypes.byref(wait)) == 0:
                return bytes(uuid).hex()
    except Exception:  # noqa: BLE001 - an unreadable identifier is not an error here
        return ""
    return ""


def duckstation_token(token: str, username: str) -> str:
    """The base64 value DuckStation writes for this login token.

    Raises ``ValueError`` when this machine has no identifier to salt the key
    with; the caller turns that into "sign in inside DuckStation" rather than
    writing a token DuckStation would reject.
    """
    if not token or not username:
        raise ValueError("a token and username are required")
    machine = machine_key()
    if not machine:
        raise ValueError("this machine has no identifier DuckStation can salt the token with")
    digest = hashlib.sha256()
    digest.update(machine.encode("utf-8"))
    digest.update(username.encode("utf-8"))
    key = digest.digest()
    for _ in range(EXTRA_KEY_ROUNDS):
        key = hashlib.sha256(key).digest()
    data = token.encode("utf-8")
    data += b"\0" * (-len(data) % BLOCK)
    return base64.b64encode(encrypt_cbc(key[:16], key[16:32], data)).decode("ascii")
