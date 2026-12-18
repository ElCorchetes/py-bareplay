"""
CarPlay Pair-Verify responder (ephemeral X25519 + Ed25519 signature verification).
Handles POST /pair-verify requests and derives session control keys.
"""

from typing import Dict, Optional
from carplay.crypto.airplay_crypto import AirPlayCrypto
from carplay.crypto.tlv8 import Tlv8Codec
from carplay.crypto.control_cipher import ControlCipher
from carplay.airplay.config import AirPlayIdentity
from carplay.utils.redact import redact_id


class PairVerify:
    TYPE_IDENTIFIER = 0x01
    TYPE_PUBLIC_KEY = 0x03
    TYPE_ENCRYPTED_DATA = 0x05
    TYPE_STATE = 0x06
    TYPE_ERROR = 0x07
    TYPE_SIGNATURE = 0x0A

    ERROR_AUTHENTICATION = 2

    VERIFY_ENCRYPT_SALT = b"Pair-Verify-Encrypt-Salt"
    VERIFY_ENCRYPT_INFO = b"Pair-Verify-Encrypt-Info"
    CONTROL_SALT = b"Control-Salt"
    CONTROL_READ_KEY_INFO = b"Control-Read-Encryption-Key"
    CONTROL_WRITE_KEY_INFO = b"Control-Write-Encryption-Key"

    MSG02 = "PV-Msg02"
    MSG03 = "PV-Msg03"

    def __init__(self, identity: AirPlayIdentity, pairings_store: Dict[str, bytes]):
        self.identity = identity
        self.pairings_store = pairings_store

        self.ephemeral_private: Optional[bytes] = None
        self.ephemeral_public: Optional[bytes] = None
        self.client_ephemeral_public: Optional[bytes] = None
        self.shared_secret: Optional[bytes] = None
        self.encryption_key: Optional[bytes] = None

        self.control_read_key: Optional[bytes] = None
        self.control_write_key: Optional[bytes] = None
        self.verified = False
        self.controller_id: Optional[str] = None

    def handle(self, body: bytes) -> bytes:
        tlv = Tlv8Codec.decode(body)
        state_bytes = tlv.get(self.TYPE_STATE, b"\x00")
        state = state_bytes[0] if state_bytes else 0

        try:
            if state == 1:
                return self._m2(tlv)
            elif state == 3:
                return self._m4(tlv)
            else:
                return self._err(state)
        except Exception:
            return self._err(state)

    def _m2(self, tlv: Dict[int, bytes]) -> bytes:
        client_pub = tlv.get(self.TYPE_PUBLIC_KEY)
        if not client_pub or len(client_pub) != 32:
            return self._err(2)

        priv_eph, pub_eph = AirPlayCrypto.x25519_generate()
        self.ephemeral_private = priv_eph
        self.ephemeral_public = pub_eph
        self.client_ephemeral_public = client_pub

        shared = AirPlayCrypto.x25519_shared(priv_eph, client_pub)
        self.shared_secret = shared

        enc_key = AirPlayCrypto.hkdf_sha512(shared, self.VERIFY_ENCRYPT_SALT, self.VERIFY_ENCRYPT_INFO)
        self.encryption_key = enc_key

        acc_id = self.identity.pairing_id.encode("utf-8")
        to_sign = pub_eph + acc_id + client_pub
        acc_sig = AirPlayCrypto.ed25519_sign(self.identity.private_key, to_sign)

        sub = Tlv8Codec.encode([
            (self.TYPE_IDENTIFIER, acc_id),
            (self.TYPE_SIGNATURE, acc_sig),
        ])

        sealed = AirPlayCrypto.chacha_seal(enc_key, AirPlayCrypto.nonce_label(self.MSG02), sub)

        return Tlv8Codec.encode([
            (self.TYPE_STATE, b"\x02"),
            (self.TYPE_PUBLIC_KEY, pub_eph),
            (self.TYPE_ENCRYPTED_DATA, sealed),
        ])

    def _m4(self, tlv: Dict[int, bytes]) -> bytes:
        encrypted = tlv.get(self.TYPE_ENCRYPTED_DATA)
        if not self.encryption_key or not self.shared_secret or not encrypted:
            return self._err(4)

        decrypted = AirPlayCrypto.chacha_open(self.encryption_key, AirPlayCrypto.nonce_label(self.MSG03), encrypted)
        sub = Tlv8Codec.decode(decrypted)

        ctrl_id_bytes = sub.get(self.TYPE_IDENTIFIER)
        ctrl_sig = sub.get(self.TYPE_SIGNATURE)
        if not ctrl_id_bytes or not ctrl_sig:
            return self._err(4)

        ctrl_id = ctrl_id_bytes.decode("utf-8", errors="ignore")
        ctrl_ltpk = self.pairings_store.get(ctrl_id)
        # The controller id is the phone's own identifier: never print it raw.
        shown_ctrl = redact_id(ctrl_id)
        print(f"[PairVerify] Verificando controlador {shown_ctrl} (emparejado previamente: {ctrl_ltpk is not None})")

        # In open/developer mode, if we haven't paired yet, allow auto-trusting or lookup
        if not ctrl_ltpk:
            print(f"[PairVerify] Controlador {shown_ctrl} desconocido en store. El iPhone solicitará Pair-Setup.")
            return self._err(4)

        to_verify = self.client_ephemeral_public + ctrl_id_bytes + self.ephemeral_public
        if not AirPlayCrypto.ed25519_verify(ctrl_ltpk, to_verify, ctrl_sig):
            print(f"[PairVerify] Firma Ed25519 inválida para {shown_ctrl}")
            return self._err(4)

        # Derive RTSP control cipher keys
        # Note: on the receiver side:
        # iPhone writes -> receiver reads: derived with CONTROL_WRITE_KEY_INFO
        # Receiver writes -> iPhone reads: derived with CONTROL_READ_KEY_INFO
        self.control_read_key = AirPlayCrypto.hkdf_sha512(self.shared_secret, self.CONTROL_SALT, self.CONTROL_WRITE_KEY_INFO)
        self.control_write_key = AirPlayCrypto.hkdf_sha512(self.shared_secret, self.CONTROL_SALT, self.CONTROL_READ_KEY_INFO)

        self.verified = True
        self.controller_id = ctrl_id
        print(f"[PairVerify] ¡Controlador {shown_ctrl} autenticado con éxito!")

        return Tlv8Codec.encode([(self.TYPE_STATE, b"\x04")])

    def create_cipher(self) -> Optional[ControlCipher]:
        if not self.verified or not self.control_read_key or not self.control_write_key:
            return None
        return ControlCipher(self.control_read_key, self.control_write_key)

    def _err(self, state: int) -> bytes:
        return Tlv8Codec.encode([
            (self.TYPE_STATE, bytes([state & 0xFF])),
            (self.TYPE_ERROR, bytes([self.ERROR_AUTHENTICATION])),
        ])
