"""
iAP2 Wire Framing and CSM (Control Session Message) Codec.
"""

import struct
from typing import List, Tuple, Optional


class Iap2Wire:
    SOF = b"\xFF\x5A"
    CSM_MAGIC = b"\x40\x40"
    IAP2_MARKER = b"\xFF\x55\x02\x00\xEE\x10"

    # Link Control Bits
    CTRL_SYN = 0x80
    CTRL_ACK = 0x40
    CTRL_EAK = 0x20
    CTRL_RST = 0x10
    CTRL_SLP = 0x08

    @staticmethod
    def calc_checksum(data: bytes) -> int:
        """Computes the iAP2 8-bit negative sum checksum."""
        total = sum(data) & 0xFF
        return (-total) & 0xFF

    @classmethod
    def build_link_frame(
        cls,
        control: int,
        seq: int,
        ack: int,
        session_id: int,
        payload: bytes = b"",
    ) -> bytes:
        """Builds a complete iAP2 link packet with header and checksums."""
        # Length includes SOF (2) + length (2) + ctrl(1) + seq(1) + ack(1) + sess(1) + hdr_chk(1) + payload + payload_chk(1 if payload else 0)
        has_payload = len(payload) > 0
        total_len = 9 + len(payload) + (1 if has_payload else 0)

        hdr_no_chk = cls.SOF + struct.pack(">HBBBB", total_len, control, seq, ack, session_id)
        hdr_chk = cls.calc_checksum(hdr_no_chk)
        header = hdr_no_chk + bytes([hdr_chk])

        if has_payload:
            payload_chk = cls.calc_checksum(payload)
            return header + payload + bytes([payload_chk])
        return header

    @classmethod
    def parse_link_frame(cls, buffer: bytes) -> Tuple[Optional[dict], bytes]:
        """
        Parses the first complete link frame from the buffer.
        Returns (frame_dict, remaining_buffer).
        """
        if buffer.startswith(cls.IAP2_MARKER):
            buffer = buffer[len(cls.IAP2_MARKER):]

        sof_idx = buffer.find(cls.SOF)
        if sof_idx == -1:
            return None, buffer[-1:] if buffer else b""
        if sof_idx > 0:
            buffer = buffer[sof_idx:]

        if len(buffer) < 9:
            return None, buffer

        total_len, control, seq, ack, session_id, hdr_chk = struct.unpack(">HBBBBB", buffer[2:9])
        if cls.calc_checksum(buffer[:8]) != hdr_chk:
            # Header checksum failed, discard SOF and continue
            return None, buffer[2:]

        if len(buffer) < total_len:
            # Incomplete frame
            return None, buffer

        payload = b""
        if total_len > 9:
            payload = buffer[9 : total_len - 1]
            payload_chk = buffer[total_len - 1]
            if cls.calc_checksum(payload) != payload_chk:
                # Payload checksum failed
                return None, buffer[total_len:]

        frame = {
            "control": control,
            "seq": seq,
            "ack": ack,
            "session_id": session_id,
            "payload": payload,
            "is_syn": bool(control & cls.CTRL_SYN),
            "is_ack": bool(control & cls.CTRL_ACK),
            "is_rst": bool(control & cls.CTRL_RST),
        }
        return frame, buffer[total_len:]

    @classmethod
    def build_csm_message(cls, message_id: int, parameters: List[Tuple[int, bytes]]) -> bytes:
        """
        Encodes a Control Session Message (CSM):
        0x40 0x40 | u16 length | u16 message_id | parameters...
        Each param: u16 param_len (includes 4-byte header) | u16 param_id | payload
        """
        encoded_params = bytearray()
        for param_id, param_val in parameters:
            p_len = 4 + len(param_val)
            encoded_params.extend(struct.pack(">HH", p_len, param_id))
            encoded_params.extend(param_val)

        total_len = 6 + len(encoded_params)
        header = cls.CSM_MAGIC + struct.pack(">HH", total_len, message_id)
        return header + bytes(encoded_params)

    @classmethod
    def parse_csm_message(cls, payload: bytes) -> Optional[dict]:
        """Parses a CSM payload into message_id and list of parameters."""
        if len(payload) < 6 or payload[:2] != cls.CSM_MAGIC:
            return None

        total_len, message_id = struct.unpack(">HH", payload[2:6])
        if len(payload) < total_len:
            return None

        params: List[Tuple[int, bytes]] = []
        offset = 6
        while offset + 4 <= total_len:
            p_len, p_id = struct.unpack(">HH", payload[offset : offset + 4])
            if p_len < 4 or offset + p_len > total_len:
                break
            p_data = payload[offset + 4 : offset + p_len]
            params.append((p_id, p_data))
            offset += p_len

        return {
            "message_id": message_id,
            "parameters": params,
        }
