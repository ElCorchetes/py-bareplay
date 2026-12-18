"""
Cryptographic primitives for Apple CarPlay pairing, authentication, and stream encryption.
Backed by cryptography.hazmat and pycryptodome.
"""

import hashlib
import struct
from typing import Tuple
from cryptography.hazmat.primitives.asymmetric import ed25519, x25519
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes


class AirPlayCrypto:
    MAC_BYTES = 16
    NONCE_BYTES = 12

    @staticmethod
    def x25519_generate() -> Tuple[bytes, bytes]:
        """Generates an ephemeral X25519 private key and raw public key."""
        priv = x25519.X25519PrivateKey.generate()
        pub = priv.public_key()
        from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat, NoEncryption, PrivateFormat
        priv_bytes = priv.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())
        pub_bytes = pub.public_bytes(Encoding.Raw, PublicFormat.Raw)
        return priv_bytes, pub_bytes

    @staticmethod
    def x25519_shared(private_key_raw: bytes, peer_public_key_raw: bytes) -> bytes:
        """Derives the 32-byte Diffie-Hellman shared secret."""
        priv = x25519.X25519PrivateKey.from_private_bytes(private_key_raw)
        pub = x25519.X25519PublicKey.from_public_bytes(peer_public_key_raw)
        return priv.exchange(pub)

    @staticmethod
    def ed25519_generate() -> Tuple[bytes, bytes]:
        """Generates an Ed25519 signing keypair."""
        priv = ed25519.Ed25519PrivateKey.generate()
        pub = priv.public_key()
        from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat, NoEncryption, PrivateFormat
        priv_bytes = priv.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())
        pub_bytes = pub.public_bytes(Encoding.Raw, PublicFormat.Raw)
        return priv_bytes, pub_bytes

    @staticmethod
    def ed25519_sign(private_key_raw: bytes, data: bytes) -> bytes:
        """Signs data using an Ed25519 private key."""
        priv = ed25519.Ed25519PrivateKey.from_private_bytes(private_key_raw)
        return priv.sign(data)

    @staticmethod
    def ed25519_verify(public_key_raw: bytes, data: bytes, signature: bytes) -> bool:
        """Verifies an Ed25519 signature."""
        try:
            pub = ed25519.Ed25519PublicKey.from_public_bytes(public_key_raw)
            pub.verify(signature, data)
            return True
        except Exception:
            return False

    @staticmethod
    def hkdf_sha512(input_key_material: bytes, salt: bytes, info: bytes, length: int = 32) -> bytes:
        """Derives keys using HKDF with SHA-512."""
        hkdf = HKDF(
            algorithm=hashes.SHA512(),
            length=length,
            salt=salt,
            info=info,
        )
        return hkdf.derive(input_key_material)

    @staticmethod
    def sha512(*parts: bytes) -> bytes:
        h = hashlib.sha512()
        for p in parts:
            h.update(p)
        return h.digest()

    @staticmethod
    def sha256(*parts: bytes) -> bytes:
        h = hashlib.sha256()
        for p in parts:
            h.update(p)
        return h.digest()

    @staticmethod
    def sha1(*parts: bytes) -> bytes:
        h = hashlib.sha1()
        for p in parts:
            h.update(p)
        return h.digest()

    @staticmethod
    def chacha_seal(key: bytes, nonce: bytes, plaintext: bytes, aad: bytes = b"") -> bytes:
        """
        Encrypts plaintext with ChaCha20-Poly1305.
        Returns ciphertext concatenated with the 16-byte Poly1305 authentication tag.
        """
        cipher = ChaCha20Poly1305(key)
        return cipher.encrypt(nonce, plaintext, aad)

    @staticmethod
    def chacha_open(key: bytes, nonce: bytes, ciphertext_and_tag: bytes, aad: bytes = b"") -> bytes:
        """
        Decrypts ciphertext with ChaCha20-Poly1305.
        `ciphertext_and_tag` must end with the 16-byte Poly1305 tag.
        """
        cipher = ChaCha20Poly1305(key)
        return cipher.decrypt(nonce, ciphertext_and_tag, aad)

    @staticmethod
    def nonce64(counter: int) -> bytes:
        """
        Builds the 12-byte nonce used in CarPlay streams:
        4 leading null bytes + 8-byte little-endian sequence counter.
        """
        return b"\x00\x00\x00\x00" + struct.pack("<Q", counter)

    @staticmethod
    def nonce_label(label: str) -> bytes:
        """
        Builds a 12-byte nonce from an ASCII label:
        4 leading null bytes + up to 8 bytes of label padded with nulls.
        """
        encoded = label.encode("ascii")[:8]
        return b"\x00\x00\x00\x00" + encoded.ljust(8, b"\x00")

    @staticmethod
    def aes_ctr_128(key: bytes, iv: bytes, data: bytes) -> bytes:
        """AES-128 in CTR mode (used in MFi-SAP auth setup)."""
        cipher = Cipher(algorithms.AES(key[:16]), modes.CTR(iv[:16]))
        encryptor = cipher.encryptor()
        return encryptor.update(data) + encryptor.finalize()
