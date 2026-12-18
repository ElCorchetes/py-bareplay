# `carplay/mfi`

MFi authentication: the iPhone requests a certificate and signs a 32-byte
challenge.

- `__init__.py`: re-exports authenticators and MFi types.
- `authenticator.py`: `MfiAuthenticator` interface and certificate type.
- `local_mfi.py`: software ECDSA P-256 signing with `identity.pk8` and
  `certificate.p7b`; includes synthetic generation for testing.
- `remote_mfi.py`: HTTP client for an external signing server.
- `selection.py`: selects local, remote, or synthetic authentication and
  validates the configuration (an explicit failed selection is an error,
  never a silent fallback).

The real identity is loaded from `carplay/offline-mfi/` or `--mfi-dir`.
