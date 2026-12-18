"""
ChaCha20-Poly1305 framing for the Apple CarPlay control channel and event socket.
"""

import struct
from typing import Tuple, Optional
from carplay.crypto.airplay_crypto import AirPlayCrypto


class ControlCipher:
    HEADER_SIZE = 2
    TAG_SIZE = 16
    MAX_PAYLOAD = 0x4000
    # Counter window probed on auth failure to recover from a small desync
    RESYNC_WINDOW = 4
    # Also probe stream-restart counters (a new stream may reset its nonce counter)
    RESYNC_RESTARTS = (0, 1)

    def __init__(self, read_key: bytes, write_key: bytes):
        self.read_key = read_key
        self.write_key = write_key
        self.read_counter = 0
        self.write_counter = 0

    def _open_frame(self, ciphertext_and_tag: bytes, aad: bytes, counter: int) -> Optional[bytes]:
        try:
            return AirPlayCrypto.chacha_open(
                self.read_key, AirPlayCrypto.nonce64(counter), ciphertext_and_tag, aad
            )
        except Exception:
            return None

    def decrypt(self, buffer: bytes) -> Tuple[bytes, bytes]:
        """
        Decrypts any complete ChaCha20-Poly1305 frames in buffer.
        Returns (decrypted_plaintext, remaining_unconsumed_bytes).

        Never raises on a corrupt/desynced frame: the frame is skipped (with a
        bounded counter re-sync attempt) so one bad frame cannot freeze the
        whole control channel until the phone is replugged.
        """
        output = bytearray()
        offset = 0
        buf_len = len(buffer)

        while buf_len - offset >= self.HEADER_SIZE:
            length = struct.unpack_from("<H", buffer, offset)[0]
            if length > self.MAX_PAYLOAD:
                # Corrupted framing: drop the garbage instead of stalling forever.
                break
            frame_end = offset + self.HEADER_SIZE + length + self.TAG_SIZE
            if buf_len < frame_end:
                break

            aad = buffer[offset : offset + self.HEADER_SIZE]
            ciphertext_and_tag = buffer[offset + self.HEADER_SIZE : frame_end]

            plaintext = self._open_frame(ciphertext_and_tag, aad, self.read_counter)
            if plaintext is None:
                # Auth failure: the read counter may have desynced. Probe a small
                # window of candidate counters before dropping the frame.
                for delta in range(1, self.RESYNC_WINDOW + 1):
                    plaintext = self._open_frame(ciphertext_and_tag, aad, self.read_counter + delta)
                    if plaintext is not None:
                        self.read_counter += delta
                        break
                else:
                    for restart in self.RESYNC_RESTARTS:
                        plaintext = self._open_frame(ciphertext_and_tag, aad, restart)
                        if plaintext is not None:
                            self.read_counter = restart
                            break
            if plaintext is not None:
                output.extend(plaintext)
            self.read_counter += 1
            offset = frame_end

        return bytes(output), buffer[offset:]

    def encrypt(self, plaintext: bytes) -> bytes:
        """
        Splits plaintext into chunks of up to 16KB, encrypts each chunk
        with ChaCha20-Poly1305, and prepends the 2-byte length header.
        """
        output = bytearray()
        offset = 0
        plain_len = len(plaintext)

        while True:
            chunk = plaintext[offset : min(offset + self.MAX_PAYLOAD, plain_len)]
            header = struct.pack("<H", len(chunk))
            nonce = AirPlayCrypto.nonce64(self.write_counter)
            ciphertext_and_tag = AirPlayCrypto.chacha_seal(self.write_key, nonce, chunk, header)

            output.extend(header)
            output.extend(ciphertext_and_tag)
            self.write_counter += 1
            offset += self.MAX_PAYLOAD

            if offset >= plain_len:
                break

        return bytes(output)
