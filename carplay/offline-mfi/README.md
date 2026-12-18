# `carplay/offline-mfi`

Esta carpeta puede contener la identidad MFi local que usa
`LocalMfiAuthenticationClient` para la autenticación por software:

- `identity.pk8`: clave privada ECDSA P-256 en PKCS#8.
- `certificate.p7b`: cadena de certificados PKCS#7.

Estos archivos no se incluyen en el repositorio. Usa únicamente una identidad
que tengas autorización para utilizar y colócala en esta carpeta. Se carga
automáticamente (`AUTO`) o mediante `--mfi-dir`. Sin esos archivos, la
aplicación puede generar una identidad sintética para desarrollo, pero iOS
puede rechazarla como accesorio CarPlay. También se admite un servidor de
firma remoto con `--mfi-remote`.

La clave privada identifica al accesorio: no la publiques ni la compartas.
