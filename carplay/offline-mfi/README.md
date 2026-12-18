# `carplay/offline-mfi`

Identidad MFi local usada por `LocalMfiAuthenticationClient` cuando se elige
autenticación por software:

- `identity.pk8`: clave privada ECDSA P-256 en PKCS#8.
- `certificate.p7b`: cadena de certificados PKCS#7 de Apple.

Se carga automáticamente si existe (`AUTO`) o con `--mfi-dir` (selección
explícita). **No compartas estos archivos**: la clave privada es la identidad
del accesorio.
