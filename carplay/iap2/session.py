"""
iAP2 Session Manager.
Coordinates link framing, identification, MFi authentication, and CarPlay session startup.
"""

import time
import threading
from typing import Callable, Optional, List, Dict
from carplay.iap2.messages import Iap2Messages, Iap2MessageId
from carplay.iap2.link_engine import Iap2LinkEngine
from carplay.iap2.now_playing import NowPlayingState
from carplay.iap2.artwork import ArtworkTransferReceiver
from carplay.utils import start_daemon_timer
from carplay.i18n import t


class StartSessionWatchdog:
    """
    Bounded startup attempts when no AirPlay TCP connection follows a
    successful wireless StartSession (DiPlay 0.2.12, #229).

    A deadline ends the attempt that received no AirPlay TCP connection and
    starts a bounded retry. Cancelled or superseded sessions cannot use an old
    timer to retry a newer connection.
    """

    def __init__(
        self,
        on_retry: Callable[[int], None],
        is_connected: Callable[[], bool],
        on_deadline: Optional[Callable[[int], None]] = None,
        deadline: float = 5.0,
        max_attempts: int = 3,
        schedule: Optional[Callable[[float, Callable[[], None]], None]] = None,
    ):
        self.on_retry = on_retry
        self.is_connected = is_connected
        self.on_deadline = on_deadline
        self.deadline = deadline
        self.max_attempts = max_attempts
        self._schedule = schedule or start_daemon_timer
        self._lock = threading.Lock()
        self._generation = 0
        self._attempts = 0

    @property
    def attempts(self) -> int:
        with self._lock:
            return self._attempts

    def arm(self) -> None:
        """Starts a new attempt window; older timers are superseded."""
        with self._lock:
            self._generation += 1
            self._attempts = 0
            generation = self._generation
        self._schedule(self.deadline, lambda: self._check(generation))

    def cancel(self) -> None:
        """Session ended/cancelled: stale timers can never retry a newer one."""
        with self._lock:
            self._generation += 1

    def _check(self, generation: int) -> None:
        with self._lock:
            if generation != self._generation:
                return
            if self.is_connected():
                return
            self._attempts += 1
            attempt = self._attempts
            exhausted = attempt >= self.max_attempts
        if self.on_deadline:
            self.on_deadline(attempt)
        if exhausted:
            return  # startup attempts are bounded
        self.on_retry(attempt)
        with self._lock:
            if generation != self._generation or self.is_connected():
                return
        self._schedule(self.deadline, lambda: self._check(generation))
from carplay.mfi.authenticator import MfiAuthenticator
from carplay.airplay.config import AirPlayConfig, AirPlayIdentity


