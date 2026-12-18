"""
Apple CarPlay HID device descriptors and report builders.
Allows touchscreens, mice, knobs, and steering wheel buttons to control the iPhone interface.
"""

import struct
from typing import List


class TouchContact:
    def __init__(self, finger_id: int, x: float, y: float, down: bool):
        self.finger_id = finger_id
        self.x = x  # Pixel coordinate or 0..1 normalized
        self.y = y  # Pixel coordinate or 0..1 normalized
        self.down = down


class AirPlayHid:
    TOUCH_HID_UID = 0x2A2A2A2A
    KNOB_HID_UID = 0x2A2A2A2B
    MEDIA_HID_UID = 0x2A2A2A2C
    TELEPHONY_HID_UID = 0x2A2A2A2D

    TOUCH_CONTACTS = 2
    BYTES_PER_FINGER = 6

    @classmethod
    def multitouch_descriptor(cls, width_max: int, height_max: int) -> bytes:
        """Standard Apple CarPlay multitouch report descriptor."""
        desc = bytearray([0x05, 0x0D, 0x09, 0x04, 0xA1, 0x01])

        # Finger collection repeated for each touch slot
        for _ in range(cls.TOUCH_CONTACTS):
            desc.extend([
                0x05, 0x0D, 0x09, 0x22, 0xA1, 0x02,
                0x09, 0x38, 0x75, 0x08, 0x95, 0x01, 0x81, 0x02,  # Contact ID
                0x15, 0x00, 0x25, 0x01, 0x09, 0x33, 0x75, 0x01, 0x95, 0x01, 0x81, 0x02,  # Tip Switch
                0x95, 0x07, 0x81, 0x03,  # Padding bits
                0x05, 0x01,
                0x26, width_max & 0xFF, (width_max >> 8) & 0xFF, 0x09, 0x30, 0x75, 0x10, 0x95, 0x01, 0x81, 0x02,  # X
                0x26, height_max & 0xFF, (height_max >> 8) & 0xFF, 0x09, 0x31, 0x81, 0x02,  # Y
                0xC0,
            ])

        desc.append(0xC0)
        return bytes(desc)

    @classmethod
    def knob_descriptor(cls) -> bytes:
        return bytes([
            0x05, 0x01, 0x09, 0x08, 0xA1, 0x01,
            0x05, 0x09, 0x09, 0x01, 0x15, 0x00, 0x25, 0x01, 0x75, 0x01, 0x95, 0x01, 0x81, 0x02,
            0x05, 0x0C, 0x0A, 0x23, 0x02, 0x0A, 0x24, 0x02, 0x95, 0x02, 0x81, 0x02,
            0x95, 0x05, 0x81, 0x01,
            0x05, 0x01, 0x09, 0x01, 0xA1, 0x00,
            0x09, 0x30, 0x09, 0x31, 0x15, 0x81, 0x25, 0x7F, 0x75, 0x08, 0x95, 0x02, 0x81, 0x02, 0xC0,
            0x09, 0x38, 0x15, 0x81, 0x25, 0x7F, 0x75, 0x08, 0x95, 0x01, 0x81, 0x06, 0xC0,
        ])

    @classmethod
    def media_descriptor(cls) -> bytes:
        return bytes([
            0x05, 0x0C, 0x09, 0x01, 0xA1, 0x01,
            0x15, 0x00, 0x25, 0x06, 0x05, 0x0C,
            0x0A, 0x00, 0x00, 0x0A, 0xB0, 0x00, 0x0A, 0xB1, 0x00, 0x0A, 0xCD, 0x00,
            0x0A, 0xB5, 0x00, 0x0A, 0xB6, 0x00, 0x0A, 0x9E, 0x02,
            0x75, 0x08, 0x95, 0x01, 0x81, 0x00, 0xC0,
        ])

    @classmethod
    def telephony_descriptor(cls) -> bytes:
        return bytes([
            0x05, 0x0B, 0x09, 0x07, 0xA1, 0x01,
            0x15, 0x00, 0x25, 0x11, 0x05, 0x0B,
            0x09, 0x00, 0x09, 0x20, 0x09, 0x21, 0x09, 0x26, 0x09, 0x2F,
            0x09, 0xB0, 0x09, 0xB1, 0x09, 0xB2, 0x09, 0xB3, 0x09, 0xB4, 0x09, 0xB5,
            0x09, 0xB6, 0x09, 0xB7, 0x09, 0xB8, 0x09, 0xB9, 0x09, 0xBA, 0x09, 0xBB,
            0x05, 0x07, 0x09, 0x2A,
            0x75, 0x08, 0x95, 0x01, 0x81, 0x00, 0xC0,
        ])

    @classmethod
    def touch_hid_device(cls, width: int, height: int, display_uuid: str) -> dict:
        return {
            "hidProductID": 1,
            "hidVendorID": 2,
            "hidCountryCode": 0,
            "uuid": hex(cls.TOUCH_HID_UID)[2:],
            "name": "CarPlay Touchscreen",
            "displayUUID": display_uuid,
            "hidDescriptor": cls.multitouch_descriptor(width, height),
        }

    @classmethod
    def knob_hid_device(cls, display_uuid: str) -> dict:
        return {
            "hidProductID": 1,
            "hidVendorID": 2,
            "hidCountryCode": 0,
            "uuid": hex(cls.KNOB_HID_UID)[2:],
            "name": "CarPlay Knob",
            "displayUUID": display_uuid,
            "hidDescriptor": cls.knob_descriptor(),
        }

    @classmethod
    def media_hid_device(cls, display_uuid: str) -> dict:
        return {
            "hidProductID": 1,
            "hidVendorID": 2,
            "hidCountryCode": 0,
            "uuid": hex(cls.MEDIA_HID_UID)[2:],
            "name": "CarPlay Media Buttons",
            "displayUUID": display_uuid,
            "hidDescriptor": cls.media_descriptor(),
        }

    @classmethod
    def telephony_hid_device(cls, display_uuid: str) -> dict:
        return {
            "hidProductID": 1,
            "hidVendorID": 2,
            "hidCountryCode": 0,
            "uuid": hex(cls.TELEPHONY_HID_UID)[2:],
            "name": "CarPlay Telephony",
            "displayUUID": display_uuid,
            "hidDescriptor": cls.telephony_descriptor(),
        }

    @classmethod
    def build_touch_report(cls, contacts: List[TouchContact]) -> bytes:
        """
        Builds a 12-byte HID report for up to 2 fingers:
        Each finger: [slot ID (1B)][down/up (1B)][X le (2B)][Y le (2B)]
        """
        report = bytearray(cls.BYTES_PER_FINGER * cls.TOUCH_CONTACTS)

        for slot in range(cls.TOUCH_CONTACTS):
            offset = slot * cls.BYTES_PER_FINGER
            report[offset] = slot
            if slot < len(contacts):
                c = contacts[slot]
                report[offset + 1] = 0x01 if c.down else 0x00
                x_val = max(0, min(65535, int(round(c.x))))
                y_val = max(0, min(65535, int(round(c.y))))
                struct.pack_into("<HH", report, offset + 2, x_val, y_val)

        return bytes(report)

    @classmethod
    def build_knob_report(cls, select: bool = False, home: bool = False, back: bool = False, wheel: int = 0) -> bytes:
        btn_mask = (0x01 if select else 0) | (0x02 if home else 0) | (0x04 if back else 0)
        wheel_clamped = max(-127, min(127, wheel))
        return struct.pack("Bbbb", btn_mask, 0, 0, wheel_clamped)

    @classmethod
    def build_media_report(cls, button_index: int) -> bytes:
        """
        1 = Play, 2 = Pause, 3 = Play/Pause toggle, 4 = Next, 5 = Previous
        0 = Release
        """
        return bytes([button_index & 0xFF])
