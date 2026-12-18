"""
iAP2 high-level protocol messages for Apple CarPlay session initiation and MFi authentication.
"""

import struct
from typing import List, Tuple, Optional
from carplay.iap2.wire import Iap2Wire


class Iap2MessageId:
    START_IDENTIFICATION = 0x1D00
    IDENTIFICATION_INFO = 0x1D01
    IDENTIFICATION_ACCEPTED = 0x1D02
    IDENTIFICATION_REJECTED = 0x1D03

    CARPLAY_AVAILABILITY = 0x4300
    CARPLAY_START_SESSION = 0x4301

    REQUEST_ACCESSORY_WIFI_CONFIGURATION = 0x5702
    ACCESSORY_WIFI_CONFIGURATION = 0x5703
    WIRELESS_CARPLAY_UPDATE = 0x4E0D
    DEVICE_TRANSPORT_IDENTIFIER = 0x4E0E

    MFI_REQUEST_CERTIFICATE = 0xAA00
    MFI_CERTIFICATE = 0xAA01
    MFI_REQUEST_CHALLENGE = 0xAA02
    MFI_CHALLENGE_RESPONSE = 0xAA03
    MFI_AUTH_FAILED = 0xAA04
    MFI_AUTH_SUCCEEDED = 0xAA05

    START_POWER_UPDATES = 0xAE00
    POWER_SOURCE_UPDATE = 0xAE03

    START_NOW_PLAYING_UPDATES = 0x5000
    NOW_PLAYING_UPDATE = 0x5001
    START_ROUTE_GUIDANCE_UPDATES = 0x5200
    ROUTE_GUIDANCE_UPDATE = 0x5201
    START_COMMUNICATIONS_UPDATES = 0x4157
    START_CALL_STATE_UPDATES = 0x4154