class Iap2SessionManager:
    """
    Manages the complete iAP2 state machine over any bidirectional byte stream
    (USBMUX carkit service socket, or Bluetooth RFCOMM).
    """

    def __init__(
        self,
        send_raw_func: Callable[[bytes], None],
        mfi: MfiAuthenticator,
        airplay_config: AirPlayConfig,
        identity: AirPlayIdentity,
        transport_mode: str = "wired",
        carplay_usb_interface_number: int = 3,
        wired_addresses: Optional[List[str]] = None,
        wireless_params: Optional[dict] = None,
        bluetooth_mac: Optional[str] = None,
        wifi_ssid: Optional[str] = None,
        device_identifier: Optional[str] = None,
        on_carplay_ready: Optional[Callable[[], None]] = None,
        on_status: Optional[Callable[[str], None]] = None,
        on_now_playing: Optional[Callable[[dict], None]] = None,
        on_artwork: Optional[Callable[[int, Optional[bytes]], None]] = None,
        watchdog_schedule: Optional[Callable[[float, Callable[[], None]], None]] = None,
        watchdog_deadline: float = 5.0,
        watchdog_max_attempts: int = 3,
    ):
        self.send_raw = send_raw_func
        self.mfi = mfi
        self.config = airplay_config
        self.identity = identity
        self.transport_mode = transport_mode
        self.carplay_usb_interface_number = carplay_usb_interface_number
        self.wired_addresses = wired_addresses or []
        self.wireless_params = wireless_params
        self.bluetooth_mac = bluetooth_mac
        self.wifi_ssid = wifi_ssid
        self.device_identifier = device_identifier
        self.on_carplay_ready = on_carplay_ready
        self.on_status = on_status
        self.on_now_playing = on_now_playing
        self.on_artwork = on_artwork

        # Bounded artwork transfer receiver (DiPlay 0.2.12, #228): completed
        # transfers keep/replace the cover, confirmed failures clear it.
        self.artwork_transfers = ArtworkTransferReceiver()

        self.engine = Iap2LinkEngine(
            send_raw=self.send_raw,
            on_csm=self._handle_csm_message,
            on_file_transfer=self._handle_file_transfer,
        )

        self.is_identified = False
        self.is_authenticated = False
        self.carplay_available = False
        self.session_started = False
        self.now_playing = NowPlayingState()
        self.rtsp_connected = False
        # DiPlay 0.2.17 (#575): at most one minimal-identification retry
        # without newer optional messages for older iOS.
        self._ident_attempts = 0
        self._ident_minimal = False
        # Bounded retries when no AirPlay TCP connection follows StartSession.
        self.start_watchdog = StartSessionWatchdog(
            on_retry=self._retry_start_session,
            is_connected=lambda: bool(getattr(self, "rtsp_connected", False)),
            on_deadline=self._report_no_airplay_tcp,
            deadline=watchdog_deadline,
            max_attempts=watchdog_max_attempts,
            schedule=watchdog_schedule,
        )

    def log(self, msg: str):
        print(f"[iAP2] {msg}")
        if self.on_status:
            self.on_status(msg)

    def start(self):
        """Initiates link layer SYN and identification."""
        self.log(f"Establishing iAP2 link synchronization (SYN) for {self.transport_mode} transport...")
        self.engine.start_syn(wired=(self.transport_mode == "wired"))

    def feed_bytes(self, chunk: bytes):
        """Passes raw received bytes into the link engine."""
        was_sync = self.engine.synchronized
        self.engine.feed_bytes(chunk)

        # If we just became synchronized, schedule fallback in case phone doesn't send 0x1D00
        if not was_sync and self.engine.synchronized and not self.is_identified:
            self._schedule_identification_fallback()

    def _schedule_identification_fallback(self):
        import threading
        def fallback():
            time.sleep(1.0)
            if not self.is_identified and self.engine.synchronized:
                self.log(t("log.ident_after_sync"))
                self.send_identification()

        t = threading.Thread(target=fallback, daemon=True)
        t.start()

    def _handle_file_transfer(self, datagram: bytes):
        """Routes file-transfer session datagrams (artwork) to the bounded
        receiver and forwards completed transfers. Empty completions are
        confirmed failures and clear the stale image (None payload)."""
        outcome = self.artwork_transfers.accept(datagram)
        if outcome.completed is not None:
            transfer_id, payload = outcome.completed
            image = payload if payload else None
            if self.on_artwork:
                try:
                    self.on_artwork(transfer_id, image)
                except Exception as err:
                    self.log(f"[-] Error invoking on_artwork: {err}")
        return outcome.replies

    def send_identification(self, minimal: bool = False):
        """Sends 0x1D01 Identification Information message."""
        self._ident_attempts += 1
        self._ident_minimal = self._ident_minimal or minimal
        mode = "minimal" if self._ident_minimal else "full"
        self.log(t("log.sending_ident", mode_transport=self.transport_mode, iface=self.carplay_usb_interface_number, mode=mode))
        ident_bytes = Iap2Messages.identification(
            name=self.config.device_name,
            model=self.config.model,
            transport_mode=self.transport_mode,
            carplay_usb_interface_number=self.carplay_usb_interface_number,
            bluetooth_mac=self.bluetooth_mac,
            wifi_ssid=self.wifi_ssid,
            minimal=self._ident_minimal,
        )
        self.engine.send_csm(ident_bytes)

    def _handle_csm_message(self, csm: dict):
        msg_id = csm.get("message_id")
        params = csm.get("parameters", [])
        param_dict: Dict[int, bytes] = {p_id: p_data for p_id, p_data in params}

        if msg_id == Iap2MessageId.START_IDENTIFICATION:
            self.log(t("log.iphone_start_ident"))
            self.send_identification()

        elif msg_id == Iap2MessageId.IDENTIFICATION_ACCEPTED:
            self.is_identified = True
            self.log(t("log.ident_accepted_wait_mfi"))

        elif msg_id == Iap2MessageId.IDENTIFICATION_REJECTED:
            # DiPlay 0.2.17 (#575): older iOS reject the full set; retry
            # once without unsupported messages, then report the cause.
            if not self._ident_minimal and self._ident_attempts < 2:
                self.log(t("log.ident_rejected_retry"))
                self.send_identification(minimal=True)
            else:
                self.log("[-] Identification REJECTED by iPhone (0x1D03). Check configuration.")

        elif msg_id == Iap2MessageId.MFI_REQUEST_CERTIFICATE:
            self.log("[*] iPhone requested MFi Certificate (0xAA00)...")
            try:
                cert = self.mfi.read_certificate()
                resp = Iap2Messages.mfi_certificate_response(cert)
                self.engine.send_csm(resp)
                self.log(f"[+] Sent MFi Certificate ({len(cert)} bytes) to iPhone.")
            except Exception as e:
                self.log(f"[-] Error providing MFi certificate: {e}")

        elif msg_id == Iap2MessageId.MFI_REQUEST_CHALLENGE:
            self.log("[*] iPhone issued MFi Challenge (0xAA02)...")
            challenge_data = param_dict.get(0, b"")
            if len(challenge_data) == 32:
                try:
                    sig = self.mfi.sign_challenge(challenge_data)
                    resp = Iap2Messages.mfi_challenge_response(sig)
                    self.engine.send_csm(resp)
                    self.log("[+] Generated ECDSA P-256 signature and sent 0xAA03 response to iPhone.")
                except Exception as e:
                    self.log(f"[-] Error signing MFi challenge: {e}")
            else:
                self.log(f"[-] Invalid challenge size: {len(challenge_data)} bytes (expected 32).")

        elif msg_id == Iap2MessageId.MFI_AUTH_SUCCEEDED:
            self.is_authenticated = True
            self.log("[+] MFi Authentication SUCCEEDED (0xAA05)! iPhone accepted MFi signature.")
            # DiPlay / LIVI sequence (Iap2WiredControlClient.kt:53-56 / Iap2WirelessControlClient.kt:58-62):
            # Send power update only in wired mode (wireless accessories don't provide power).
            if self.transport_mode == "wired":
                pwr = Iap2Messages.power_update(current_ma=2400, charging=True)
                self.engine.send_csm(pwr)
            self.log(t("log.sending_subscriptions"))
            for sub in Iap2Messages.subscriptions():
                self.engine.send_csm(sub)
            self.log(t("log.subscriptions_sent"))
            if self.carplay_available:
                self.send_carplay_start_session()
            elif self.transport_mode == "wired":
                def _wired_fallback_start():
                    if not self.session_started and not self.engine.stopped:
                        self.log(t("log.wired_fallback"))
                        self.send_carplay_start_session()
                start_daemon_timer(3.0, _wired_fallback_start)

        elif msg_id == Iap2MessageId.MFI_AUTH_FAILED:
            self.log("[-] MFi Authentication FAILED (0xAA04). iPhone rejected signature/certificate.")

        elif msg_id == Iap2MessageId.REQUEST_ACCESSORY_WIFI_CONFIGURATION:
            self.log(t("log.iphone_requested_wifi"))
            self.send_accessory_wifi_configuration()

        elif msg_id == Iap2MessageId.DEVICE_TRANSPORT_IDENTIFIER:
            # DiPlay 0.2.12 / Iap2WirelessControlClient.kt:180-210
            # iPhone reports its BT/USB identifiers; resend 0x5703 Wi-Fi configuration
            self.log(t("log.iphone_transport_ids"))
            self.send_accessory_wifi_configuration()

        elif msg_id == Iap2MessageId.WIRELESS_CARPLAY_UPDATE:
            avail_bool = True
            if 0 in param_dict and len(param_dict[0]) >= 1:
                avail_bool = (param_dict[0][0] != 0)
            self.log(t("log.wireless_update", available=avail_bool))

        elif msg_id == Iap2MessageId.CARPLAY_AVAILABILITY:
            self.carplay_available = True
            self.log(f"[i] CarPlay Availability notification received (0x4300): {[(p[0], p[1].hex()) for p in params]}")
            # In DiPlay / LIVI: send answer on every availability notification;
            # do not gate it on the phone's advertised availability boolean or session_started state.
            if self.is_authenticated or self.transport_mode == "wired":
                self.send_carplay_start_session()

        elif msg_id == Iap2MessageId.NOW_PLAYING_UPDATE:
            changed = self.now_playing.update_from_csm_params(params)
            if changed:
                self.log(f"[NowPlaying] {self.now_playing.playback_status}: {self.now_playing.title or 'Unknown'} — {self.now_playing.artist or 'Unknown'}")
                if self.on_now_playing:
                    try:
                        self.on_now_playing(self.now_playing.to_dict())
                    except Exception as err:
                        self.log(f"[-] Error invoking on_now_playing: {err}")

    def send_accessory_wifi_configuration(self):
        """Sends 0x5703 AccessoryWiFiConfigurationInformation containing hotspot credentials."""
        if not self.wireless_params:
            self.log(t("log.no_wireless_params"))
            return
        bssid = self.wireless_params.get("bssid")
        if isinstance(bssid, str):
            try:
                bssid = bytes.fromhex(bssid.replace(":", ""))
            except Exception:
                bssid = None
        from carplay.utils.paths import default_car_name
        ssid = self.wireless_params.get("ssid") or self.wifi_ssid or default_car_name()
        passphrase = self.wireless_params.get("passphrase", "")
        ch = self.wireless_params.get("channel")
        channel = int(ch) if ch is not None else 0
        security_type = int(self.wireless_params.get("security_type", 2))
        frame = Iap2Messages.accessory_wifi_configuration(
            ssid=ssid,
            passphrase=passphrase,
            channel=channel,
            security_type=security_type,
            bssid=bssid,
        )
        self.engine.send_csm(frame)
        ch_desc = str(channel) if channel > 0 else "0 (auto/multibanda)"
        self.log(t("log.wifi_config_sent", ssid=ssid, channel=ch_desc, security=security_type, bssid=bssid.hex() if bssid else "None"))

    def send_carplay_start_session(self):
        """Sends 0x4301 CarPlay Start Session message to signal iPhone to connect AirPlay."""
        self.session_started = True
        self._dispatch_start_session()

        if self.on_status:
            self.on_status(t("status.carplay_cmd_sent"))

        if self.on_carplay_ready:
            self.on_carplay_ready()

        # Bounded watchdog (#229): a deadline ends an attempt that received no
        # AirPlay TCP connection and starts bounded retries.
        self.start_watchdog.arm()

    def _dispatch_start_session(self):
        """Builds and sends the 0x4301 CarPlayStartSession message only."""
        dev_id = self.device_identifier or getattr(self.config, "device_id", None) or getattr(self.identity, "device_id", None)
        if self.transport_mode == "wired":
            # Apple CarPlay wired specification requires single canonical link-local address fe80::2 on Linux
            import sys as _sys
            if _sys.platform.startswith("linux"):
                if self.wired_addresses:
                    wired_list = list(self.wired_addresses)
                    if "fe80::2" not in wired_list:
                        wired_list.insert(0, "fe80::2")
                else:
                    wired_list = ["fe80::2"]
            else:
                wired_list = list(self.wired_addresses) if self.wired_addresses else None
        else:
            wired_list = self.wired_addresses if self.wired_addresses else None

        # In wired mode, never transmit the wireless group (Param 1) in 0x4301.
        wireless_to_send = self.wireless_params if self.transport_mode != "wired" else None
        wireless_info = wireless_to_send.get("ip_addresses") if wireless_to_send else None
        addrs_str = f"wired={wired_list}, wireless={wireless_info}"
        self.log(f"[*] Sending 0x4301 CarPlayStartSession to iPhone (AirPlay port: {self.config.port}, devId={dev_id}, {addrs_str})...")
        csm = Iap2Messages.carplay_start_session(
            airplay_port=self.config.port,
            public_key=self.identity.public_key_hex,
            source_version=self.config.source_version,
            wired_addresses=wired_list,
            wireless_params=wireless_to_send,
            device_identifier=dev_id,
        )
        self.engine.send_csm(csm)
        self.log(t("log.start_session_dispatched"))

    def _report_no_airplay_tcp(self, attempt: int):
        if attempt == 1:
            import sys as _sys
            self.log(t("log.airplay_wait_checks"))
            self.log(t("log.check_unlock"))
            if _sys.platform.startswith("linux"):
                self.log(t("log.check_linux_internet"))
            else:
                self.log(t("log.check_windows_hotspot"))
                self.log(t("log.check_windows_autjoin"))
            self.log(t("log.check_carplay_settings"))

    def _retry_start_session(self, attempt: int):
        """The deadline ended an attempt with no AirPlay TCP connection: start
        the next bounded attempt. A superseded/cancelled session never reaches
        here (the watchdog generation guard rejects its timers)."""
        if not self.session_started or self.engine.stopped:
            return
        self.log(t("log.retry_no_tcp", attempt=attempt))
        self._dispatch_start_session()

    start_carplay_session = send_carplay_start_session

    def stop(self):
        """Stops the iAP2 session and resets state."""
        self.engine.synchronized = False
        self.is_identified = False
        self.is_authenticated = False
        self.carplay_available = False
        self.session_started = False
        self.rtsp_connected = False
        self.start_watchdog.cancel()
        self.engine.stop()
        self.now_playing.clear()
        self.artwork_transfers.clear()
        if self.on_now_playing:
            try:
                self.on_now_playing(self.now_playing.to_dict())
            except Exception:
                pass
