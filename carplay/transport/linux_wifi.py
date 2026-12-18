"""
Linux Wi-Fi and mDNS / Bonjour Service Advertiser & Active Controller Discovery for Apple CarPlay.
Publishes _airplay._tcp.local and actively scans for iPhone's _carplay-ctrl._tcp.local to send the
reverse activation probe (GET /ctrl-int/1/connect).
"""

import os
import re
import socket
import subprocess
import threading
import time
from typing import Optional, Callable, List
from zeroconf import Zeroconf, ServiceInfo, ServiceBrowser, ServiceListener
from carplay.airplay.config import AirPlayConfig, AirPlayIdentity
from carplay.transport.scan_pause import WifiScanPauseController, eligible


class CarPlayControlListener(ServiceListener):
    """
    Listens for the iPhone's CarPlay control service (_carplay-ctrl._tcp.local)
    and sends the activation probe.

    Discovery identity is the service instance (the iPhone), not each resolved
    address: on Same LAN an iPhone advertises several IPv4/IPv6 addresses for
    one controller (#223). Addresses are probed in order until one answers, and
    a lost reply leaves the record recoverable instead of blacklisted (#225).
    """

    def __init__(
        self,
        config: AirPlayConfig,
        on_iphone_found: Optional[Callable[[str, int], None]] = None,
        probe_func: Optional[Callable[[str, int], bool]] = None,
        max_attempts: int = 3,
        threaded: bool = True,
    ):
        self.config = config
        self.on_iphone_found = on_iphone_found
        self._probe = probe_func or self.send_connect_probe
        self.max_attempts = max_attempts
        self.threaded = threaded
        self.seen_hosts = set()  # identities whose probe succeeded
        self._lock = threading.Lock()
        self._addresses: dict = {}  # identity -> [(addr, port), ...]
        self._attempts: dict = {}  # identity -> probe rounds started
        self._pending_info = set()  # records whose info fetch was lost

    def add_service(self, zc: Zeroconf, type_: str, name: str) -> None:
        info = zc.get_service_info(type_, name)
        if not info:
            # Lost reply: keep the record so update_service/retry_pending can
            # recover it instead of dropping this iPhone forever.
            with self._lock:
                self._pending_info.add(name)
            return
        self._register(name, info)

    def update_service(self, zc: Zeroconf, type_: str, name: str) -> None:
        with self._lock:
            if name in self._addresses:
                return
        info = zc.get_service_info(type_, name)
        if info:
            with self._lock:
                self._pending_info.discard(name)
            self._register(name, info)

    def remove_service(self, zc: Zeroconf, type_: str, name: str) -> None:
        pass

    def retry_pending(self, zc: Zeroconf, type_: str) -> None:
        """Re-attempts discovery records whose info fetch was lost."""
        with self._lock:
            pending = list(self._pending_info)
        for name in pending:
            info = zc.get_service_info(type_, name)
            if info:
                with self._lock:
                    self._pending_info.discard(name)
                self._register(name, info)

    def _register(self, name: str, info) -> None:
        addresses = [(addr, info.port) for addr in info.parsed_addresses()]
        with self._lock:
            self._addresses[name] = addresses
            attempts = self._attempts.get(name, 0)
            if name in self.seen_hosts or attempts >= self.max_attempts:
                return
            self._attempts[name] = attempts + 1
        if self.threaded:
            threading.Thread(
                target=self._probe_identity,
                args=(name, addresses),
                daemon=True,
                name="CarPlay-ProbeThread",
            ).start()
        else:
            self._probe_identity(name, addresses)

    def _probe_identity(self, name: str, addresses) -> None:
        """One probe round per controller identity: the first address that
        answers wins, so a multi-address Same LAN record is one connection."""
        for addr, port in addresses:
            if self._probe(addr, port):
                with self._lock:
                    self.seen_hosts.add(name)
                if self.on_iphone_found:
                    self.on_iphone_found(addr, port)
                return
        # Lost replies stay recoverable: a later record refresh may probe again.

    def send_connect_probe(self, host: str, port: int) -> bool:
        """
        Sends the reverse activation probe GET /ctrl-int/1/connect to the iPhone.
        This signals the iPhone's CarKit daemon to initiate the CarPlay AirPlay connection.
        """
        clean_device_id = self.config.device_id.replace(":", "").upper()
        host_header = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"

        request = (
            f"GET /ctrl-int/1/connect HTTP/1.1\r\n"
            f"Host: {host_header}\r\n"
            f"User-Agent: AirPlay/{self.config.source_version}\r\n"
            f"AirPlay-Receiver-Device-ID: {clean_device_id}\r\n"
            f"Connection: close\r\n\r\n"
        )

        for attempt in range(2):
            try:
                # Support both IPv4 and IPv6
                family = socket.AF_INET6 if ":" in host else socket.AF_INET
                with socket.socket(family, socket.SOCK_STREAM) as s:
                    s.settimeout(1.5)
                    s.connect((host, port))
                    s.sendall(request.encode("ascii"))
                    resp = s.recv(1024)
                    first_line = resp.decode("ascii", errors="ignore").split("\r\n")[0]
                    print(f"[Bonjour] Probe to iPhone ({host}:{port}) -> {first_line}")
                    return True
            except Exception as e:
                if attempt == 1:
                    print(f"[Bonjour] Sonda a {host}:{port} no respondió: {e}")
                time.sleep(0.3)

        return False


