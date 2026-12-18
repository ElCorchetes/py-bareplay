"""
CarPlay Pair-Setup responder (SRP-6a + Ed25519 key exchange).
Handles POST /pair-setup requests.
"""

from typing import Dict, Optional
from carplay.crypto.airplay_crypto import AirPlayCrypto
from carplay.crypto.srp6a import Srp6a, Srp6aSession
from carplay.crypto.tlv8 import Tlv8Codec
from carplay.airplay.config import AirPlayIdentity


class PairSetup:
    TYPE_METHOD = 0x00
    TYPE_IDENTIFIER = 0x01
    TYPE_SALT = 0x02
    TYPE_PUBLIC_KEY = 0x03
    TYPE_PROOF = 0x04
    TYPE_ENCRYPTED_DATA = 0x05
    TYPE_STATE = 0x06
    TYPE_ERROR = 0x07
    TYPE_SIGNATURE = 0x0A

    ERROR_AUTHENTICATION = 2

    MSG05 = "PS-Msg05"
    MSG06 = "PS-Msg06"
    ENCRYPT_SALT = b"Pair-Setup-Encrypt-Salt"
    ENCRYPT_INFO = b"Pair-Setup-Encrypt-Info"
    CONTROLLER_SIGN_SALT = b"Pair-Setup-Controller-Sign-Salt"
    CONTROLLER_SIGN_INFO = b"Pair-Setup-Controller-Sign-Info"
    ACCESSORY_SIGN_SALT = b"Pair-Setup-Accessory-Sign-Salt"
    ACCESSORY_SIGN_INFO = b"Pair-Setup-Accessory-Sign-Info"

    def __init__(self, identity: AirPlayIdentity, pairings_store: Dict[str, bytes]):
        self.identity = identity
        self.pairings_store = pairings_store
        self.srp: Optional[Srp6aSession] = None
        self.session_key: Optional[bytes] = None
        self.complete = False

    def handle(self, body: bytes) -> bytes:
        tlv = Tlv8Codec.decode(body)
        state_bytes = tlv.get(self.TYPE_STATE, b"\x00")
        state = state_bytes[0] if state_bytes else 0

        try:
            if state == 1:
                return self._m2()
            elif state == 3:
                return self._m4(tlv)
            elif state == 5:
                return self._m6(tlv)
            else:
                return self._err(state)
        except Exception:
            return self._err(state)

    def _m2(self) -> bytes:
        session = Srp6a.start()
        self.srp = session
        items = [
            (self.TYPE_STATE, b"\x02"),
            (self.TYPE_PUBLIC_KEY, session.public_key_bytes),
            (self.TYPE_SALT, session.salt),
        ]
        return Tlv8Codec.encode(items)

    def _m4(self, tlv: Dict[int, bytes]) -> bytes:
        pub_a = tlv.get(self.TYPE_PUBLIC_KEY)
        proof = tlv.get(self.TYPE_PROOF)
        if not self.srp or not pub_a or not proof:
            return self._err(4)

        res = self.srp.verify(pub_a, proof)
        if not res.ok or not res.session_key or not res.server_proof:
            return self._err(4)

        self.session_key = res.session_key
        items = [
            (self.TYPE_STATE, b"\x04"),
            (self.TYPE_PROOF, res.server_proof),
        ]
        return Tlv8Codec.encode(items)

    def _m6(self, tlv: Dict[int, bytes]) -> bytes:
        encrypted = tlv.get(self.TYPE_ENCRYPTED_DATA)
        if not self.session_key or not encrypted:
            return self._err(6)

        enc_key = AirPlayCrypto.hkdf_sha512(self.session_key, self.ENCRYPT_SALT, self.ENCRYPT_INFO)
        decrypted = AirPlayCrypto.chacha_open(enc_key, AirPlayCrypto.nonce_label(self.MSG05), encrypted)
        sub = Tlv8Codec.decode(decrypted)

        ctrl_id = sub.get(self.TYPE_IDENTIFIER)
        ctrl_ltpk = sub.get(self.TYPE_PUBLIC_KEY)
        ctrl_sig = sub.get(self.TYPE_SIGNATURE)

        if not ctrl_id or not ctrl_ltpk or not ctrl_sig:
            return self._err(6)

        ctrl_sign_key = AirPlayCrypto.hkdf_sha512(self.session_key, self.CONTROLLER_SIGN_SALT, self.CONTROLLER_SIGN_INFO)
        to_verify = ctrl_sign_key + ctrl_id + ctrl_ltpk
        if not AirPlayCrypto.ed25519_verify(ctrl_ltpk, to_verify, ctrl_sig):
            return self._err(6)

        # Save paired device
        self.pairings_store[ctrl_id.decode("utf-8", errors="ignore")] = ctrl_ltpk

        # Build response with accessory long-term key
        acc_id = self.identity.pairing_id.encode("utf-8")
        acc_sign_key = AirPlayCrypto.hkdf_sha512(self.session_key, self.ACCESSORY_SIGN_SALT, self.ACCESSORY_SIGN_INFO)
        to_sign = acc_sign_key + acc_id + self.identity.public_key
        acc_sig = AirPlayCrypto.ed25519_sign(self.identity.private_key, to_sign)

        sub_resp = Tlv8Codec.encode([
            (self.TYPE_IDENTIFIER, acc_id),
            (self.TYPE_PUBLIC_KEY, self.identity.public_key),
            (self.TYPE_SIGNATURE, acc_sig),
        ])

        sealed = AirPlayCrypto.chacha_seal(enc_key, AirPlayCrypto.nonce_label(self.MSG06), sub_resp)
        self.complete = True

        return Tlv8Codec.encode([
            (self.TYPE_STATE, b"\x06"),
            (self.TYPE_ENCRYPTED_DATA, sealed),
        ])

    def _err(self, state: int) -> bytes:
        return Tlv8Codec.encode([
            (self.TYPE_STATE, bytes([state & 0xFF])),
            (self.TYPE_ERROR, bytes([self.ERROR_AUTHENTICATION])),
        ])
