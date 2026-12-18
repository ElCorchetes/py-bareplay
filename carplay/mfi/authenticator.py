"""
MFi Authentication abstractions and interfaces.
"""

from enum import Enum
from abc import ABC, abstractmethod
from typing import Tuple


class MfiCertificateType(Enum):
    MFI = 1
    BAA = 2


class MfiAuthenticator(ABC):
    @property
    def certificate_type(self) -> MfiCertificateType:
        return MfiCertificateType.MFI

    @abstractmethod
    def protocol_major(self) -> int:
        """Returns MFi protocol major version (usually 2 or 3)."""
        pass

    @abstractmethod
    def read_certificate(self, max_length: int = 65535) -> bytes:
        """Returns the DER-encoded MFi certificate."""
        pass

    @abstractmethod
    def sign_challenge(self, challenge: bytes) -> bytes:
        """
        Signs a 32-byte digest/challenge.
        Returns a raw 64-byte IEEE P1363 ECDSA P-256 signature (R || S).
        """
        pass

    def baa_certificates(self) -> Tuple[bytes, bytes]:
        raise NotImplementedError("Authenticator does not provide BAA certificates")