class CarPlayBonjourAdvertiser:
    SERVICE_TYPE = "_airplay._tcp.local."
    CTRL_SERVICE_TYPE = "_carplay-ctrl._tcp.local."

    def __init__(self, config: AirPlayConfig, identity: AirPlayIdentity, on_iphone_found: Optional[Callable] = None):
        self.config = config
        self.identity = identity
        self.on_iphone_found = on_iphone_found
        self.zeroconf: Optional[Zeroconf] = None
        self.service_info: Optional[ServiceInfo] = None
        self.browser: Optional[ServiceBrowser] = None
        self.listener: Optional[CarPlayControlListener] = None
        self.registered_ips = set()

    def _create_service_info(self, ip_bytes_list) -> ServiceInfo:
        service_name = f"{self.config.device_name}.{self.SERVICE_TYPE}"
        txt_properties = {
            "txtvers": "1",
            "deviceid": self.config.device_id,
            "features": "0x44540380,0x61",
            "flags": "0x4",
            "model": self.config.model,
            "srcvers": self.config.source_version,
            "protovers": "1.1",
            "pi": self.identity.pairing_id,
            "pk": self.identity.public_key_hex,
        }
        return ServiceInfo(
            type_=self.SERVICE_TYPE,
            name=service_name,
            addresses=ip_bytes_list,
            port=self.config.port,
            properties=txt_properties,
            server=f"{socket.gethostname()}.local.",
        )

    def start(self, ip_address: Optional[str] = None):
        """Publishes the AirPlay mDNS service and starts scanning for iPhones."""
        if not ip_address:
            try:
                s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                s.connect(("8.8.8.8", 80))
                ip_address = s.getsockname()[0]
                s.close()
            except Exception:
                ip_address = "127.0.0.1"

        self.registered_ips.add(ip_address)
        self._restart_zeroconf()

    def register_interface_ip(self, new_ip: str, allowed_subnets=None, *, exclusive: bool = False):
        """
        Dynamically registers and advertises the AirPlay service on a new network interface
        (e.g., USB NCM Ethernet or Hotspot subnet).

        Unrelated addresses are rejected: link-local APIPA (169.254/16) never
        serves a phone, and when hotspot subnets are given, an address outside
        them is an unrelated hotspot/bridge interface (#223, #229).

        ``exclusive`` is used by the Windows own-hotspot path, whose ICS subnet
        is not the Linux 10.42.0.0/24: only the hotspot address is advertised.
        Linux callers leave it false.
        """
        if not new_ip or new_ip in self.registered_ips:
            return
        if new_ip.startswith("169.254."):
            print(f"[Bonjour] Descartando dirección APIPA no utilizable: {new_ip}")
            return
        if allowed_subnets:
            import ipaddress
            try:
                addr = ipaddress.IPv4Address(new_ip)
                if not any(addr in ipaddress.IPv4Network(s) for s in allowed_subnets):
                    print(f"[Bonjour] Interfaz hotspot ajena descartada: {new_ip}")
                    return
            except Exception:
                print(f"[Bonjour] Dirección inválida descartada: {new_ip}")
                return

        if exclusive or is_hotspot_bridge_address(new_ip):
            # When registering the car hotspot IP (e.g. 10.42.0.1), make it the exclusive
            # advertised address so connected iPhones are not misdirected to unroutable upstream IPs.
            self.registered_ips = {new_ip}
        else:
            if new_ip in self.registered_ips:
                return
            self.registered_ips.add(new_ip)
            if not new_ip.startswith("127.") and not new_ip.startswith("169.254."):
                self.registered_ips.discard("127.0.0.1")
        print(f"[Bonjour] Registrando servicio CarPlay en la IP: {new_ip}")
        try:
            self._restart_zeroconf()
        except Exception as e:
            print(f"[Bonjour] Error al re-anunciar en {new_ip}: {e}")

    def _restart_zeroconf(self):
        """Restarts Zeroconf bound to all registered interface IPs to ensure multicast delivery."""
        if self.browser:
            try:
                self.browser.cancel()
            except Exception:
                pass
            self.browser = None

        if self.zeroconf:
            if self.service_info:
                try:
                    self.zeroconf.unregister_service(self.service_info)
                except Exception:
                    pass
            try:
                self.zeroconf.close()
            except Exception:
                pass
            self.zeroconf = None

        valid_ips = [ip for ip in self.registered_ips if not ip.startswith("127.") and not ip.startswith("169.254.")]
        if not valid_ips:
            valid_ips = list(self.registered_ips)

        ifaces = list(valid_ips)
        try:
            self.zeroconf = Zeroconf(interfaces=ifaces)
        except Exception:
            self.zeroconf = Zeroconf()

        all_addrs = [socket.inet_aton(ip) for ip in valid_ips if ":" not in ip]
        self.service_info = self._create_service_info(all_addrs)
        self.zeroconf.register_service(self.service_info)
        print(f"[Bonjour] Publicando {self.service_info.name} en {ifaces}:{self.config.port}")

        self.listener = CarPlayControlListener(self.config, self.on_iphone_found)
        self.browser = ServiceBrowser(self.zeroconf, self.CTRL_SERVICE_TYPE, self.listener)
        print(f"[Bonjour] Escaneando '{self.CTRL_SERVICE_TYPE}' en todas las interfaces...")

    def trigger_probe(self, host: str, port: int = 5000) -> bool:
        """Manual trigger to probe an iPhone at a known IP address."""
        if self.listener:
            return self.listener.send_connect_probe(host, port)
        return False

    def trigger_probe_all(self, host: str, ports: Optional[List[int]] = None) -> bool:
        """Probes an iPhone across standard CarPlay control ports (5000, 7000, 51000)."""
        if ports is None:
            ports = [5000, 7000, 51000]
        for p in ports:
            if self.trigger_probe(host, p):
                return True
        return False

    def stop(self):
        if self.browser:
            self.browser.cancel()
            self.browser = None
        if self.zeroconf:
            if self.service_info:
                try:
                    self.zeroconf.unregister_service(self.service_info)
                except Exception:
                    pass
            try:
                self.zeroconf.close()
            except Exception:
                pass
            self.zeroconf = None


