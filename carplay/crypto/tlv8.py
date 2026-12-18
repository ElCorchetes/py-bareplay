"""
TLV8 (Type-Length-Value 8-bit) codec for Apple HomeKit and CarPlay pairing messages.
"""

from typing import List, Tuple, Dict


class Tlv8Codec:
    SEPARATOR_TYPE = 0xFF
    MAX_FRAGMENT = 255

    @classmethod
    def encode(cls, items: List[Tuple[int, bytes]]) -> bytes:
        """Encodes a list of (type, value) tuples into TLV8 bytes."""
        chunks = bytearray()
        previous_type = None

        for item_type, value in items:
            if previous_type == item_type:
                chunks.extend(bytes([cls.SEPARATOR_TYPE, 0]))

            offset = 0
            val_len = len(value)
            while True:
                chunk_len = min(cls.MAX_FRAGMENT, val_len - offset)
                chunks.append(item_type)
                chunks.append(chunk_len)
                chunks.extend(value[offset : offset + chunk_len])
                offset += chunk_len
                if offset >= val_len:
                    break

            previous_type = item_type

        return bytes(chunks)

    @classmethod
    def decode(cls, buffer: bytes) -> Dict[int, bytes]:
        """Decodes TLV8 bytes into a dictionary of {type: value}."""
        output: Dict[int, bytes] = {}
        position = 0
        last_type = None
        last_length = 0

        while position + 2 <= len(buffer):
            item_type = buffer[position]
            length = buffer[position + 1]
            position += 2

            if position + length > len(buffer):
                break

            value = buffer[position : position + length]
            position += length

            if item_type == last_type and last_length == cls.MAX_FRAGMENT:
                output[item_type] = output.get(item_type, b"") + value
            else:
                output[item_type] = value

            last_type = item_type
            last_length = length

        return output
