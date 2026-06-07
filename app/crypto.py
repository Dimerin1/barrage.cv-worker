"""Credential decryption.

The SaaS stored LinkedIn/Pracuj credentials AES-256-CBC encrypted (the Next.js
frontend encrypted them with CREDENTIALS_ENCRYPTION_KEY). The standalone edition
keeps credentials in plaintext inside config.yaml, so by default there is nothing
to decrypt — `decrypt_credential` simply returns the value unchanged.

If you DO set CREDENTIALS_ENCRYPTION_KEY (32-byte hex) and pass a non-empty IV,
it falls back to the original AES-256-CBC decryption, so encrypted credentials
still work.
"""

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.padding import PKCS7
from app.config import settings


def decrypt_credential(encrypted_hex: str, iv_hex: str) -> str:
    """Decrypt an AES-256-CBC credential, or pass plaintext through unchanged.

    Plaintext mode (default): no encryption key configured, or no IV supplied →
    return `encrypted_hex` as-is (it's really the plaintext from config.yaml).
    """
    key_hex = settings.credentials_encryption_key or ""
    if not key_hex or not iv_hex:
        return encrypted_hex

    key = bytes.fromhex(key_hex)
    iv = bytes.fromhex(iv_hex)
    ciphertext = bytes.fromhex(encrypted_hex)

    cipher = Cipher(algorithms.AES(key), modes.CBC(iv))
    decryptor = cipher.decryptor()
    padded = decryptor.update(ciphertext) + decryptor.finalize()

    unpadder = PKCS7(128).unpadder()
    plaintext = unpadder.update(padded) + unpadder.finalize()
    return plaintext.decode("utf-8")