class HotspotStartResult:
    """Outcome of an automatic hotspot start attempt."""

    STARTED = "started"
    ALREADY_ACTIVE = "already_active"
    UNSUPPORTED = "unsupported"
    FAILED = "failed"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"

    def __init__(self, status: str, detail: str = "", channel: int = 0):
        self.status = status
        self.detail = detail
        self.channel = channel

    def __repr__(self):
        return f"HotspotStartResult({self.status!r}, {self.detail!r}, channel={self.channel})"

    @property
    def ok(self) -> bool:
        return self.status in (self.STARTED, self.ALREADY_ACTIVE)


def is_hotspot_bridge_address(ip: str, subnet: str = "10.42.0.0/24") -> bool:
    """True when the address belongs to the expected hotspot subnet."""
    import ipaddress
    try:
        return ipaddress.IPv4Address(ip) in ipaddress.IPv4Network(subnet)
    except Exception:
        return False


def select_hotspot_interface(candidates, ipv4_by_iface, subnet: str = "10.42.0.0/24"):
    """
    Picks the car-hotspot interface among candidates and rejects unrelated
    hotspot interfaces (upstream station or other-bridge addresses), so a
    random Ethernet/upstream address is never accepted as the hotspot (#229).
    """
    for iface in candidates:
        ip = ipv4_by_iface.get(iface) if hasattr(ipv4_by_iface, "get") else ipv4_by_iface(iface)
        if ip and is_hotspot_bridge_address(ip, subnet):
            return iface
    return None


class LinuxWifiScanControl:
    """
    Local shell backend for the Wi-Fi scan pause (DiPlay 0.2.12, #225).

    Like DiPlay's authorized adb call, the command must be advertised by the
    platform (wpa_cli present) and the shell result must be successful; when
    the tool cannot be resolved, scans are left alone.
    """

    def __init__(self, iface: str, runner=None, which=None):
        self.iface = iface
        self._runner = runner or LinuxHotspotManager._default_runner
        self._which = which or (lambda name: __import__("shutil").which(name))

    def transaction_code(self) -> Optional[int]:
        return 1 if self._which("wpa_cli") else None

    def set_enabled(self, code: int, enabled: bool) -> bool:
        """Pauses the periodic station scans (long interval) or restores the
        firmware default. A lost/failed shell reply is not success."""
        interval = "10" if enabled else "3600"
        try:
            rc, out = self._runner(["wpa_cli", "-i", self.iface, "SET", "scan_interval", interval])
            return rc == 0 and "OK" in (out or "")
        except Exception:
            return False