class Iap2Messages:
    @staticmethod
    def identification(
        name: str = "",
        model: str = "CarPlayReceiver",
        manufacturer: str = "Apple Inc.",
        serial: str = "100000000001",
        firmware_version: str = "1.0.0",
        hardware_version: str = "1.0.0",
        transport_mode: str = "wired",
        carplay_usb_interface_number: int = 3,
        bluetooth_mac: Optional[str] = None,
        wifi_ssid: Optional[str] = None,
        minimal: bool = False,
    ) -> bytes:
        """
        Builds 0x1D01 Identification Information following DiPlay and Apple iAP2 specs.

        minimal=True drops newer optional messages (0x415x comms/call-state)
        for older iOS that reject the full set (DiPlay 0.2.17, #575).
        """
        params: List[Tuple[int, bytes]] = [
            (0, name.encode("utf-8") + b"\x00"),
            (1, model.encode("utf-8") + b"\x00"),
            (2, manufacturer.encode("utf-8") + b"\x00"),
            (3, serial.encode("utf-8") + b"\x00"),
            (4, firmware_version.encode("utf-8") + b"\x00"),
            (5, hardware_version.encode("utf-8") + b"\x00"),
        ]

        # Param 6 & 7: Messages sent and received by accessory (aligned with DiPlay and Apple spec)
        is_wired = (transport_mode == "wired")
        if is_wired:
            sent_messages = [
                0xAA01, 0xAA03, 0x5000, 0x5002, 0x5200, 0x5203,
                0xAE00, 0xAE02, 0x4157, 0x4159, 0x4154, 0x4156,
                0xAE03, 0x4301
            ]
            received_messages = [
                0xAA00, 0xAA02, 0xAA04, 0xAA05, 0xEA00, 0xEA01,
                0x5001, 0x5201, 0x5202, 0xAE01, 0x4158, 0x4155, 0x4300
            ]
        else:
            # Wireless (DiPlay Iap2IdentificationClient.kt:330-344):
            # Drops PowerSourceUpdate (0xAE03), adds AccessoryWiFiConfiguration (0x5703),
            # and declares support for 0x5702, 0x4E0D, 0x4E0E.
            sent_messages = [
                0xAA01, 0xAA03, 0x5000, 0x5002, 0x5200, 0x5203,
                0xAE00, 0xAE02, 0x4157, 0x4159, 0x4154, 0x4156,
                0x4301, 0x5703
            ]
            received_messages = [
                0xAA00, 0xAA02, 0xAA04, 0xAA05, 0xEA00, 0xEA01,
                0x5001, 0x5201, 0x5202, 0xAE01, 0x4158, 0x4155, 0x4300,
                0x4E0D, 0x4E0E, 0x5702
            ]

        if minimal:
            sent_messages = [m for m in sent_messages if (m & 0xFF00) != 0x4100]
            received_messages = [m for m in received_messages if (m & 0xFF00) != 0x4100]

        param_6_payload = bytearray()
        for m in sent_messages:
            param_6_payload.extend(struct.pack(">H", m))
        params.append((6, bytes(param_6_payload)))

        param_7_payload = bytearray()
        for m in received_messages:
            param_7_payload.extend(struct.pack(">H", m))
        params.append((7, bytes(param_7_payload)))

        # Param 8: Power Providing Capability (2 for wired host, 0 for wireless)
        params.append((8, struct.pack("B", 2 if is_wired else 0)))

        # Param 9: Maximum Current Drawn From Device (20 mA)
        params.append((9, struct.pack(">H", 20)))

        # Param 10: Supported External Accessory Protocol
        # Group: 0=u8(1), 1=string("com.apple.carplay" or "com.shilapi.xcertplay"), 2=u8(0)
        ea_proto = b"com.apple.carplay\x00"
        ea_buf = bytearray()
        ea_buf.extend(struct.pack(">HHB", 5, 0, 1))
        ea_buf.extend(struct.pack(">HH", 4 + len(ea_proto), 1) + ea_proto)
        ea_buf.extend(struct.pack(">HHB", 5, 2, 0))
        params.append((10, bytes(ea_buf)))

        # Param 12 & 13: Language
        lang = b"en\x00"
        params.append((12, lang))
        # Param 13: Language list
        lang_item = struct.pack(">HH", 4 + len(lang), 0) + lang
        params.append((13, lang_item))

        # Transport group
        if is_wired:
            # Group 16: USBHostTransport
            # 0=componentID (0), 1=name ("USBHostTransport"), 2=isSupported (void),
            # 3=interfaceNumber (u8), 4=isAvailable (void)
            name_b = b"USBHostTransport\x00"
            usb_buf = bytearray()
            usb_buf.extend(struct.pack(">HHH", 6, 0, 0))
            usb_buf.extend(struct.pack(">HH", 4 + len(name_b), 1) + name_b)
            usb_buf.extend(struct.pack(">HH", 4, 2))  # void
            usb_buf.extend(struct.pack(">HHB", 5, 3, carplay_usb_interface_number))
            usb_buf.extend(struct.pack(">HH", 4, 4))  # void
            params.append((16, bytes(usb_buf)))

        if not is_wired:
            # Wireless Bluetooth & Wi-Fi transports (USB hosts use group 16).
            if not is_wired:
                mac_raw = bytes.fromhex(bluetooth_mac.replace(":", "")) if bluetooth_mac else b"\x00" * 6
                bt_buf = bytearray()
                bt_buf.extend(struct.pack(">HHH", 6, 0, 0))
                bt_buf.extend(struct.pack(">HH", 4 + 5, 1) + b"blue\x00")
                bt_buf.extend(struct.pack(">HH", 4, 2))
                bt_buf.extend(struct.pack(">HH", 4 + len(mac_raw), 3) + mac_raw)
                bt_buf.extend(struct.pack(">HH", 4 + 5, 4) + b"blue\x00")
                bt_buf.extend(struct.pack(">HH", 4, 5))
                params.append((17, bytes(bt_buf)))

            if wifi_ssid:
                ssid_b = wifi_ssid.encode("utf-8") + b"\x00"
                wifi_buf = bytearray()
                wifi_buf.extend(struct.pack(">HHH", 6, 0, 1))
                wifi_buf.extend(struct.pack(">HH", 4 + len(ssid_b), 1) + ssid_b)
                wifi_buf.extend(struct.pack(">HH", 4, 2))
                wifi_buf.extend(struct.pack(">HHH", 6, 3, 1))
                wifi_buf.extend(struct.pack(">HH", 4, 4))
                wifi_buf.extend(struct.pack(">HH", 4, 5))
                params.append((24, bytes(wifi_buf)))

        # Param 30: RouteGuidance component
        rg_buf = bytearray()
        rg_buf.extend(struct.pack(">HHH", 6, 0, 42))
        rg_str = b"RouteGuidance\x00"
        rg_buf.extend(struct.pack(">HH", 4 + len(rg_str), 1) + rg_str)
        rg_buf.extend(struct.pack(">HHH", 6, 2, 64))
        rg_buf.extend(struct.pack(">HHH", 6, 4, 64))
        rg_buf.extend(struct.pack(">HHH", 6, 6, 8))
        params.append((30, bytes(rg_buf)))

        return Iap2Wire.build_csm_message(Iap2MessageId.IDENTIFICATION_INFO, params)

    @staticmethod
    def power_update(current_ma: int = 2100, charging: bool = True) -> bytes:
        """Builds 0xAE03 Power Source Update."""
        buf = bytearray()
        buf.extend(struct.pack(">HHH", 6, 0, current_ma))
        buf.extend(struct.pack(">HHB", 5, 1, 1 if charging else 0))
        return Iap2Wire.build_csm_message(Iap2MessageId.POWER_SOURCE_UPDATE, [(0, bytes(buf))])

    @staticmethod
    def subscriptions() -> List[bytes]:
        """Builds the 5 standard update subscriptions required before CarPlay availability."""
        frames = []
        # 1. StartNowPlayingUpdates (0x5000)
        p0 = bytearray()
        for idx in [1, 4, 6, 12, 26]:
            p0.extend(struct.pack(">HH", 4, idx))
        p1 = bytearray()
        for idx in [0, 1, 7]:
            p1.extend(struct.pack(">HH", 4, idx))
        frames.append(Iap2Wire.build_csm_message(Iap2MessageId.START_NOW_PLAYING_UPDATES, [(0, bytes(p0)), (1, bytes(p1))]))

        # 2. StartRouteGuidanceUpdates (0x5200)
        rg = bytearray()
        rg.extend(struct.pack(">HHH", 6, 0, 42))
        rg.extend(struct.pack(">HH", 4, 1))
        rg.extend(struct.pack(">HH", 4, 2))
        frames.append(Iap2Wire.build_csm_message(Iap2MessageId.START_ROUTE_GUIDANCE_UPDATES, [(0, bytes(rg))]))

        # 3. StartPowerUpdates (0xAE00)
        pwr = bytearray()
        for idx in [4, 5, 6]:
            pwr.extend(struct.pack(">HH", 4, idx))
        frames.append(Iap2Wire.build_csm_message(Iap2MessageId.START_POWER_UPDATES, [(0, bytes(pwr))]))

        # 4. StartCommunicationsUpdates (0x4157)
        comm = bytearray()
        for idx in [0, 4, 5]:
            comm.extend(struct.pack(">HH", 4, idx))
        frames.append(Iap2Wire.build_csm_message(Iap2MessageId.START_COMMUNICATIONS_UPDATES, [(0, bytes(comm))]))

        # 5. StartCallStateUpdates (0x4154)
        call = bytearray()
        for idx in [0, 1, 2, 3, 4, 11]:
            call.extend(struct.pack(">HH", 4, idx))
        frames.append(Iap2Wire.build_csm_message(Iap2MessageId.START_CALL_STATE_UPDATES, [(0, bytes(call))]))

        return frames

    @staticmethod
    def mfi_certificate_response(certificate_der: bytes) -> bytes:
        """Builds 0xAA01 MFi Certificate Response."""
        return Iap2Wire.build_csm_message(Iap2MessageId.MFI_CERTIFICATE, [(0, certificate_der)])

    @staticmethod
    def mfi_challenge_response(signature_raw_64: bytes) -> bytes:
        """Builds 0xAA03 MFi Signature Response."""
        return Iap2Wire.build_csm_message(Iap2MessageId.MFI_CHALLENGE_RESPONSE, [(0, signature_raw_64)])

    @staticmethod
    def accessory_wifi_configuration(
        ssid: str,
        passphrase: str,
        channel: int,
        security_type: int = 2,
        bssid: Optional[bytes] = None,
    ) -> bytes:
        """
        Builds 0x5703 AccessoryWiFiConfigurationInformation.
        Transmits Wi-Fi credentials to the iPhone over Bluetooth RFCOMM / iAP2.
        Matches DiPlay and Apple iAP2 specification.
        """
        params: List[Tuple[int, bytes]] = []
        if bssid is not None:
            params.append((0, bssid))
        params.append((1, ssid.encode("utf-8") + b"\x00"))
        params.append((2, passphrase.encode("utf-8") + b"\x00" if passphrase else b"\x00"))
        params.append((3, struct.pack("B", security_type)))
        params.append((4, struct.pack("B", channel)))
        return Iap2Wire.build_csm_message(Iap2MessageId.ACCESSORY_WIFI_CONFIGURATION, params)

    @staticmethod
    def carplay_start_session(
        airplay_port: int,
        public_key: str,
        source_version: str = "366.0",
        wired_addresses: Optional[List[str]] = None,
        wireless_params: Optional[dict] = None,
        device_identifier: Optional[str] = None,
    ) -> bytes:
        """
        Builds 0x4301 CarPlay Start Session.
        Signals the iPhone to initiate the AirPlay RTSP connection to receiver.
        """
        params: List[Tuple[int, bytes]] = []

        # Param 0: Wired group
        if wired_addresses:
            wired_buf = bytearray()
            # Apple CarPlay wired specification requires IPv6 link-local addresses exclusively.
            addrs = [a for a in wired_addresses if ":" in str(a)]
            import sys as _sys
            if _sys.platform.startswith("linux") and "fe80::2" in addrs:
                addrs.remove("fe80::2")
                addrs.insert(0, "fe80::2")
            for addr in addrs:
                addr_bytes = addr.encode("utf-8") + b"\x00"
                wired_buf.extend(struct.pack(">HH", 4 + len(addr_bytes), 0))
                wired_buf.extend(addr_bytes)
            if wired_buf:
                params.append((0, bytes(wired_buf)))

        # Param 1: Wireless group. Keep the reference field order and always
        # emit SSID, passphrase, channel, endpoint(s) and security type: iOS
        # builds CARSessionRequestHost from this ordered group, and omitting the
        # empty passphrase/channel (as this used to) left the endpoint unused.
        if wireless_params:
            w_buf = bytearray()
            ssid = str(wireless_params.get("ssid") or "")
            if ssid:
                ssid_b = ssid.encode("utf-8") + b"\x00"
                w_buf.extend(struct.pack(">HH", 4 + len(ssid_b), 0) + ssid_b)
                pass_b = str(wireless_params.get("passphrase") or "").encode("utf-8") + b"\x00"
                w_buf.extend(struct.pack(">HH", 4 + len(pass_b), 1) + pass_b)
                channel = max(0, min(255, int(wireless_params.get("channel") or 0)))
                w_buf.extend(struct.pack(">HHB", 5, 2, channel))
                for ip in wireless_params.get("ip_addresses", []):
                    ip_b = str(ip).encode("utf-8") + b"\x00"
                    w_buf.extend(struct.pack(">HH", 4 + len(ip_b), 3) + ip_b)
                sec_type = max(0, min(255, int(wireless_params.get("security_type", 2))))
                w_buf.extend(struct.pack(">HHB", 5, 4, sec_type))
                params.append((1, bytes(w_buf)))

        # Param 2: AirPlay TCP port (u32)
        params.append((2, struct.pack(">I", airplay_port)))

        # Param 3: Optional Device Identifier (MAC string)
        if device_identifier:
            params.append((3, device_identifier.encode("utf-8") + b"\x00"))

        # Param 4: Long-Term Public Key (Hex string)
        params.append((4, public_key.encode("utf-8") + b"\x00"))

        # Param 5: Source Version string
        params.append((5, source_version.encode("utf-8") + b"\x00"))

        return Iap2Wire.build_csm_message(Iap2MessageId.CARPLAY_START_SESSION, params)
