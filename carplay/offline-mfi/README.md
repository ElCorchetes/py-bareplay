# `carplay/offline-mfi`

This folder can contain the local MFi identity used by
`LocalMfiAuthenticationClient` for software authentication:

- `identity.pk8`: ECDSA P-256 private key in PKCS#8 format.
- `certificate.p7b`: PKCS#7 certificate chain.

These files are not included in the repository. Use only an identity that you
are authorized to use and place it in this folder. It is loaded automatically
(`AUTO`) or through `--mfi-dir`. Without these files, the application can
generate a synthetic identity for development, but iOS may reject it as a
CarPlay accessory. A remote signing server is also supported through
`--mfi-remote`.

The private key identifies the accessory: do not publish or share it.
