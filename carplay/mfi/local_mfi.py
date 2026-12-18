"""
Local MFi Authentication Provider.
Performs software ECDSA P-256 signatures using extracted credentials or synthetic keys.
This is the core component that allows CarPlay to work without an official hardware MFi chip.
"""

import os
from cryptography.hazmat.primitives.asymmetric import ec, utils
from cryptography.hazmat.primitives import serialization, hashes
from carplay.mfi.authenticator import MfiAuthenticator


class LocalMfiAuthenticationClient(MfiAuthenticator):
    def __init__(self, private_key: ec.EllipticCurvePrivateKey, certificate_bytes: bytes):
        self._private_key = private_key
        self._certificate = certificate_bytes

    def protocol_major(self) -> int:
        return 3

    def read_certificate(self, max_length: int = 65535) -> bytes:
        if len(self._certificate) > max_length:
            raise ValueError(f"Certificate size ({len(self._certificate)}) exceeds maximum {max_length}")
        return self._certificate

    def sign_challenge(self, challenge: bytes) -> bytes:
        """
        Signs the 32-byte challenge using ECDSA with SECP256R1.
        Returns the raw 64-byte IEEE P1363 signature: 32-byte R + 32-byte S.
        """
        if len(challenge) != 32:
            raise ValueError(f"Challenge must be 32 bytes, got {len(challenge)}")

        # Sign the pre-hashed 32-byte challenge
        der_signature = self._private_key.sign(
            challenge,
            ec.ECDSA(utils.Prehashed(hashes.SHA256())),
        )

        # Convert ASN.1 DER (SEQUENCE { r INTEGER, s INTEGER }) to raw 64-byte (r || s)
        r, s = utils.decode_dss_signature(der_signature)
        raw_r = r.to_bytes(32, byteorder="big")
        raw_s = s.to_bytes(32, byteorder="big")
        return raw_r + raw_s

    @classmethod
    def load_from_dir(cls, directory_path: str) -> "LocalMfiAuthenticationClient":
        """
        Loads extracted MFi credentials from a directory containing:
          - identity.pk8 (PKCS#8 DER private key)
          - certificate.p7b or certificate.cer (DER or PEM X.509/PKCS#7 certificate)
        """
        if not os.path.isdir(directory_path):
            raise FileNotFoundError(f"Offline MFi directory not found: {directory_path}")

        key_path = os.path.join(directory_path, "identity.pk8")
        if not os.path.isfile(key_path):
            key_path = os.path.join(directory_path, "identity.pem")

        with open(key_path, "rb") as f:
            key_data = f.read()

        try:
            private_key = serialization.load_der_private_key(key_data, password=None)
        except Exception:
            private_key = serialization.load_pem_private_key(key_data, password=None)

        if not isinstance(private_key, ec.EllipticCurvePrivateKey):
            raise ValueError("Expected an EC private key")

        # Load certificate
        cert_path = None
        for candidate in ["certificate.p7b", "certificate.cer", "certificate.der", "certificate.pem"]:
            p = os.path.join(directory_path, candidate)
            if os.path.isfile(p):
                cert_path = p
                break

        if not cert_path:
            raise FileNotFoundError("Certificate file (certificate.p7b / .cer / .pem) not found in directory")

        with open(cert_path, "rb") as f:
            cert_data = f.read()

        return cls(private_key, cert_data)

    @classmethod
    def generate_synthetic(cls) -> "LocalMfiAuthenticationClient":
        """
        Generates a synthetic self-signed P-256 certificate and key for development,
        testing, and simulated connections.
        """
        import datetime
        from cryptography import x509
        from cryptography.x509.oid import NameOID

        private_key = ec.generate_private_key(ec.SECP256R1())
        public_key = private_key.public_key()

        subject = issuer = x509.Name([
            x509.NameAttribute(NameOID.COUNTRY_NAME, "US"),
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Apple MFi Test"),
            x509.NameAttribute(NameOID.COMMON_NAME, "CarPlay Virtual Accessory"),
        ])

        cert = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(issuer)
            .public_key(public_key)
            .serial_number(x509.random_serial_number())
            .not_valid_before(datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=1))
            .not_valid_after(datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=3650))
            .sign(private_key, hashes.SHA256())
        )

        cert_der = cert.public_bytes(serialization.Encoding.DER)
        return cls(private_key, cert_der)