class LinuxHotspotManager:
    """Helper to start/stop a 5 GHz Wi-Fi hotspot on Linux using NetworkManager (nmcli).

    The automatic fallback (DiPlay 0.2.12, #235) only reports success when the
    platform advertises the command, the shell result is successful, and AP
    readiness is actually observed, with deadline/cancellation protection and
    correct platform-state precedence.
    """

    DEFAULT_SUBNET = "10.42.0.0/24"

    @staticmethod
    def _default_runner(cmd):
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=8)
            output = res.stdout if res.stdout else res.stderr
            return res.returncode, (output or "").strip()
        except Exception as e:
            return 1, str(e)

    @staticmethod
    def advertised_commands(which=None) -> bool:
        """Firmware/platform-advertised support: the hotspot command must exist."""
        which = which or (lambda name: __import__("shutil").which(name))
        return bool(which("nmcli"))

    @staticmethod
    def platform_state(iface: str, runner=None) -> str:
        """Reads the platform's own device state (e.g. 'activated', 'unavailable')."""
        runner = runner or LinuxHotspotManager._default_runner
        try:
            code, out = runner(["nmcli", "-t", "-f", "GENERAL.STATE", "device", "show", iface])
            if code != 0:
                return "unknown"
            val = out.split(":")[-1].strip().lower()
            if any(k in val for k in ("100", "connect", "activat", "conectad")):
                return "activated"
            return val
        except Exception:
            return "unknown"

    @staticmethod
    def is_ap_mode(iface: str, runner=None) -> bool:
        """
        Determines whether the interface is actively operating in AP (Access Point) mode.
        Station/managed mode (connected to an external Wi-Fi router) returns False.
        """
        runner = runner or LinuxHotspotManager._default_runner
        # 1. Query iw dev <iface> info
        try:
            code, out = runner(["iw", "dev", iface, "info"])
            if code == 0 and out:
                if re.search(r"\btype\s+AP\b", out, re.IGNORECASE):
                    return True
                if re.search(r"\btype\s+(managed|station|client)\b", out, re.IGNORECASE):
                    return False
        except Exception:
            pass

        # 2. Query NetworkManager active connection mode on this device
        try:
            code, out = runner(["nmcli", "-t", "-f", "DEVICE,TYPE,STATE,CONNECTION", "device"])
            if code == 0 and out:
                for line in out.splitlines():
                    parts = line.strip().split(":")
                    if len(parts) >= 4 and parts[0] == iface and parts[1].lower() == "wifi":
                        conn_name = parts[3]
                        if not conn_name or conn_name == "--":
                            continue
                        c_code, c_out = runner(["nmcli", "-t", "-f", "802-11-wireless.mode", "connection", "show", conn_name])
                        if c_code == 0 and c_out:
                            val = c_out.split(":")[-1].strip().lower()
                            if val == "ap":
                                return True
                            if val in ("infrastructure", "station", "client", "adhoc", "mesh"):
                                return False
        except Exception:
            pass

        # 3. Check if interface has an IP in the standard hotspot subnet (10.42.0.0/24)
        ip = LinuxHotspotManager.get_interface_ipv4(iface, runner)
        if ip and is_hotspot_bridge_address(ip):
            return True

        return False

    @classmethod
    def observe_ap_ready(cls, iface: str, runner=None, desired_channel: Optional[int] = None) -> bool:
        """
        Observes real AP readiness.
        Requires:
        1. Interface is operating in AP mode (not station/managed).
        2. Interface has a valid IPv4 address assigned (not link-local 169.254.x.x).
        3. Operating channel is 5 GHz (channel > 14); 2.4 GHz is never accepted for CarPlay.
        """
        runner = runner or cls._default_runner
        if not cls.is_ap_mode(iface, runner):
            return False
        ip = cls.get_interface_ipv4(iface, runner)
        if not ip or ip.startswith("169.254."):
            return False
        curr_ch = cls.get_interface_channel(iface, runner)
        if curr_ch and curr_ch <= 14:
            # CarPlay strictly requires 5 GHz; 2.4 GHz is rejected
            return False
        if desired_channel and desired_channel > 14 and curr_ch and curr_ch != desired_channel:
            return False
        return True

    @staticmethod
    def get_supported_channels(iface: str, runner=None) -> List[int]:
        """
        Queries the wireless device (via `iw phy` or `iw list`) to return a list
        of supported channels where AP mode can operate (excluding disabled channels
        and radar/DFS channels).
        """
        runner = runner or LinuxHotspotManager._default_runner
        supported = []

        phy_name = None
        try:
            phy_link = f"/sys/class/net/{iface}/phy80211/name"
            if os.path.exists(phy_link):
                with open(phy_link, "r") as f:
                    phy_name = f.read().strip()
        except Exception:
            pass

        cmds = []
        if phy_name:
            cmds.append(["iw", "phy", phy_name, "info"])
        cmds.extend([["iw", "phy", "info"], ["iw", "list"]])

        out = None
        for cmd in cmds:
            try:
                code, res = runner(cmd)
                if code == 0 and res and ("Frequencies:" in res or "MHz [" in res):
                    out = res
                    break
            except Exception:
                pass

        if out:
            for line in out.splitlines():
                if "MHz [" in line:
                    lower = line.lower()
                    if "disabled" in lower or "radar detection" in lower:
                        continue
                    m = re.search(r"\[(\d+)\]", line)
                    if m:
                        ch = int(m.group(1))
                        if ch not in supported:
                            supported.append(ch)

        return supported

    @classmethod
    def get_candidate_channels(
        cls,
        requested_channel: Optional[int] = 0,
        iface: str = "wlan0",
        runner=None,
    ) -> List[int]:
        """
        Builds an ordered list of candidate Wi-Fi channels to try.
        CarPlay wireless strictly requires 5 GHz Wi-Fi (802.11a/n/ac);
        2.4 GHz channels are NEVER included or attempted.

        Prioritizes:
        1. Requested channel (e.g. 48, 149, 100).
        2. High 5 GHz channels (149, 100, 153, 104, 157, 108, 161...) if a low channel fails.
        3. Low non-DFS 5 GHz channels (48, 44, 40, 36).
        4. Auto 5 GHz (0).
        Channels physically supported by the adapter are prioritized.
        """
        runner = runner or cls._default_runner
        supported = cls.get_supported_channels(iface, runner)

        # High 5 GHz channels (U-NII-3 and U-NII-2C)
        standard_high_5g = [149, 100, 153, 104, 157, 108, 161, 112, 116, 120, 124, 128, 132, 136, 140, 144, 165]
        # Low non-DFS 5 GHz channels (U-NII-1)
        standard_low_5g = [48, 44, 40, 36]

        req = requested_channel if requested_channel is not None else 0
        if 0 < req <= 14:
            # 2.4 GHz is never supported for CarPlay; treat as auto
            req = 0

        candidates = []

        if req > 14:
            # Requested channel first, then the remaining 5 GHz bands.
            candidates.append(req)
            for ch in standard_high_5g + standard_low_5g:
                if ch not in candidates:
                    candidates.append(ch)
        else:
            # Auto (0): try 48 first; if it fails, try high channels (149, 100...) immediately, then low channels
            candidates = [48, 149, 100, 44, 153, 104, 40, 157, 108, 36, 161, 112, 116, 120, 124, 128, 132, 136, 140, 144, 165]

        # Always append Auto 5 GHz (0) at the end
        if 0 not in candidates:
            candidates.append(0)

        # STRICT ENFORCEMENT: Never include any 2.4 GHz channel
        candidates = [c for c in candidates if c == 0 or c > 14]

        if supported:
            # Filter and prioritize supported 5 GHz channels
            sup_5g = [c for c in supported if c > 14]
            in_sup = [c for c in candidates if c in sup_5g or c == 0]
            not_in_sup = [c for c in candidates if c not in sup_5g and c != 0]
            candidates = in_sup + not_in_sup

        return candidates

    @staticmethod
    def ensure_regulatory_domain(runner=None, domain: Optional[str] = None) -> Optional[str]:
        """Pins the Wi-Fi regulatory domain when the system has none.

        Returns the applied domain, or None when the system already has a
        country, the value is empty/disabled, or `iw` cannot report/set it.
        ``CARPLAY_WIFI_REGDOMAIN`` overrides the Spain default; setting it to
        an empty string leaves the kernel configuration untouched.
        """
        if domain is None:
            env_value = os.environ.get("CARPLAY_WIFI_REGDOMAIN")
            domain = "ES" if env_value is None else env_value
        target = (domain or "").strip().upper()
        if not target:
            return None
        runner = runner or LinuxHotspotManager._default_runner
        try:
            code, out = runner(["iw", "reg", "get"])
        except Exception:
            return None
        if code != 0 or not out or "country 00" not in out.lower():
            return None
        try:
            set_code, _ = runner(["iw", "reg", "set", target])
        except Exception:
            return None
        return target if set_code == 0 else None

    @classmethod
    def start_hotspot(
        cls,
        ssid: str,
        password: str,
        iface: str = "wlan0",
        *,
        channel: int = 0,
        candidate_channels: Optional[List[int]] = None,
        runner=None,
        observe=None,
        platform_state=None,
        advertised=None,
        deadline_s: float = 15.0,
        cancel_event=None,
        clock=None,
        sleep=None,
        log=print,
        scan_pause: Optional[WifiScanPauseController] = None,
        scan_owner=None,
        wireless_backend: str = "hotspot",
    ) -> HotspotStartResult:
        runner = runner or cls._default_runner
        platform_state = platform_state or (lambda i: cls.platform_state(i, runner))
        advertised = advertised or cls.advertised_commands
        clock = clock or time.monotonic
        sleep = sleep or time.sleep

        # 1. The platform must advertise the command at all.
        if not advertised():
            return HotspotStartResult(HotspotStartResult.UNSUPPORTED, "nmcli no disponible en esta plataforma")

        # 2. Platform state has precedence: never fight the platform.
        state = platform_state(iface)
        if state in ("unavailable", "unmanaged", "rfkill"):
            return HotspotStartResult(HotspotStartResult.FAILED, f"estado de plataforma '{state}' en {iface}")

        if state == "activated":
            if observe is not None:
                if observe(iface):
                    log(f"[Hotspot] AP ya activo en {iface}; no se inicia otro (prioridad al estado de plataforma).")
                    cls._acquire_scan_pause(scan_pause, scan_owner, wireless_backend, log)
                    return HotspotStartResult(HotspotStartResult.ALREADY_ACTIVE, iface)
            else:
                if cls.observe_ap_ready(iface, runner, desired_channel=channel):
                    log(f"[Hotspot] AP ya activo en {iface}; no se inicia otro (prioridad al estado de plataforma).")
                    cls._acquire_scan_pause(scan_pause, scan_owner, wireless_backend, log)
                    curr_ch = cls.get_interface_channel(iface, runner)
                    return HotspotStartResult(HotspotStartResult.ALREADY_ACTIVE, iface, channel=curr_ch)

        # 3. Build candidate channels to test
        if candidate_channels:
            candidates = list(candidate_channels)
        else:
            candidates = cls.get_candidate_channels(requested_channel=channel, iface=iface, runner=runner)
        if not candidates:
            candidates = [channel if channel else 0]

        deadline = clock() + deadline_s
        last_err = ""
        any_cmd_succeeded = False

        # Pin a 5 GHz regulatory domain only when the system has none. The
        # reference install is in Spain, so ES is the default, but the country
        # must be overridable: CARPLAY_WIFI_REGDOMAIN=US (empty disables it).
        cls.ensure_regulatory_domain(runner)

        # Ensure firewall / iptables does not drop incoming DHCP/AirPlay on the AP interface
        try:
            runner(["iptables", "-I", "INPUT", "-i", iface, "-j", "ACCEPT"])
            runner(["iptables", "-I", "FORWARD", "-i", iface, "-j", "ACCEPT"])
        except Exception:
            pass

        for cand_ch in candidates:
            if cancel_event is not None and cancel_event.is_set():
                return HotspotStartResult(HotspotStartResult.CANCELLED, "inicio cancelado")

            if 0 < cand_ch <= 14:
                continue

            remaining = deadline - clock()
            if remaining <= 0:
                break

            band = "a"
            ch_str = str(cand_ch) if cand_ch != 0 else ""
            ch_label = f"canal {cand_ch} (5 GHz)" if cand_ch != 0 else "canal auto (5 GHz)"

            # Configure Hotspot profile in NetworkManager with AP mode and DHCP shared
            mod_cmd = [
                "nmcli", "connection", "modify", "Hotspot",
                "802-11-wireless.mode", "ap",
                "802-11-wireless.ssid", ssid,
                "802-11-wireless.band", band,
                "wifi-sec.key-mgmt", "wpa-psk",
                "wifi-sec.psk", password,
                "ipv4.method", "shared",
                "ipv4.addresses", "10.42.0.1/24",
                "ipv6.method", "ignore",
            ]
            if ch_str:
                mod_cmd.extend(["802-11-wireless.channel", ch_str])
            else:
                mod_cmd.extend(["802-11-wireless.channel", ""])

            code, err = runner(mod_cmd)
            if code == 0:
                any_cmd_succeeded = True
                runner(["nmcli", "connection", "down", "Hotspot"])
                up_code, up_err = runner(["nmcli", "connection", "up", "Hotspot", "ifname", iface])
                if up_code != 0:
                    up_code, up_err = runner(["nmcli", "connection", "up", "Hotspot"])
                if up_code == 0:
                    code = 0
                else:
                    code, err = up_code, up_err
                    last_err = err
            else:
                last_err = err
                create_cmd = ["nmcli", "device", "wifi", "hotspot", "ifname", iface, "ssid", ssid, "password", password]
                c_code, c_err = runner(create_cmd)
                if c_code != 0 and any(w in c_err.lower() for w in ("already exists", "ya existe", "failed")):
                    runner(["nmcli", "connection", "delete", "Hotspot"])
                    c_code, c_err = runner(create_cmd)
                if c_code == 0:
                    any_cmd_succeeded = True
                    runner(mod_cmd)
                    runner(["nmcli", "connection", "down", "Hotspot"])
                    up_code, up_err = runner(["nmcli", "connection", "up", "Hotspot"])
                    if up_code == 0:
                        code = 0
                    else:
                        code, err = up_code, up_err
                        last_err = err
                else:
                    last_err = c_err

            if code != 0:
                log(f"[Hotspot] Fallo al activar {ch_label} en {iface}: {err}. Probando siguiente canal...")
                continue

            # Check observed readiness on this candidate
            cand_deadline = clock() + min(3.0, max(0.5, remaining))
            is_ready = False
            while clock() < cand_deadline:
                if cancel_event is not None and cancel_event.is_set():
                    return HotspotStartResult(HotspotStartResult.CANCELLED, "inicio cancelado")
                check_ready = observe(iface) if observe is not None else cls.observe_ap_ready(iface, runner, desired_channel=cand_ch)
                if check_ready:
                    is_ready = True
                    break
                sleep(0.5)

            if is_ready:
                active_ch = cls.get_interface_channel(iface, runner) or cand_ch
                log(f"[Hotspot] AP listo y observado en {iface} (SSID {ssid}, Canal {active_ch}).")
                cls._acquire_scan_pause(scan_pause, scan_owner, wireless_backend, log)
                return HotspotStartResult(HotspotStartResult.STARTED, iface, channel=active_ch)
            else:
                log(f"[Hotspot] {ch_label} no confirmó operatividad AP en {iface}. Probando siguiente canal...")
                try:
                    runner(["nmcli", "connection", "down", "Hotspot"])
                except Exception:
                    pass

        if cancel_event is not None and cancel_event.is_set():
            return HotspotStartResult(HotspotStartResult.CANCELLED, "inicio cancelado")

        if any_cmd_succeeded:
            return HotspotStartResult(HotspotStartResult.TIMEOUT, f"AP no observado en {iface} antes del plazo")
        return HotspotStartResult(HotspotStartResult.FAILED, last_err or f"nmcli devolvió {code}")

    @staticmethod
    def find_wifi_interface(preferred: Optional[str] = None, runner=None) -> str:
        """
        Discovers the primary Wi-Fi interface on Linux.
        If preferred is provided and valid, returns it; otherwise queries nmcli,
        sysfs (/sys/class/net), or iw dev, falling back to 'wlan0'.
        """
        if preferred and preferred != "auto":
            return preferred
        runner = runner or LinuxHotspotManager._default_runner

        # 1. Check nmcli device table
        try:
            code, out = runner(["nmcli", "-t", "-f", "DEVICE,TYPE", "device"])
            if code == 0 and out:
                for line in out.splitlines():
                    parts = line.strip().split(":")
                    if len(parts) >= 2 and parts[1].lower() == "wifi":
                        return parts[0]
        except Exception:
            pass

        # 2. Check sysfs
        try:
            import os
            net_dir = "/sys/class/net"
            if os.path.isdir(net_dir):
                for dev in sorted(os.listdir(net_dir)):
                    if os.path.isdir(os.path.join(net_dir, dev, "wireless")) or \
                       os.path.isdir(os.path.join(net_dir, dev, "phy80211")):
                        return dev
        except Exception:
            pass

        # 3. Check iw dev
        try:
            code, out = runner(["iw", "dev"])
            if code == 0 and out:
                for line in out.splitlines():
                    line = line.strip()
                    if line.startswith("Interface "):
                        return line.split()[1]
        except Exception:
            pass

        return "wlan0"

    @staticmethod
    def get_interface_ipv4(iface: str, runner=None) -> Optional[str]:
        """
        Retrieves the current IPv4 address assigned to a network interface (e.g. 10.42.0.1).
        """
        runner = runner or LinuxHotspotManager._default_runner
        try:
            from carplay.utils.platform import get_ipv4_of_interface
            found = get_ipv4_of_interface(iface)
            if found and not found.startswith("169.254."):
                return found
        except Exception:
            pass

        try:
            code, out = runner(["ip", "-4", "addr", "show", iface])
            if code == 0 and out:
                import re
                m = re.search(r"inet\s+(\d+\.\d+\.\d+\.\d+)", out)
                if m and not m.group(1).startswith("169.254."):
                    return m.group(1)
        except Exception:
            pass
        return None

    @staticmethod
    def freq_to_channel(freq_mhz: int) -> Optional[int]:
        """Converts frequency in MHz to Wi-Fi channel number."""
        if freq_mhz == 2484:
            return 14
        if 2412 <= freq_mhz <= 2472:
            return (freq_mhz - 2412) // 5 + 1
        if 5170 <= freq_mhz <= 5825:
            return (freq_mhz - 5170) // 5 + 34
        return None

    @staticmethod
    def get_interface_channel(iface: str, runner=None) -> int:
        """
        Reads the real, currently operating Wi-Fi channel of the interface (e.g. 1, 6, 11, 36, 40).
        Returns 0 if unknown (signaling the iPhone to perform an all-channel scan).
        """
        runner = runner or LinuxHotspotManager._default_runner
        # 1. Try `iw dev <iface> info`
        try:
            code, out = runner(["iw", "dev", iface, "info"])
            if code == 0 and out:
                m = re.search(r"channel\s+(\d+)", out, re.IGNORECASE)
                if m:
                    return int(m.group(1))
        except Exception:
            pass

        # 2. Try `iwconfig <iface>`
        try:
            code, out = runner(["iwconfig", iface])
            if code == 0 and out:
                m = re.search(r"Channel[:=\s]+(\d+)", out, re.IGNORECASE)
                if m:
                    return int(m.group(1))
                m_freq = re.search(r"Frequency[:=\s]+(\d+\.?\d*)\s*GHz", out, re.IGNORECASE)
                if m_freq:
                    ch = LinuxHotspotManager.freq_to_channel(int(float(m_freq.group(1)) * 1000))
                    if ch:
                        return ch
        except Exception:
            pass

        # 3. Try `iwlist <iface> channel`
        try:
            code, out = runner(["iwlist", iface, "channel"])
            if code == 0 and out:
                m = re.search(r"Current Frequency:.*\(Channel\s+(\d+)\)", out, re.IGNORECASE)
                if m:
                    return int(m.group(1))
        except Exception:
            pass

        # 4. Try NetworkManager active access point channel
        try:
            code, out = runner(["nmcli", "-t", "-f", "IN-USE,SSID,CHAN", "device", "wifi"])
            if code == 0 and out:
                for line in out.splitlines():
                    if line.startswith("*"):
                        parts = line.split(":")
                        if len(parts) >= 3 and parts[2].isdigit():
                            return int(parts[2])
        except Exception:
            pass

        # 5. Try NetworkManager configured channel on Hotspot connection
        try:
            code, out = runner(["nmcli", "-t", "-f", "802-11-wireless.channel", "connection", "show", "Hotspot"])
            if code == 0 and out:
                val = out.split(":")[-1].strip()
                if val.isdigit() and int(val) > 0:
                    return int(val)
        except Exception:
            pass

        return 0

    @staticmethod
    def get_interface_mac(iface: str) -> Optional[str]:
        """Reads hardware MAC address (BSSID) of the Wi-Fi adapter from sysfs."""
        path = f"/sys/class/net/{iface}/address"
        if os.path.isfile(path):
            try:
                with open(path, "r") as f:
                    mac = f.read().strip().upper()
                    if re.match(r"^([0-9A-F]{2}:){5}[0-9A-F]{2}$", mac) and mac != "00:00:00:00:00:00":
                        return mac
            except Exception:
                pass
        return None

    @staticmethod
    def _acquire_scan_pause(scan_pause, scan_owner, wireless_backend, log) -> None:
        """Pauses station scans for an eligible wireless session (#225)."""
        if scan_pause is None or scan_owner is None or not eligible(wireless_backend):
            return
        try:
            if scan_pause.pause(scan_owner):
                log("[Hotspot] Escaneo Wi-Fi en pausa durante la sesión inalámbrica.")
        except Exception as error:
            log(f"[Hotspot] Aviso al pausar el escaneo Wi-Fi: {error}")

    @staticmethod
    def stop_hotspot(
        con_name: str = "Hotspot",
        scan_pause: Optional[WifiScanPauseController] = None,
        scan_owner=None,
    ) -> bool:
        if scan_pause is not None and scan_owner is not None:
            try:
                scan_pause.release(scan_owner)
            except Exception:
                pass
        try:
            cmd = ["nmcli", "connection", "down", con_name]
            res = subprocess.run(cmd, capture_output=True, text=True)
            return res.returncode == 0
        except Exception:
            return False


