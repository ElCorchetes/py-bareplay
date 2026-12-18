"""
Apple CarPlay /info plist generator.
Serializes display, audio capabilities, and HID device definitions into Apple Binary Plist format.
"""

import plistlib
from typing import Optional
from carplay.airplay.config import AirPlayConfig
from carplay.airplay.hid import AirPlayHid


class AirPlayInfoPlist:
    MAIN_DISPLAY_UUID = "b7e6c5a0-1111-4000-8000-000000000001"
    ALT_DISPLAY_UUID = "b7e6c5a0-2222-4000-8000-000000000002"

    STREAM_TYPE_MAIN_SCREEN = 110
    STREAM_TYPE_ALT_SCREEN = 111
    CARPLAY_FEATURES = 0x615653AEE2
    CARPLAY_AUDIO_FEATURES = 0x10004540A00

    @classmethod
    def build(cls, config: AirPlayConfig, negotiated_features: Optional[set] = None) -> bytes:
        """Returns the binary plist payload for the RTSP /info endpoint."""
        info_dict = cls.build_dict(config, negotiated_features=negotiated_features)
        return plistlib.dumps(info_dict, fmt=plistlib.FMT_BINARY)

    @classmethod
    def build_dict(cls, config: AirPlayConfig, negotiated_features: Optional[set] = None) -> dict:
        features = cls.CARPLAY_FEATURES | cls.CARPLAY_AUDIO_FEATURES
        if config.disable_audio_output:
            features = features & (~cls.CARPLAY_AUDIO_FEATURES)

        disp = config.display
        view_insets = disp.view_area
        safe_insets = disp.safe_area

        area_dict = {
            "widthPixels": disp.width_pixels - view_insets.left - view_insets.right,
            "heightPixels": disp.height_pixels - view_insets.top - view_insets.bottom,
            "originXPixels": view_insets.left,
            "originYPixels": view_insets.top,
            "safeArea": {
                "widthPixels": disp.width_pixels - safe_insets.left - safe_insets.right,
                "heightPixels": disp.height_pixels - safe_insets.top - safe_insets.bottom,
                "originXPixels": safe_insets.left,
                "originYPixels": safe_insets.top,
                "drawUIOutsideSafeArea": True,
            },
        }

        display_entry = {
            "uuid": cls.MAIN_DISPLAY_UUID,
            "type": cls.STREAM_TYPE_MAIN_SCREEN,
            "maxFPS": disp.fps,
            "refreshRate": disp.fps,
            "widthPixels": disp.width_pixels,
            "heightPixels": disp.height_pixels,
            "widthPhysical": disp.width_physical_mm,
            "heightPhysical": disp.height_physical_mm,
            "features": 0x08 | 0x02,  # High-fidelity touch | Knobs
            "primaryInputDevice": 1,
            "viewAreas": [area_dict],
            "initialViewArea": 0,
        }
        if getattr(disp, "bitrate_kbps", 0) > 0:
            display_entry["maxBitRate"] = int(disp.bitrate_kbps * 1000)

        displays = [display_entry]
        cluster = getattr(config, "cluster", None)
        # Only advertise cluster screen if enabled AND negotiated with iPhone via 'altScreen' feature
        should_add_cluster = False
        if cluster and getattr(cluster, "enabled", False):
            if negotiated_features is None or "altScreen" in negotiated_features:
                should_add_cluster = True

        if should_add_cluster:
            c_w = cluster.width_pixels
            c_h = cluster.height_pixels
            c_fps = cluster.fps
            cluster_area = {
                "widthPixels": c_w,
                "heightPixels": c_h,
                "originXPixels": 0,
                "originYPixels": 0,
                "safeArea": {
                    "widthPixels": int(c_w * 0.7),
                    "heightPixels": int(c_h * 0.7),
                    "originXPixels": int(c_w * 0.15),
                    "originYPixels": int(c_h * 0.15),
                    "drawUIOutsideSafeArea": True,
                },
            }
            cluster_entry = {
                "uuid": cls.ALT_DISPLAY_UUID,
                "type": cls.STREAM_TYPE_ALT_SCREEN,
                "maxFPS": c_fps,
                "refreshRate": c_fps,
                "widthPixels": c_w,
                "heightPixels": c_h,
                "widthPhysical": 292,
                "heightPhysical": max(8, int(292 * c_h / c_w)),
                "features": 0,
                "primaryInputDevice": 0,
                "viewAreas": [cluster_area],
                "initialViewArea": 0,
                "initialURL": cluster.url,
            }
            displays.append(cluster_entry)

        modes = {
            "resources": [
                {
                    "resourceID": 1,  # Screen
                    "transferType": 1,
                    "transferPriority": 100,
                    "takeConstraint": 100,
                    "borrowConstraint": 100,
                    "unborrowConstraint": 100,
                },
                {
                    "resourceID": 2,  # Audio
                    "transferType": 1,
                    "transferPriority": 100,
                    "takeConstraint": 100,
                    "borrowConstraint": 100,
                    "unborrowConstraint": 100,
                },
            ],
            "appStates": [
                {"appStateID": 2, "state": False},
                {"appStateID": 1, "speechMode": -1},
                {"appStateID": 3, "state": False},
            ],
        }

        hid_devices = [
            AirPlayHid.touch_hid_device(disp.width_pixels, disp.height_pixels, cls.MAIN_DISPLAY_UUID),
            AirPlayHid.knob_hid_device(cls.MAIN_DISPLAY_UUID),
            AirPlayHid.media_hid_device(cls.MAIN_DISPLAY_UUID),
            AirPlayHid.telephony_hid_device(cls.MAIN_DISPLAY_UUID),
        ]

        info = {
            "sourceVersion": config.source_version,
            "features": features,
            "statusFlags": 4,
            "model": config.model,
            "manufacturer": config.manufacturer,
            "deviceID": config.device_id,
            "bluetoothIDs": [config.bt_mac],
            "name": config.device_name,
            "rightHandDrive": False,
            "keepAliveLowPower": False,
            "keepAliveSendStatsAsBody": False,
            "modes": modes,
            "displays": displays,
            "hidDevices": hid_devices,
            "extendedFeatures": ["vocoderInfo", "enhancedRequestCarUI"],
        }

        if not config.disable_audio_output:
            info["audioLatencies"] = cls._audio_latencies()
            info["audioFormats"] = cls._audio_formats(config.entertainment_sample_rate, config.microphone)

        return info

    @classmethod
    def _audio_latencies(cls) -> list:
        def base(t: int, audio_type=None):
            d = {"type": t, "inputLatencyMicros": 0, "outputLatencyMicros": 0}
            if audio_type:
                d["audioType"] = audio_type
            return d

        return [
            base(100),
            base(100, "default"),
            base(100, "media"),
            base(100, "telephony"),
            base(100, "speechRecognition"),
            base(100, "alert"),
            base(101),
            base(101, "default"),
            base(102, "default"),
        ]

    @classmethod
    def _audio_formats(
        cls,
        entertainment_rate: int,
        microphone: bool,
        microphone_opus: Optional[bool] = None,
    ) -> list:
        def fmt(t: int, audio_type: str, output_fmt: int, input_fmt=None):
            d = {"type": t, "audioType": audio_type, "audioOutputFormats": output_fmt}
            if input_fmt is not None:
                d["audioInputFormats"] = input_fmt
            return d

        is48 = entertainment_rate == 48000
        pcm_voice = 0x3FC
        pcm = pcm_voice | (0xC000 if is48 else 0xC00)
        # PCM 8 kHz and 16 kHz, mono and stereo.
        speech = pcm & ~0x3C
        pcm_mono = 0x154 | (0x4000 if is48 else 0x400)
        opus = 0x70000000
        aac_lc = 0x800000 if is48 else 0x400000
        if microphone_opus is None:
            # Only offer Opus when the microphone uplink can actually encode it;
            # otherwise the iPhone may choose a codec we cannot send.
            try:
                from carplay.airplay.microphone import opus_encoding_available

                microphone_opus = opus_encoding_available()
            except Exception:
                microphone_opus = False
        pcm_input = pcm_mono if microphone else None
        wireless_input = (
            (pcm_mono | opus) if microphone and microphone_opus else pcm_input
        )

        return [
            fmt(100, "compatibility", pcm, pcm_input),
            fmt(101, "compatibility", pcm),
            fmt(100, "default", speech | opus, wireless_input),
            fmt(100, "alert", speech | opus),
            fmt(100, "media", pcm),
            fmt(100, "telephony", pcm_mono | opus, wireless_input),
            fmt(100, "speechRecognition", pcm_mono | opus, wireless_input),
            fmt(101, "default", speech | opus),
            fmt(102, "media", aac_lc),
        ]
