"""
CarPlay MFi-SAP /auth-setup responder.
Proves MFi licensing to the iPhone over the AirPlay RTSP connection.
"""

import struct
from typing import Optional
from carplay.crypto.airplay_crypto import AirPlayCrypto
from carplay.mfi.authenticator import MfiAuthenticator


class MfiSapAuthSetup:
    VERSION = 0x01
    PUBLIC_KEY_BYTES = 32

    @classmethod
    def handle(cls, body: bytes, mfi: MfiAuthenticator) -> Optional[bytes]:
        """
        Processes a POST /auth-setup request payload.
        Returns the raw binary response or None on format error.
        """
        if len(body) != 1 + cls.PUBLIC_KEY_BYTES or body[0] != cls.VERSION:
            return None

        peer_public_key = body[1:]

        priv_eph, pub_eph = AirPlayCrypto.x25519_generate()
        shared = AirPlayCrypto.x25519_shared(priv_eph, peer_public_key)
        if all(b == 0 for b in shared):
            return None

        aes_key = AirPlayCrypto.sha1(b"AES-KEY", shared)[:16]
        aes_iv = AirPlayCrypto.sha1(b"AES-IV", shared)[:16]

        cert_bytes = mfi.read_certificate()
        digest = (
            AirPlayCrypto.sha1(pub_eph, peer_public_key)
            if mfi.protocol_major() == 2
            else AirPlayCrypto.sha256(pub_eph, peer_public_key)
        )

        raw_signature = mfi.sign_challenge(digest)
        encrypted_sig = AirPlayCrypto.aes_ctr_128(aes_key, aes_iv, raw_signature)

        # Build response:
        # [32B ephemeral pub] [u32 cert_len] [cert] [u32 sig_len] [encrypted_sig]
        response = bytearray()
        response.extend(pub_eph)
        response.extend(struct.pack(">I", len(cert_bytes)))
        response.extend(cert_bytes)
        response.extend(struct.pack(">I", len(encrypted_sig)))
        response.extend(encrypted_sig)

        return bytes(response)
