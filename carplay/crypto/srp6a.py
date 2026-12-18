"""
SRP-6a server implementation for Apple CarPlay Pair-Setup (RFC 5054 3072-bit group, SHA-512).
Matches the protocol in DiPlay / LIVI.
"""

import secrets
from typing import Optional
from carplay.crypto.airplay_crypto import AirPlayCrypto


class Srp6aResult:
    def __init__(self, ok: bool, session_key: Optional[bytes] = None, server_proof: Optional[bytes] = None):
        self.ok = ok
        self.session_key = session_key
        self.server_proof = server_proof


class Srp6aSession:
    def __init__(self, salt: bytes, public_key_b: int, identifier: bytes, verifier: int, private_exponent: int):
        self.salt = salt
        self.public_key_b = public_key_b
        self.identifier = identifier
        self.verifier = verifier
        self.private_exponent = private_exponent

    @property
    def public_key_bytes(self) -> bytes:
        return Srp6a.pad(self.public_key_b)

    def verify(self, public_key_a_bytes: bytes, client_proof: bytes) -> Srp6aResult:
        a = Srp6a.to_int(public_key_a_bytes)
        n = Srp6a.N
        if a % n == 0:
            return Srp6aResult(False)

        # u = H(pad(A) | pad(B))
        u_hash = AirPlayCrypto.sha512(Srp6a.pad(a), Srp6a.pad(self.public_key_b))
        u = Srp6a.to_int(u_hash)

        # S = (A * v^u mod N)^b mod N
        v_u = pow(self.verifier, u, n)
        base = (a * v_u) % n
        s_int = pow(base, self.private_exponent, n)
        session_key = AirPlayCrypto.sha512(Srp6a.to_bytes(s_int))

        hash_n = AirPlayCrypto.sha512(Srp6a.to_bytes(n))
        hash_g = AirPlayCrypto.sha512(Srp6a.to_bytes(Srp6a.G))
        hash_xor = bytes(bn ^ bg for bn, bg in zip(hash_n, hash_g))

        expected = AirPlayCrypto.sha512(
            hash_xor,
            AirPlayCrypto.sha512(self.identifier),
            self.salt,
            Srp6a.pad(a),
            Srp6a.pad(self.public_key_b),
            session_key,
        )

        if expected != client_proof:
            return Srp6aResult(False)

        server_proof = AirPlayCrypto.sha512(Srp6a.pad(a), client_proof, session_key)
        return Srp6aResult(True, session_key, server_proof)


class Srp6a:
    N_HEX = (
        "FFFFFFFFFFFFFFFFC90FDAA22168C234C4C6628B80DC1CD129024E088A67CC74"
        "020BBEA63B139B22514A08798E3404DDEF9519B3CD3A431B302B0A6DF25F1437"
        "4FE1356D6D51C245E485B576625E7EC6F44C42E9A637ED6B0BFF5CB6F406B7ED"
        "EE386BFB5A899FA5AE9F24117C4B1FE649286651ECE45B3DC2007CB8A163BF05"
        "98DA48361C55D39A69163FA8FD24CF5F83655D23DCA3AD961C62F356208552BB"
        "9ED529077096966D670C354E4ABC9804F1746C08CA18217C32905E462E36CE3B"
        "E39E772C180E86039B2783A2EC07A28FB5C55DF06F4C52C9DE2BCBF6955817183"
        "995497CEA956AE515D2261898FA051015728E5A8AAAC42DAD33170D04507A33A"
        "85521ABDF1CBA64ECFB850458DBEF0A8AEA71575D060C7DB3970F85A6E1E4C7AB"
        "F5AE8CDB0933D71E8C94E04A25619DCEE3D2261AD2EE6BF12FFA06D98A0864D8"
        "7602733EC86A64521F2B18177B200CBBE117577A615D6C770988C0BAD946E208"
        "E24FA074E5AB3143DB5BFCE0FD108E4B82D120A93AD2CAFFFFFFFFFFFFFFFF"
    )
    N = int(N_HEX, 16)
    G = 5
    N_BYTES = 384
    SALT_BYTES = 16
    PRIVATE_BYTES = 32

    # k = H(N | pad(g))
    _k_bytes = AirPlayCrypto.sha512(int(N).to_bytes(384, "big"), G.to_bytes(384, "big"))
    MULTIPLIER = int.from_bytes(_k_bytes, "big")

    @classmethod
    def start(cls, username: str = "Pair-Setup", password: str = "3939") -> Srp6aSession:
        salt = secrets.token_bytes(cls.SALT_BYTES)
        identifier = username.encode("utf-8")
        pass_bytes = password.encode("utf-8")

        # x = H(s | H(I | ":" | P))
        inner = AirPlayCrypto.sha512(identifier, b":", pass_bytes)
        x_bytes = AirPlayCrypto.sha512(salt, inner)
        x = cls.to_int(x_bytes)

        # v = g^x mod N
        verifier = pow(cls.G, x, cls.N)

        # Server private exponent b
        private_exponent = cls.to_int(secrets.token_bytes(cls.PRIVATE_BYTES))

        # B = (k*v + g^b mod N) mod N
        g_b = pow(cls.G, private_exponent, cls.N)
        public_key_b = (cls.MULTIPLIER * verifier + g_b) % cls.N

        return Srp6aSession(salt, public_key_b, identifier, verifier, private_exponent)

    @classmethod
    def pad(cls, value: int) -> bytes:
        raw = cls.to_bytes(value)
        if len(raw) >= cls.N_BYTES:
            return raw
        return raw.rjust(cls.N_BYTES, b"\x00")

    @classmethod
    def to_bytes(cls, value: int) -> bytes:
        if value == 0:
            return b"\x00"
        length = (value.bit_length() + 7) // 8
        return value.to_bytes(length, "big")

    @classmethod
    def to_int(cls, data: bytes) -> int:
        return int.from_bytes(data, "big")