class HotspotClientMonitor:
    """
    Watches the Linux hotspot interface for newly associated iPhone stations
    by monitoring kernel ARP / neighbor tables (/proc/net/arp or ip neigh).
    When an iPhone connects and receives an IP, on_client_joined is invoked
    to proactively trigger reverse connection probes without waiting.
    """

    def __init__(self, iface: str, on_client_joined: Callable[[str], None], poll_interval: float = 0.5):
        self.iface = iface
        self.on_client_joined = on_client_joined
        self.poll_interval = poll_interval
        self.running = False
        self.known_ips = set()
        self._thread: Optional[threading.Thread] = None

    def start(self):
        self.running = True
        self._thread = threading.Thread(target=self._run, daemon=True, name="CarPlay-HotspotMonitor")
        self._thread.start()

    def stop(self):
        self.running = False

    def _run(self):
        while self.running:
            try:
                ips = self.scan_clients()
                for ip in ips:
                    if ip not in self.known_ips:
                        self.known_ips.add(ip)
                        try:
                            self.on_client_joined(ip)
                        except Exception as e:
                            print(f"[HotspotMonitor] Error en callback de cliente {ip}: {e}")
            except Exception:
                pass
            time.sleep(self.poll_interval)

    def scan_clients(self) -> List[str]:
        found = []
        # 1. Check NetworkManager / dnsmasq lease files
        import glob
        lease_patterns = [
            f"/var/lib/NetworkManager/dnsmasq-{self.iface}.leases",
            "/var/lib/NetworkManager/dnsmasq*.leases",
            "/var/lib/NetworkManager/*.lease*",
            "/var/lib/misc/dnsmasq.leases",
            "/run/dnsmasq/*.leases",
            "/var/lib/dhcp/dhcpd.leases",
        ]
        for pattern in lease_patterns:
            try:
                for path in glob.glob(pattern):
                    try:
                        with open(path, "r") as f:
                            for line in f:
                                parts = line.strip().split()
                                if len(parts) >= 3:
                                    lease_ip = parts[2]
                                    if lease_ip not in found and not lease_ip.startswith("127.") and not lease_ip.startswith("169.254."):
                                        found.append(lease_ip)
                    except Exception:
                        pass
            except Exception:
                pass

        # 2. Kernel ARP table
        try:
            with open("/proc/net/arp", "r") as f:
                lines = f.readlines()[1:]
                for line in lines:
                    parts = line.split()
                    if len(parts) >= 6:
                        ip, flags, mac, dev = parts[0], parts[2], parts[3], parts[5]
                        if dev == self.iface and flags != "0x0" and mac != "00:00:00:00:00:00":
                            if ip not in found and not ip.startswith("127.") and not ip.startswith("169.254."):
                                found.append(ip)
        except Exception:
            pass

        # 3. ip neigh
        try:
            res = subprocess.run(["ip", "neigh", "show", "dev", self.iface], capture_output=True, text=True, timeout=1)
            if res.returncode == 0 and res.stdout:
                for line in res.stdout.splitlines():
                    parts = line.strip().split()
                    if len(parts) >= 4:
                        client_ip = parts[0]
                        if client_ip not in found and not client_ip.startswith("127.") and not client_ip.startswith("169.254.") and any(st in parts for st in ("REACHABLE", "DELAY", "STALE", "PROBE")):
                            found.append(client_ip)
        except Exception:
            pass

        # 4. Check kernel station associations via `iw dev <iface> station dump`
        try:
            res = subprocess.run(["iw", "dev", self.iface, "station", "dump"], capture_output=True, text=True, timeout=1)
            if res.returncode == 0 and res.stdout and "Station " in res.stdout:
                # Station is physically associated! If no IP has been found yet,
                # predict standard NetworkManager DHCP lease IP 10.42.0.2 to accelerate activation
                if not found:
                    found.append("10.42.0.2")
        except Exception:
            pass

        return found

