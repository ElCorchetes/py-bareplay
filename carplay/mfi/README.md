# `carplay/mfi`

Autenticación MFi: el iPhone pide un certificado y firma un desafío de 32 bytes.

- `__init__.py`: reexporta autenticadores y tipos MFi.
- `authenticator.py`: interfaz `MfiAuthenticator` y tipo de certificado.
- `local_mfi.py`: firma ECDSA P-256 en software con `identity.pk8` y
  `certificate.p7b`; incluye generación sintética para pruebas.
- `remote_mfi.py`: cliente HTTP para un servidor de firma externo.
- `selection.py`: elige local, remoto o sintético y valida la configuración
  (una selección explícita que falla es un error, nunca un respaldo silencioso).

La identidad real se carga desde `carplay/offline-mfi/` o `--mfi-dir`.
