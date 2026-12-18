"""
Linux USB, pyusb, and usbmuxd integration for wired Apple CarPlay.
Detects Apple devices, triggers CarPlay USB re-enumeration (vendor request 0x52),
and locates the virtual NCM Ethernet network interfaces.
"""

import errno
import os
import subprocess
import sys
import glob
import socket
import struct
import plistlib
import time
import threading
from typing import List, Optional, Tuple

from carplay.utils.redact import redact_id
from carplay.utils.platform import get_ipv6_link_locals

try:
    import usb.core
    import usb.util
except ImportError:
    usb = None


def _get_pyusb_backend():
    """Helper to locate and initialize a working libusb backend on both Linux and Windows."""
    global usb
    if not usb:
        return None
    try:
        import usb.backend.libusb1
        be = usb.backend.libusb1.get_backend()
        if be:
            return be
        # On Windows, scan the bundled and well-known libusb directories.
        if sys.platform in ("win32", "msys", "cygwin") or os.name == "nt":
            for directory in (
                os.path.join(os.path.dirname(__file__), "..", "..", "assets"),
                os.path.dirname(__file__),
                r"C:\Program Files\darktablein",
                r"C:\Program Files\Blackmagic Design\DaVinci Resolve\CrAdapter",
            ):
                for cp in glob.glob(os.path.join(directory, "libusb*.dll")):
                    try:
                        be = usb.backend.libusb1.get_backend(find_library=lambda x, p=cp: p)
                        if be:
                            return be
                    except Exception:
                        pass
    except Exception:
        pass
    return None


class UsbmuxClient:
    """Connects to the system usbmuxd daemon (/var/run/usbmuxd or TCP 27015)."""

    def __init__(self, socket_path: str = "/var/run/usbmuxd", tcp_fallback: Tuple[str, int] = ("127.0.0.1", 27015)):
        self.socket_path = socket_path
        self.tcp_fallback = tcp_fallback
        self.tag = 1

    def connect(self) -> socket.socket:
        # DiPlay 0.2.19 (#644): fail fast on refused USB writes instead of
        # waiting 2 s per attempt so wired CarPlay starts seconds sooner.
        if os.path.exists(self.socket_path):
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(1.0)
            sock.connect(self.socket_path)
            return sock
        else:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(1.0)
            sock.connect(self.tcp_fallback)
            return sock

    def send_packet(self, sock: socket.socket, message_type: str, payload_dict: dict):
        payload_dict["MessageType"] = message_type
        payload_dict["ClientVersionString"] = "pycarplay-1.0"
        payload_dict["ProgName"] = "pycarplay"

        plist_bytes = plistlib.dumps(payload_dict, fmt=plistlib.FMT_XML)
        total_len = 16 + len(plist_bytes)
        hdr = struct.pack("<IIII", total_len, 1, 8, self.tag)  # version 1, type 8 = plist
        self.tag += 1
        sock.sendall(hdr + plist_bytes)

    def recv_packet(self, sock: socket.socket) -> Optional[dict]:
        hdr = sock.recv(16)
        if len(hdr) < 16:
            return None
        total_len, version, req_type, tag = struct.unpack("<IIII", hdr)
        body_len = total_len - 16
        body = bytearray()
        while len(body) < body_len:
            chunk = sock.recv(body_len - len(body))
            if not chunk:
                break
            body.extend(chunk)

        try:
            return plistlib.loads(bytes(body))
        except Exception:
            return None

    def list_devices(self) -> List[dict]:
        """Queries usbmuxd for currently attached iOS devices."""
        _reachable, devices = self.probe()
        return devices

    def probe(self) -> Tuple[bool, List[dict]]:
        """Tri-state usbmux check: (daemon reachable, device list).

        Lets callers tell "Apple service missing" (install iTunes / Apple
        Devices app) apart from "service up but phone invisible" (locked,
        untrusted, charge-only cable or driver problem). Never raises.
        """
        try:
            sock = self.connect()
        except Exception:
            return False, []
        try:
            self.send_packet(sock, "ListDevices", {})
            resp = self.recv_packet(sock)
            if resp and "DeviceList" in resp:
                return True, resp["DeviceList"]
            return True, []
        except Exception:
            return True, []
        finally:
            try:
                sock.close()
            except Exception:
                pass

    def read_pair_record(self, udid: str) -> Optional[dict]:
        """Requests pair record data from usbmuxd daemon."""
        try:
            sock = self.connect()
            self.send_packet(sock, "ReadPairRecord", {"PairRecordID": udid})
            resp = self.recv_packet(sock)
            sock.close()
            if resp and "PairRecordData" in resp:
                data = resp["PairRecordData"]
                if isinstance(data, bytes):
                    return plistlib.loads(data)
                elif isinstance(data, dict):
                    return data
        except Exception:
            pass
        return None

    def connect_to_device_port(self, device_id: int, port: int) -> Optional[socket.socket]:
        """Asks usbmuxd to connect a socket to the given TCP port on the device."""
        try:
            sock = self.connect()
            payload = {
                "DeviceID": device_id,
                "PortNumber": socket.htons(port),
            }
            self.send_packet(sock, "Connect", payload)
            resp = self.recv_packet(sock)
            if resp and resp.get("Number") == 0:
                sock.settimeout(None)
                return sock
            sock.close()
        except Exception:
            pass
        return None


class CarkitServiceSocket:
    """
    Wraps the com.apple.carkit.service socket and keeps the parent lockdown TLS session alive.
    In iOS, if the parent lockdown session that requested StartService closes,
    iOS immediately terminates the spawned child service.
    """

    def __init__(self, service_sock: socket.socket, lockdown_sock: socket.socket, raw_ld_sock: socket.socket, bulk_client=None):
        self._service_sock = service_sock
        self._lockdown_sock = lockdown_sock
        self._raw_ld_sock = raw_ld_sock
        self._bulk_client = bulk_client
        self._closed = False
        self._send_lock = threading.Lock()

    def recv(self, bufsize: int, flags: int = 0) -> bytes:
        return self._service_sock.recv(bufsize, flags)

    def send(self, data: bytes, flags: int = 0) -> int:
        with self._send_lock:
            return self._service_sock.send(data, flags)

    def sendall(self, data: bytes, flags: int = 0) -> None:
        with self._send_lock:
            return self._service_sock.sendall(data, flags)

    def settimeout(self, timeout):
        self._service_sock.settimeout(timeout)

    def gettimeout(self):
        return self._service_sock.gettimeout()

    def close(self):
        if self._closed:
            return
        self._closed = True
        try:
            self._service_sock.close()
        finally:
            try:
                self._lockdown_sock.close()
            finally:
                try:
                    self._raw_ld_sock.close()
                finally:
                    if self._bulk_client:
                        try:
                            self._bulk_client.close()
                        except Exception:
                            pass

    def __getattr__(self, name):
        return getattr(self._service_sock, name)


class LockdownCarKitClient:
    """
    Connects to the iOS device's lockdown daemon via usbmuxd,
    starts an authenticated TLS session using the pairing record,
    and launches 'com.apple.carkit.service' for wired iAP2 CarPlay control.
    """

    LOCKDOWN_PORT = 62078
    CARKIT_SERVICE = "com.apple.carkit.service"
    last_iphone_wifi_mac: Optional[str] = None
    last_iphone_wifi_ip: Optional[str] = None

    @classmethod
    def resolve_wifi_mac_to_ip(cls, mac: str) -> Optional[str]:
        if not mac:
            return None
        clean_mac = mac.replace(":", "-").lower()
        if sys.platform in ("win32", "msys", "cygwin") or os.name == "nt":
            try:
                cmd = ["powershell", "-NoProfile", "-Command", f"Get-NetNeighbor | Where-Object LinkLayerAddress -match '{clean_mac}' | Select-Object -ExpandProperty IPAddress"]
                res = subprocess.run(cmd, capture_output=True, text=True, timeout=3)
                if res.returncode == 0 and res.stdout.strip():
                    for line in res.stdout.strip().splitlines():
                        ip = line.strip()
                        if ip and not ip.startswith("fe80:") and not ip.startswith("169.254."):
                            return ip
            except Exception:
                pass
        return None

    @classmethod
    def open_carkit_session(cls, udid: Optional[str] = None) -> Optional[Tuple[CarkitServiceSocket, str]]:
        """
        Attempts to open com.apple.carkit.service via usbmuxd or pymobiledevice3.
        Returns (socket, udid) on success, or None on failure.
        """
        # 1. Try pymobiledevice3 if installed
        try:
            from pymobiledevice3.lockdown import create_using_usbmux
            ld = create_using_usbmux(serial=udid)
            target_udid = ld.identifier or udid or "Unknown"
            print(f"[Lockdown] Abriendo {cls.CARKIT_SERVICE} con pymobiledevice3 (UDID: {redact_id(target_udid)})...")
            service = ld.start_service(cls.CARKIT_SERVICE)
            sock = getattr(service, "socket", None) or getattr(getattr(service, "service", None), "socket", None)
            if sock:
                print(f"[Lockdown] [+] Canal {cls.CARKIT_SERVICE} abierto con éxito!")
                sock._pymobiledevice_ld = ld
                return sock, target_udid
        except Exception:
            pass

        # 2. In CarPlay CDC-NCM configuration, the iPhone communicates via USBMUX v2
        # directly over bulk endpoints. We attempt USBMUX v2 bulk first to avoid
        # connecting to /var/run/usbmuxd, which would trigger systemd socket-activation
        # to start usbmuxd (which would then claim the USB interface and cause Errno 16).
        bulk = None
        from carplay.transport.usbmux_v2 import UsbmuxBulkClient

        bulk = UsbmuxBulkClient.open()
        if bulk:
            mux = bulk
            devices = mux.list_devices()
        else:
            # Fallback to standard usbmuxd daemon if not in CarPlay config or USBMUX v2 unavailable
            mux = UsbmuxClient()
            devices = mux.list_devices()

        if not devices:
            print("[Lockdown] No se detectó ningún iPhone en usbmuxd ni por USBMUX v2.")
            if bulk:
                bulk.close()
            return None

        # Pick matching or first device, preferring direct USB connection over Network
        selected_dev = None
        matching_devs = []
        for dev in devices:
            props = dev.get("Properties", {})
            dev_udid = props.get("SerialNumber", "")
            if not udid or dev_udid == udid:
                matching_devs.append(dev)

        if matching_devs:
            usb_devs = [d for d in matching_devs if d.get("Properties", {}).get("ConnectionType") == "USB"]
            selected_dev = usb_devs[0] if usb_devs else matching_devs[0]
        elif devices:
            usb_devs = [d for d in devices if d.get("Properties", {}).get("ConnectionType") == "USB"]
            selected_dev = usb_devs[0] if usb_devs else devices[0]

        device_id = selected_dev.get("DeviceID", 0)
        target_udid = selected_dev.get("Properties", {}).get("SerialNumber", "Unknown")

        print(f"[Lockdown] Conectando a lockdownd en iPhone ({redact_id(target_udid)}, DeviceID: {device_id})...")

        # Read pair record (try direct UDID, hyphenated, and filesystem scan)
        pair_record = mux.read_pair_record(target_udid)
        if not pair_record and len(target_udid) == 24 and "-" not in target_udid:
            pair_record = mux.read_pair_record(f"{target_udid[:8]}-{target_udid[8:]}")
        if not pair_record:
            pair_record = cls._load_filesystem_pair_record(target_udid)

        if not pair_record:
            print(f"[Lockdown] [!] No se encontró registro de emparejamiento para {redact_id(target_udid)}.")
            print("           Ejecuta 'idevicepair pair' en Linux y pulsa 'Confiar en este ordenador' en tu iPhone.")
            if bulk:
                bulk.close()
            return None

        # Connect to lockdownd (port 62078)
        ld_sock = mux.connect_to_device_port(device_id, cls.LOCKDOWN_PORT)
        if not ld_sock:
            print(f"[Lockdown] [!] Error conectando a lockdownd (puerto {cls.LOCKDOWN_PORT}).")
            if bulk:
                bulk.close()
            return None

        try:
            # StartSession
            host_id = pair_record.get("HostID")
            system_buid = pair_record.get("SystemBUID") or cls._load_system_buid()
            if not host_id:
                import uuid
                host_id = str(uuid.uuid4()).upper()
            if not system_buid:
                print("[Lockdown] [!] El pair record no contiene HostID o SystemBUID.")
                ld_sock.close()
                if bulk:
                    bulk.close()
                return None

            cls._send_lockdown_plist(ld_sock, {
                "Label": "pycarplay",
                "Request": "StartSession",
                "HostID": host_id,
                "SystemBUID": system_buid,
            })
            resp = cls._recv_lockdown_plist(ld_sock)
            if not resp or resp.get("Request") != "StartSession":
                err = resp.get("Error") if resp else "sin respuesta"
                print(f"[Lockdown] [!] StartSession falló: {err}")
                ld_sock.close()
                if bulk:
                    bulk.close()
                return None

            enable_ssl = resp.get("EnableSessionSSL", False)
            secure_sock = ld_sock
            if enable_ssl:
                secure_sock = cls._wrap_lockdown_tls(ld_sock, pair_record)

            # Query WiFiAddress to detect iPhone's wireless identity
            try:
                cls._send_lockdown_plist(secure_sock, {
                    "Label": "pycarplay",
                    "Request": "GetValue",
                    "Key": "WiFiAddress",
                })
                w_resp = cls._recv_lockdown_plist(secure_sock)
                if w_resp and "Value" in w_resp:
                    cls.last_iphone_wifi_mac = str(w_resp["Value"]).strip().lower()
                    print(f"[Lockdown] Dirección MAC Wi-Fi del iPhone: {redact_id(cls.last_iphone_wifi_mac)}")
                    cls.last_iphone_wifi_ip = cls.resolve_wifi_mac_to_ip(cls.last_iphone_wifi_mac)
                    if cls.last_iphone_wifi_ip:
                        print(f"[Lockdown] IP Wi-Fi del iPhone resuelta: {cls.last_iphone_wifi_ip}")
            except Exception:
                pass

            # StartService "com.apple.carkit.service"
            cls._send_lockdown_plist(secure_sock, {
                "Label": "pycarplay",
                "Request": "StartService",
                "Service": cls.CARKIT_SERVICE,
            })
            svc_resp = cls._recv_lockdown_plist(secure_sock)
            if not svc_resp or svc_resp.get("Request") != "StartService":
                err = svc_resp.get("Error") if svc_resp else "sin respuesta"
                print(f"[Lockdown] [!] StartService({cls.CARKIT_SERVICE}) falló: {err}")
                try:
                    secure_sock.close()
                except Exception:
                    pass
                if bulk:
                    bulk.close()
                return None

            port = svc_resp.get("Port")
            if not port:
                print(f"[Lockdown] [!] StartService no devolvió puerto: {svc_resp}")
                try:
                    secure_sock.close()
                except Exception:
                    pass
                if bulk:
                    bulk.close()
                return None

            enable_service_ssl = svc_resp.get("EnableServiceSSL", False)
            print(f"[Lockdown] {cls.CARKIT_SERVICE} activo en puerto dinámico del iPhone: {port} (SSL: {enable_service_ssl})")

            # Connect new socket to service port via usbmuxd
            carkit_sock = mux.connect_to_device_port(device_id, port)
            if not carkit_sock:
                print(f"[Lockdown] [!] No se pudo conectar al puerto de servicio {port}.")
                try:
                    secure_sock.close()
                except Exception:
                    pass
                if bulk:
                    bulk.close()
                return None

            if enable_service_ssl:
                print(f"[Lockdown] Encriptando canal de servicio {cls.CARKIT_SERVICE} con TLS...")
                carkit_sock = cls._wrap_lockdown_tls(carkit_sock, pair_record)

            carkit_sock.settimeout(None)

            # Return socket wrapped with references to parent lockdown connection
            owned_socket = CarkitServiceSocket(carkit_sock, secure_sock, ld_sock, bulk_client=bulk)
            print(f"[Lockdown] [+] Conexión establecida con {cls.CARKIT_SERVICE}!")
            return owned_socket, target_udid

        except Exception as e:
            print(f"[Lockdown] Error durante la negociación: {e}")
            try:
                ld_sock.close()
            except Exception:
                pass
            if bulk:
                bulk.close()
            return None

    @staticmethod
    def _send_lockdown_plist(sock: socket.socket, payload: dict):
        data = plistlib.dumps(payload, fmt=plistlib.FMT_XML)
        hdr = struct.pack(">I", len(data))
        sock.sendall(hdr + data)

    @staticmethod
    def _recv_lockdown_plist(sock: socket.socket) -> Optional[dict]:
        hdr = bytearray()
        while len(hdr) < 4:
            chunk = sock.recv(4 - len(hdr))
            if not chunk:
                return None
            hdr.extend(chunk)
        body_len = struct.unpack(">I", hdr)[0]
        body = bytearray()
        while len(body) < body_len:
            chunk = sock.recv(body_len - len(body))
            if not chunk:
                break
            body.extend(chunk)
        return plistlib.loads(bytes(body))

    @classmethod
    def _wrap_lockdown_tls(cls, sock: socket.socket, pair_record: dict) -> socket.socket:
        import ssl
        import tempfile
        from cryptography import x509
        from cryptography.hazmat.primitives import serialization

        cert_bytes = pair_record["HostCertificate"]
        key_bytes = pair_record["HostPrivateKey"]

        if not cert_bytes.startswith(b"-----BEGIN"):
            cert_obj = x509.load_der_x509_certificate(cert_bytes)
            cert_pem = cert_obj.public_bytes(serialization.Encoding.PEM)
        else:
            cert_pem = cert_bytes

        if not key_bytes.startswith(b"-----BEGIN"):
            try:
                key_obj = serialization.load_der_private_key(key_bytes, password=None)
                key_pem = key_obj.private_bytes(
                    encoding=serialization.Encoding.PEM,
                    format=serialization.PrivateFormat.PKCS8,
                    encryption_algorithm=serialization.NoEncryption(),
                )
            except Exception:
                key_pem = key_bytes
        else:
            key_pem = key_bytes

        with tempfile.NamedTemporaryFile("wb", delete=False) as f_c, tempfile.NamedTemporaryFile("wb", delete=False) as f_k:
            f_c.write(cert_pem)
            f_k.write(key_pem)
            f_c_name = f_c.name
            f_k_name = f_k.name

        try:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            ctx.load_cert_chain(f_c_name, f_k_name)
        finally:
            try:
                os.unlink(f_c_name)
                os.unlink(f_k_name)
            except Exception:
                pass

        return ctx.wrap_socket(sock, do_handshake_on_connect=True)

    @classmethod
    def _load_system_buid(cls) -> Optional[str]:
        import glob
        candidate_dirs = [
            "/var/lib/lockdown",
            "/var/db/lockdown",
            "/etc/lockdown",
            os.path.expanduser("~/.lockdown"),
            "/root/.lockdown",
        ]
        for home_user in glob.glob("/home/*/.lockdown"):
            if home_user not in candidate_dirs:
                candidate_dirs.append(home_user)

        try:
            from carplay.utils.platform import IS_WINDOWS as _IS_WIN
        except Exception:
            import sys as _sys
            _IS_WIN = os.name == "nt" or (_sys.platform in ("win32", "msys", "cygwin"))
        if _IS_WIN:
            prog_data = os.environ.get("ALLUSERSPROFILE", os.environ.get("ProgramData", "C:\\ProgramData"))
            candidate_dirs.extend([
                os.path.join(prog_data, "Apple", "Lockdown"),
                os.path.join(prog_data, "Apple Computer", "Lockdown"),
            ])

        for cdir in candidate_dirs:
            cfg_path = os.path.join(cdir, "SystemConfiguration.plist")
            if os.path.isfile(cfg_path):
                try:
                    with open(cfg_path, "rb") as f:
                        data = plistlib.load(f)
                        buid = data.get("SystemBUID")
                        if buid:
                            return buid
                except Exception:
                    pass
        return None

    @classmethod
    def _load_filesystem_pair_record(cls, udid: str) -> Optional[dict]:
        import glob
        candidate_dirs = [
            "/var/lib/lockdown",
            "/var/db/lockdown",
            "/etc/lockdown",
            os.path.expanduser("~/.lockdown"),
            "/root/.lockdown",
        ]
        for home_user in glob.glob("/home/*/.lockdown"):
            if home_user not in candidate_dirs:
                candidate_dirs.append(home_user)

        try:
            from carplay.utils.platform import IS_WINDOWS as _IS_WIN
        except Exception:
            import sys as _sys
            _IS_WIN = os.name == "nt" or (_sys.platform in ("win32", "msys", "cygwin"))
        if _IS_WIN:
            prog_data = os.environ.get("ALLUSERSPROFILE", os.environ.get("ProgramData", "C:\\ProgramData"))
            candidate_dirs.extend([
                os.path.join(prog_data, "Apple", "Lockdown"),
                os.path.join(prog_data, "Apple Computer", "Lockdown"),
            ])

        clean_udid = (udid or "").replace("-", "").strip().lower()

        # Build specific filename candidates
        candidates = []
        if udid:
            raw = udid.strip()
            candidates.extend([raw, raw.lower(), raw.upper()])
            if clean_udid:
                candidates.extend([clean_udid, clean_udid.upper()])
                if len(clean_udid) == 24:
                    dash_udid = f"{clean_udid[:8]}-{clean_udid[8:]}"
                    candidates.extend([dash_udid, dash_udid.upper(), dash_udid.lower()])

        # 1. Direct path checks
        for cdir in candidate_dirs:
            if not os.path.isdir(cdir):
                continue
            for cand in candidates:
                cand_path = os.path.join(cdir, f"{cand}.plist")
                if os.path.isfile(cand_path):
                    try:
                        with open(cand_path, "rb") as f:
                            rec = plistlib.load(f)
                            if rec and ("HostCertificate" in rec or "DeviceCertificate" in rec):
                                print(f"[Lockdown] [+] Pair record encontrado: {cand_path}")
                                return rec
                    except Exception as e:
                        print(f"[Lockdown] Error leyendo {cand_path}: {e}")

        # 2. Scan all .plist files in lockdown dirs
        all_found = []
        for cdir in candidate_dirs:
            if not os.path.isdir(cdir):
                continue
            for plist_file in glob.glob(os.path.join(cdir, "*.plist")):
                base_name = os.path.basename(plist_file)
                if base_name in ("SystemConfiguration.plist",):
                    continue
                name_no_ext = os.path.splitext(base_name)[0]
                name_clean = name_no_ext.replace("-", "").strip().lower()
                try:
                    with open(plist_file, "rb") as f:
                        rec = plistlib.load(f)
                        if rec and ("HostCertificate" in rec or "DeviceCertificate" in rec):
                            if clean_udid and name_clean == clean_udid:
                                print(f"[Lockdown] [+] Pair record encontrado por coincidencia UDID: {plist_file}")
                                return rec
                            all_found.append((plist_file, rec))
                except Exception:
                    pass

        # 3. Match UDID or SerialNumber inside records
        if clean_udid and all_found:
            for plist_file, rec in all_found:
                rec_udid = str(rec.get("UDID", "")).replace("-", "").strip().lower()
                rec_serial = str(rec.get("SerialNumber", "")).strip().lower()
                if (rec_udid and rec_udid == clean_udid) or (rec_serial and rec_serial == clean_udid):
                    print(f"[Lockdown] [+] Pair record coincide con campos internos: {plist_file}")
                    return rec

        # 4. Fallback: if there is only 1 device pair record in the directory, use it!
        if len(all_found) == 1:
            plist_file, rec = all_found[0]
            print(f"[Lockdown] [+] Usando único pair record disponible: {plist_file}")
            return rec

        return None


class AppleUsbMatcher:
    """
    Exact Apple USB identities allowed by the deployment configuration
    (DiPlay `IphoneUsbMatcher`, #170/#224). Unrelated broadcasts, malformed
    results and non-configured devices never match.
    """

    APPLE_VENDOR_ID = 0x05AC

    def __init__(self, allowed_devices=None, allow_any_apple_product: bool = False):
        allowed = set(allowed_devices or [])
        if not allow_any_apple_product:
            if not allowed:
                raise ValueError("At least one iPhone USB identity is required when not using Apple-vendor discovery")
            if any(vid != self.APPLE_VENDOR_ID for vid, _pid in allowed):
                raise ValueError("iPhone USB identities must use Apple vendor ID 0x5ac")
        self.allowed_devices = allowed
        self.allow_any_apple_product = allow_any_apple_product

    def matches(self, vendor_id: int, product_id: int) -> bool:
        if self.allow_any_apple_product:
            return vendor_id == self.APPLE_VENDOR_ID
        return (vendor_id, product_id) in self.allowed_devices

    @classmethod
    def apple_vendor(cls) -> "AppleUsbMatcher":
        """Discovers every Apple device, matching only the vendor ID."""
        return cls(allow_any_apple_product=True)

    @classmethod
    def from_identities(cls, identities) -> "AppleUsbMatcher":
        return cls(allowed_devices=[(int(v), int(p)) for v, p in identities])


class LinuxUsbTransport:
    """Detects Apple devices, triggers CarPlay re-enumeration, and discovers NCM network interfaces."""

    APPLE_VENDOR_ID = 0x05AC
    DEFAULT_MATCHER = AppleUsbMatcher.apple_vendor()

    # Apple CarPlay Vendor Request parameters (from LIVI / DiPlay)
    USB_VENDOR_DEVICE_IN = 0xC0
    CARPLAY_CONFIGURATION_REQUEST = 0x52
    CARPLAY_CONFIGURATION_INDEX = 0x0004

    @classmethod
    def list_apple_devices(cls, matcher: Optional[AppleUsbMatcher] = None) -> List[dict]:
        """Returns connected Apple USB devices matching the configured identity."""
        matcher = matcher or cls.DEFAULT_MATCHER
        devices = []
        if usb:
            try:
                for dev in usb.core.find(find_all=True, idVendor=cls.APPLE_VENDOR_ID):
                    if not matcher.matches(dev.idVendor, dev.idProduct):
                        continue
                    devices.append({
                        "vendor_id": hex(dev.idVendor),
                        "product_id": hex(dev.idProduct),
                        "bus": dev.bus,
                        "address": dev.address,
                        "configs": dev.bNumConfigurations,
                    })
            except Exception:
                pass

        if not devices:
            # Fallback to usbmuxd
            mux = UsbmuxClient()
            for item in mux.list_devices():
                dev_prop = item.get("Properties", {})
                devices.append({
                    "vendor_id": "0x5ac",
                    "product_id": hex(dev_prop.get("ProductID", 0)),
                    "serial": dev_prop.get("SerialNumber", "Unknown"),
                    "connection": dev_prop.get("ConnectionType", "USB"),
                })

        if not devices:
            try:
                from carplay.utils.platform import IS_WINDOWS as _IS_WIN_DEV, list_apple_usb_pnp
                if _IS_WIN_DEV:
                    for pnp in list_apple_usb_pnp():
                        devices.append({
                            "vendor_id": "0x5ac",
                            "product_id": "0x12a8",
                            "serial": pnp.get("instance_id", "Unknown"),
                            "connection": "USB",
                            "name": pnp.get("name", "Apple Device"),
                        })
            except Exception:
                pass

        return devices

    @classmethod
    def is_apple_phone_attachment(cls, raw_desc: bytes) -> bool:
        """
        Attach filter for automatic confirmation (DiPlay #170/#224): only the
        Apple phone's own CarPlay attachment — a configuration carrying USBMUX
        (FF/FE/02) + CDC-NCM (02/0D) — may be confirmed/authorized
        automatically. Unrelated Apple products (keyboards, mice, hubs) never
        match, so their system prompts are never accepted automatically.
        """
        for info in cls._parse_usb_configs(raw_desc).values():
            if info["usbmux"] and info["ncm"]:
                return True
        return False

    @classmethod
    def trigger_carplay_mode(cls, matcher: Optional[AppleUsbMatcher] = None) -> bool:
        """
        Sends Apple vendor control request 0x52 to switch the iPhone from normal charging
        mode into the CarPlay USB configuration (NCM virtual Ethernet + USBMUX).

        The automatic confirmation is restricted to devices matching the
        configured iPhone identity: unrelated Apple devices are never touched.
        """
        matcher = matcher or cls.DEFAULT_MATCHER
        if sys.platform.startswith("linux"):
            try:
                # ipheth (Personal Hotspot) binds Apple USB broadly and steals the
                # interface from cdc_ncm.  Remove it BEFORE switching configs.
                res_rm = subprocess.run(["modprobe", "-r", "ipheth"], capture_output=True, text=True, timeout=3)
                if res_rm.returncode == 0:
                    print("[USB] Módulo 'ipheth' descargado para evitar conflicto con cdc_ncm.")
                # Prevent udev from auto-reloading ipheth during USB re-enumeration
                try:
                    blacklist_path = "/etc/modprobe.d/carplay-no-ipheth.conf"
                    if not os.path.exists(blacklist_path):
                        subprocess.run(
                            ["sh", "-c", f"echo 'blacklist ipheth' > {blacklist_path}"],
                            capture_output=True, timeout=2,
                        )
                        print("[USB] Blacklist temporal de ipheth escrito en modprobe.d.")
                except Exception:
                    pass
                # Ensure cdc_ncm + cdc_ether are available
                subprocess.run(["modprobe", "cdc_ncm"], capture_output=True, timeout=2)
                subprocess.run(["modprobe", "cdc_ether"], capture_output=True, timeout=2)
            except Exception:
                pass
        backend = _get_pyusb_backend()
        if not usb or not backend:
            if not sys.platform.startswith("linux"):
                print("[USB] Entorno Windows: libusb no disponible para enviar Vendor Request 0x52.")
            else:
                print("[USB] pyusb / libusb is not installed o no disponible en este entorno.")
            return False

        try:
            apple_devs = list(usb.core.find(find_all=True, idVendor=cls.APPLE_VENDOR_ID, backend=backend))
            if not apple_devs:
                print("[USB] No Apple device (0x05ac) found on USB bus. Check cable and unlock iPhone.")
                return False

            for dev in apple_devs:
                if not matcher.matches(dev.idVendor, dev.idProduct):
                    print(f"[USB] Dispositivo no configurado VID={hex(dev.idVendor)} PID={hex(dev.idProduct)} — sin confirmación automática.")
                    continue
                if getattr(dev, "bDeviceClass", 0) in (0x09, 0x03):
                    # Hub (09) or HID (03): an unrelated Apple product.
                    print(f"[USB] Producto Apple no-CarPlay (clase {hex(dev.bDeviceClass)}) — ignorado.")
                    continue
                print(f"[USB] Found Apple device VID={hex(dev.idVendor)} PID={hex(dev.idProduct)}")
                try:
                    # Send vendor request: Mode 4 is CarPlay NCM in LIVI / DiPlay (0x0004)
                    mode_success = False
                    for mode_idx in [4, 3]:
                        try:
                            ret = dev.ctrl_transfer(
                                bmRequestType=cls.USB_VENDOR_DEVICE_IN,
                                bRequest=cls.CARPLAY_CONFIGURATION_REQUEST,
                                wValue=0,
                                wIndex=mode_idx,
                                data_or_wLength=1,
                                timeout=1000,
                            )
                            print(f"[USB] Sent CarPlay vendor request (0x52, mode {mode_idx}) -> response bytes: {len(ret)}")
                            mode_success = True
                            break
                        except Exception as ve:
                            print(f"[USB] Vendor request 0x52 (mode {mode_idx}) transfer: {ve}")

                    # The vendor request can make the iPhone re-enumerate (as DiPlay
                    # documents): release the libusb handle and wait until the USB
                    # topology settles BEFORE touching sysfs, otherwise every write
                    # hits ENODEV on a stale device directory.
                    try:
                        if usb and hasattr(usb, "util"):
                            usb.util.dispose_resources(dev)
                    except Exception:
                        pass
                    if sys.platform.startswith("linux"):
                        cls._wait_for_usb_settle()
                        # Switch Linux sysfs to CarPlay configuration (carrying CDC-NCM)
                        cls.find_and_activate_carplay_config_sysfs()

                    return mode_success
                except Exception as e:
                    if not sys.platform.startswith("linux"):
                        print(f"[USB] Windows: acceso al endpoint 0 bloqueado ({e}); se usa Bluetooth + Wi-Fi.")
                    else:
                        print(f"[USB] Vendor request transfer failed on PID {hex(dev.idProduct)}: {e}")

        except Exception as e:
            print(f"[USB] USB search error: {e}")

        return False

    @classmethod
    def find_and_activate_carplay_config_sysfs(cls, _retry: int = 2) -> Optional[int]:
        """
        Directly scans Linux sysfs for Apple devices, identifies the configuration carrying CDC-NCM
        or Apple Ethernet, and activates it via bConfigurationValue.
        """
        for dev_dir in cls.find_apple_device_dirs():
            desc_f = os.path.join(dev_dir, "descriptors")
            b_cfg_f = os.path.join(dev_dir, "bConfigurationValue")
            if not (os.path.isfile(desc_f) and os.path.isfile(b_cfg_f)):
                continue
            try:
                with open(desc_f, "rb") as f:
                    raw_desc = f.read()

                # Automatic confirmation is restricted to the phone's own
                # CarPlay attachment: unrelated Apple products (keyboards,
                # hubs) are never configured or authorized here (#170, #224).
                if not cls.is_apple_phone_attachment(raw_desc):
                    print(f"[USB] {os.path.basename(dev_dir)} sin configuración CarPlay — sin confirmación automática.")
                    continue

                # Select the CarPlay configuration the same way DiPlay does:
                # USBMUX (FF/FE/02) + CDC-NCM (02/0D), preferring the one that
                # also carries Apple Ethernet (FF/FD/01).  Falls back to LIVI's
                # fixed configuration 6 and finally 4.
                target_cfg = cls._choose_carplay_config(raw_desc)
                if target_cfg is None:
                    continue

                with open(b_cfg_f, "r") as f:
                    active_cfg = f.read().strip()

                dev_name = os.path.basename(dev_dir)
                need_write = active_cfg != str(target_cfg)
                if need_write:
                    print(f"[USB] Cambiando configuración USB de #{active_cfg} a #{target_cfg} (CarPlay CDC-NCM) en {dev_name}...")
                else:
                    print(f"[USB] Configuración USB actual en {dev_name} ya es #{active_cfg} (CarPlay CDC-NCM).")
                    # Check if any Apple network interface exists with cdc_ncm
                    existing_iface = cls.find_iphone_network_interface()
                    if existing_iface and cls._interface_driver(existing_iface) == "cdc_ncm":
                        print(f"[USB] Interfaz {existing_iface} ya usa cdc_ncm — no re-probe necesario.")
                        return target_cfg
                    # No cdc_ncm interface found — force a REAL re-probe: writing
                    # the same value to bConfigurationValue is a kernel no-op, so
                    # unconfigure first (0) and then re-apply the target config.
                    print(f"[USB] No se encontró interfaz cdc_ncm activa — forzando re-probe USB...")
                    cls._write_sysfs(b_cfg_f, "0")
                    time.sleep(0.5)
                    need_write = True

                if need_write:
                    # Strategy 1: Re-write bConfigurationValue (sudo tee fallback)
                    try:
                        cls._write_sysfs(b_cfg_f, str(target_cfg))
                        print(f"[USB] [+] Configuración #{target_cfg} (CarPlay CDC-NCM) escrita vía sysfs — re-probe en curso.")
                        time.sleep(2.0)
                    except OSError as we:
                        if we.errno in (errno.ENODEV, errno.ENOENT):
                            # The iPhone re-enumerated and this sysfs path is gone:
                            # re-scan for the fresh device directory and retry.
                            print(f"[USB] {dev_name} desapareció durante la escritura ({we}). Re-escaneando...")
                            time.sleep(1.0)
                            if _retry > 0:
                                return cls.find_and_activate_carplay_config_sysfs(_retry=_retry - 1)
                            return None
                        print(f"[USB] No se pudo escribir bConfigurationValue: {we}")

                    # Check if cdc_ncm interface appeared after re-write
                    check_iface = cls.wait_for_iphone_network_interface(timeout=3.0)
                    if check_iface:
                        drv_chk = f"/sys/class/net/{check_iface}/device/driver"
                        if os.path.exists(drv_chk):
                            drv_name = os.path.basename(os.path.realpath(drv_chk))
                            if drv_name == "cdc_ncm":
                                print(f"[USB] [+] Interfaz {check_iface} activa con driver cdc_ncm.")
                                return target_cfg
                            else:
                                print(f"[USB] Interfaz {check_iface} encontrada pero con driver '{drv_name}', no cdc_ncm.")

                    # Strategy 2: Toggle authorized flag for full USB re-enumeration
                    auth_path = os.path.join(dev_dir, "authorized")
                    if os.path.exists(auth_path):
                        print("[USB] Re-write no generó cdc_ncm. Forzando re-enumeración USB (authorized 0→1)...")
                        try:
                            cls._write_sysfs(auth_path, "0")
                            time.sleep(0.8)
                            cls._write_sysfs(auth_path, "1")
                            time.sleep(3.0)
                            check2 = cls.wait_for_iphone_network_interface(timeout=5.0)
                            if check2:
                                drv2_name = cls._interface_driver(check2) or "desconocido"
                                print(f"[USB] Tras re-enumeración: {check2} → driver '{drv2_name}'")
                            else:
                                print("[USB] [!] Ninguna interfaz de red Apple apareció tras re-enumeración.")
                        except OSError as e2:
                            if e2.errno in (errno.ENODEV, errno.ENOENT):
                                # Stale sysfs path after re-enumeration — rescan.
                                print(f"[USB] {dev_name} desapareció durante el toggle authorized. Re-escaneando...")
                                time.sleep(1.0)
                                if _retry > 0:
                                    return cls.find_and_activate_carplay_config_sysfs(_retry=_retry - 1)
                                return None
                            print(f"[USB] Error en toggle authorized: {e2}")

                return target_cfg
            except Exception as e:
                print(f"[USB] sysfs inspection notice: {e}")
        return None

    @classmethod
    def find_apple_device_dirs(cls) -> List[str]:
        """Fresh sysfs scan for connected Apple USB device directories (idVendor 05ac)."""
        found = []
        for dev_dir in glob.glob("/sys/bus/usb/devices/*"):
            id_v = os.path.join(dev_dir, "idVendor")
            if not os.path.isfile(id_v):
                continue
            try:
                with open(id_v, "r") as f:
                    if f.read().strip().lower() == "05ac":
                        found.append(dev_dir)
            except OSError:
                continue
        return found

    @staticmethod
    def _write_sysfs(path: str, value: str) -> None:
        """Writes a sysfs attribute; falls back to 'sudo tee' when not running as root."""
        try:
            with open(path, "w") as f:
                f.write(value)
            return
        except OSError as we:
            if we.errno in (errno.ENODEV, errno.ENOENT):
                raise
            res = subprocess.run(
                ["sudo", "-n", "tee", path],
                input=value,
                capture_output=True,
                text=True,
                timeout=3,
            )
            if res.returncode != 0:
                raise we

    @staticmethod
    def _interface_driver(iface_name: str) -> Optional[str]:
        """Returns the kernel driver bound to a network interface (e.g. cdc_ncm), or None."""
        drv_link = f"/sys/class/net/{iface_name}/device/driver"
        if os.path.exists(drv_link):
            try:
                return os.path.basename(os.path.realpath(drv_link))
            except OSError:
                return None
        return None

    @classmethod
    def _parse_usb_configs(cls, raw_desc: bytes) -> dict:
        """Parses configuration/interface descriptors into per-config capability flags."""
        configs = {}
        offset = 0
        curr_cfg = None
        while offset + 2 <= len(raw_desc):
            d_len = raw_desc[offset]
            if d_len == 0 or offset + d_len > len(raw_desc):
                break
            d_type = raw_desc[offset + 1]
            if d_type == 2 and offset + 9 <= len(raw_desc):  # Configuration Descriptor
                curr_cfg = raw_desc[offset + 5]
                configs.setdefault(curr_cfg, {"usbmux": False, "ncm": False, "apple_eth": False})
            elif d_type == 4 and offset + 9 <= len(raw_desc) and curr_cfg is not None:  # Interface Descriptor
                cls_id = raw_desc[offset + 5]
                subcls_id = raw_desc[offset + 6]
                proto_id = raw_desc[offset + 7]
                info = configs[curr_cfg]
                if cls_id == 0x02 and subcls_id == 0x0D:
                    info["ncm"] = True
                elif cls_id == 0xFF and subcls_id == 0xFE and proto_id == 0x02:
                    info["usbmux"] = True
                elif cls_id == 0xFF and subcls_id == 0xFD:
                    info["apple_eth"] = True
            offset += d_len
        return configs

    @classmethod
    def _choose_carplay_config(cls, raw_desc: bytes) -> Optional[int]:
        """
        Picks the CarPlay configuration like DiPlay does: USBMUX (FF/FE/02) +
        CDC-NCM (02/0D), preferring the one that also carries Apple Ethernet
        (FF/FD/01). LIVI's fixed commit selects configuration 6; 4 is a legacy
        last resort.
        """
        configs = cls._parse_usb_configs(raw_desc)

        for value, info in configs.items():
            if info["usbmux"] and info["ncm"] and info["apple_eth"]:
                return value
        for value, info in configs.items():
            if info["usbmux"] and info["ncm"]:
                return value
        for value, info in configs.items():
            if info["ncm"] or info["apple_eth"]:
                return value
        for fallback in (6, 4):
            if fallback in configs:
                return fallback
        return None

    @classmethod
    def _wait_for_usb_settle(cls, timeout: float = 6.0, stable_for: float = 1.0) -> bool:
        """
        Waits until the set of Apple USB devices in sysfs is non-empty and stable.
        After vendor request 0x52 the iPhone can disappear and reappear under a new
        bus address (devnum changes even when the sysfs path stays '1-4'); touching
        sysfs before that settles yields ENODEV on a stale directory.
        """
        deadline = time.time() + timeout
        last_sig = None
        stable_since = None
        while time.time() < deadline:
            sig = []
            for dev_dir in cls.find_apple_device_dirs():
                try:
                    with open(os.path.join(dev_dir, "devnum"), "r") as f:
                        devnum = f.read().strip()
                except OSError:
                    devnum = "?"
                sig.append((dev_dir, devnum))
            sig = tuple(sig)
            now = time.time()
            if sig and sig == last_sig:
                if stable_since is None:
                    stable_since = now
                elif now - stable_since >= stable_for:
                    return True
            else:
                stable_since = None
            last_sig = sig
            time.sleep(0.25)
        return bool(last_sig)

    @classmethod
    def wait_for_iphone_network_interface(cls, timeout: float = 4.0) -> Optional[str]:
        """Polls for the NCM / Apple Ethernet network interface after USB mode switch."""
        start_t = time.time()
        while time.time() - start_t < timeout:
            iface = cls.find_iphone_network_interface()
            if iface:
                return iface
            time.sleep(0.5)
        return None

    CARPLAY_INTERFACE_DRIVERS = ("cdc_ncm", "cdc_ether")
    # ipheth is the kernel's *default handler* for Apple Personal Hotspot
    # tethering — never the CarPlay interface (#224 default-handler matching).
    DEFAULT_HANDLER_DRIVERS = ("ipheth",)

    @classmethod
    def _interface_match_priority(cls, driver_name: Optional[str]) -> Optional[int]:
        """CarPlay interface priority for a bound driver; None never matches."""
        if driver_name == "cdc_ncm":
            return 0
        if driver_name == "cdc_ether":
            return 1
        return None

    @classmethod
    def find_iphone_network_interface(cls) -> Optional[str]:
        """
        Scans sysfs on Linux or Get-NetAdapter on Windows for the Apple phone's
        CarPlay network interface. Prioritizes cdc_ncm; the ipheth default
        handler (Personal Hotspot) is never matched.
        """
        # 1. Linux sysfs scan
        if os.path.exists("/sys/class/net"):
            candidates = []
            vid_str = f"{cls.APPLE_VENDOR_ID:04x}"
            for iface_path in glob.glob("/sys/class/net/*"):
                iface_name = os.path.basename(iface_path)
                if iface_name == "lo":
                    continue

                # Fast-path: Check driver symlink directly (cdc_ncm has priority)
                driver_path = os.path.join(iface_path, "device", "driver")
                if os.path.exists(driver_path):
                    try:
                        driver_name = os.path.basename(os.path.realpath(driver_path))
                        priority = cls._interface_match_priority(driver_name)
                        if priority == 0:
                            return iface_name
                        elif priority == 1:
                            candidates.append((iface_name, driver_name))
                        elif priority is None:
                            # Bound to the default handler (ipheth) or another
                            # driver: this is not the CarPlay interface.
                            continue
                    except Exception:
                        pass

                # Deep sysfs crawl for idVendor == 05ac
                device_link = os.path.join(iface_path, "device")
                if os.path.exists(device_link):
                    try:
                        dev_dir = os.path.realpath(device_link)
                        for _ in range(6):
                            if not dev_dir or dev_dir in ["/", "/sys", "/sys/devices"]:
                                break
                            vendor_file = os.path.join(dev_dir, "idVendor")
                            if os.path.isfile(vendor_file):
                                with open(vendor_file, "r") as f:
                                    vid = f.read().strip().lower()
                                    if vid == vid_str:
                                        candidates.append((iface_name, "vendor_match"))
                                        break
                            dev_dir = os.path.dirname(dev_dir)
                    except Exception:
                        continue

            if candidates:
                candidates.sort(key=lambda item: (
                    cls._interface_match_priority(item[1])
                    if cls._interface_match_priority(item[1]) is not None else 9
                ))
                return candidates[0][0]

        # 2. Windows network adapter scan
        return cls._windows_apple_adapter_name()

    @classmethod
    def _windows_apple_adapter_name(cls) -> Optional[str]:
        """Windows fallback: the first Apple network adapter, if any."""
        try:
            from carplay.utils.platform import IS_WINDOWS as _IS_WIN2
        except Exception:
            import sys as _sys2
            _IS_WIN2 = os.name == "nt" or (_sys2.platform in ("win32", "msys", "cygwin"))
        if _IS_WIN2:
            try:
                import psutil, socket
                # Fast-path 1: Adapter with standard Apple tethering subnet (172.20.10.x)
                for iface_name, addrs in psutil.net_if_addrs().items():
                    for addr in addrs:
                        if addr.family == socket.AF_INET and addr.address.startswith("172.20.10."):
                            return iface_name
                # Fast-path 2: Adapter named Apple
                for iface_name in psutil.net_if_addrs().keys():
                    if "apple" in iface_name.lower():
                        return iface_name
            except Exception:
                pass
            try:
                cmd = ["powershell", "-NoProfile", "-Command", "Get-NetAdapter | Where-Object { $_.InterfaceDescription -match 'Apple' -or $_.Name -match 'Apple' } | Select-Object -ExpandProperty Name"]
                res = subprocess.run(cmd, capture_output=True, text=True, timeout=3)
                if res.returncode == 0 and res.stdout.strip():
                    return res.stdout.strip().splitlines()[0]
            except Exception:
                pass
        return None

    @classmethod
    def find_apple_default_handler_interface(cls) -> Optional[str]:
        """Returns the interface bound to the kernel's Apple default handler
        (ipheth / Personal Hotspot), which must be rebound to cdc_ncm before
        CarPlay can use the link. Explicit recovery path: never reported as the
        CarPlay interface."""
        if not os.path.exists("/sys/class/net"):
            return None
        for iface_path in glob.glob("/sys/class/net/*"):
            iface_name = os.path.basename(iface_path)
            driver_path = os.path.join(iface_path, "device", "driver")
            if os.path.exists(driver_path):
                try:
                    driver_name = os.path.basename(os.path.realpath(driver_path))
                    if driver_name in cls.DEFAULT_HANDLER_DRIVERS:
                        return iface_name
                except Exception:
                    continue
        return None

    @classmethod
    def get_interface_ipv4(cls, iface_name: str) -> Optional[str]:
        """Gets the IPv4 address assigned to a network interface."""
        from carplay.utils.platform import get_ipv4_of_interface

        return get_ipv4_of_interface(iface_name)

    @classmethod
    def get_interface_gateway(cls, iface_name: str) -> Optional[str]:
        """
        Determines the iPhone's IP address on the USB network link.
        Checks default route, ARP / neighbor cache, and standard Apple tethering subnet (172.20.10.1).
        """
        if sys.platform.startswith("linux"):
            try:
                # 1. Parse dev route for 'via <gateway>'
                res = subprocess.run(["ip", "-4", "route", "show", "dev", iface_name], capture_output=True, text=True, timeout=2)
                for line in res.stdout.splitlines():
                    parts = line.split()
                    if "via" in parts:
                        idx = parts.index("via")
                        if idx + 1 < len(parts):
                            return parts[idx + 1]

                # 2. Check ARP / Neighbor table on this interface
                res_neigh = subprocess.run(["ip", "-4", "neigh", "show", "dev", iface_name], capture_output=True, text=True, timeout=2)
                for line in res_neigh.stdout.splitlines():
                    parts = line.split()
                    if parts and not parts[0].startswith("fe80"):
                        return parts[0]
            except Exception:
                pass

        # 3. Subnet / IP-based fallback
        local_ip = cls.get_interface_ipv4(iface_name)
        if local_ip:
            # iOS Personal Hotspot over USB is universally 172.20.10.0/28 with iPhone at 172.20.10.1
            if local_ip.startswith("172.20.10."):
                return "172.20.10.1"
            parts = local_ip.split(".")
            if len(parts) == 4:
                return f"{parts[0]}.{parts[1]}.{parts[2]}.1"

        return "172.20.10.1"

    @classmethod
    def get_interface_ipv6_link_local(cls, iface_name: str) -> Optional[str]:
        """Gets the IPv6 link-local address assigned to a network interface (e.g. fe80::...)."""
        addresses = get_ipv6_link_locals(iface_name)
        return addresses[0] if addresses else None

    @classmethod
    def get_interface_mac(cls, iface_name: str) -> Optional[str]:
        """Gets the hardware MAC address of a network interface (e.g. 96:e6:58:13:c7:38)."""
        if sys.platform.startswith("linux"):
            mac_path = f"/sys/class/net/{iface_name}/address"
            if os.path.isfile(mac_path):
                try:
                    with open(mac_path, "r") as f:
                        mac = f.read().strip().lower()
                        if mac and len(mac) == 17:
                            return mac
                except Exception:
                    pass
        elif sys.platform == "win32":
            try:
                import psutil
                from psutil import AF_LINK
                for addr in psutil.net_if_addrs().get(iface_name, []):
                    if addr.family == AF_LINK and addr.address:
                        return addr.address.replace("-", ":").lower()
            except Exception:
                pass
            try:
                cmd = [
                    "powershell",
                    "-NoProfile",
                    "-Command",
                    f"(Get-NetAdapter -Name '{iface_name}').MacAddress",
                ]
                res = subprocess.run(cmd, capture_output=True, text=True, timeout=3)
                out = res.stdout.strip()
                if out:
                    return out.replace("-", ":").lower()
            except Exception:
                pass
        return None

    @classmethod
    def get_all_interface_ipv6_link_local(cls, iface_name: str) -> List[str]:
        """Gets all IPv6 link-local addresses assigned to a network interface."""
        return get_ipv6_link_locals(iface_name)

    @classmethod
    def _rebind_ipheth_to_cdc_ncm(cls, iface_name: str) -> bool:
        """
        Removes the ipheth kernel module and triggers a USB re-probe so that
        cdc_ncm binds the CDC-NCM interfaces in USB configuration #4.
        Returns True if the rebind appears to have worked.
        """
        import subprocess
        try:
            # 1. Unload ipheth module entirely
            subprocess.run(["modprobe", "-r", "ipheth"], capture_output=True, timeout=3)
            print("[USB] Módulo 'ipheth' descargado.")
        except Exception as e:
            print(f"[USB] No se pudo descargar ipheth: {e}")

        # 2. Ensure cdc_ncm is loaded
        try:
            subprocess.run(["modprobe", "cdc_ncm"], capture_output=True, timeout=2)
            subprocess.run(["modprobe", "cdc_ether"], capture_output=True, timeout=2)
        except Exception:
            pass

        # 3. Find the USB device path for the Apple device and trigger re-probe
        #    by toggling its authorized flag or writing to the USB bus driver's
        #    probe/bind mechanism.
        try:
            device_link = f"/sys/class/net/{iface_name}/device"
            if os.path.exists(device_link):
                usb_intf_dir = os.path.realpath(device_link)
                print(f"[USB] Interfaz USB sysfs: {usb_intf_dir}")

                # Walk up to the USB device node (parent of the interface node)
                usb_dev_dir = os.path.dirname(usb_intf_dir)
                auth_path = os.path.join(usb_dev_dir, "authorized")

                if os.path.exists(auth_path):
                    # Toggle authorized: 0 → 1 forces full re-enumeration
                    print("[USB] Forzando re-enumeración USB (authorized 0→1)...")
                    subprocess.run(["sh", "-c", f"echo 0 > {auth_path}"], timeout=2)
                    time.sleep(0.5)
                    subprocess.run(["sh", "-c", f"echo 1 > {auth_path}"], timeout=2)
                    time.sleep(2.0)
                else:
                    # Alternative: unbind the interface and re-bind via USB bus driver
                    intf_id = os.path.basename(usb_intf_dir)
                    unbind_path = "/sys/bus/usb/drivers/ipheth/unbind"
                    if os.path.exists(unbind_path):
                        subprocess.run(["sh", "-c", f"echo '{intf_id}' > {unbind_path}"], capture_output=True, timeout=2)
                        print(f"[USB] Unbind ipheth de {intf_id}")
                    # Try binding to cdc_ncm
                    bind_path = "/sys/bus/usb/drivers/cdc_ncm/bind"
                    if os.path.exists(bind_path):
                        subprocess.run(["sh", "-c", f"echo '{intf_id}' > {bind_path}"], capture_output=True, timeout=2)
                        print(f"[USB] Bind cdc_ncm a {intf_id}")
                    time.sleep(1.5)
        except Exception as e:
            print(f"[USB] Error en rebind USB: {e}")

        # 4. Verify the new interface is now cdc_ncm
        #    The interface name might change after re-enumeration, so re-scan
        new_iface = cls.wait_for_iphone_network_interface(timeout=5.0)
        if new_iface:
            driver_link2 = f"/sys/class/net/{new_iface}/device/driver"
            if os.path.exists(driver_link2):
                new_driver = os.path.basename(os.path.realpath(driver_link2))
                if new_driver == "cdc_ncm":
                    print(f"[USB] [+] Rebind exitoso: {new_iface} ahora usa 'cdc_ncm'")
                    return True
                else:
                    print(f"[USB] Rebind: interfaz {new_iface} aún usa '{new_driver}'")
        return False

    @classmethod
    def ensure_interface_ipv6(cls, iface_name: str) -> List[str]:
        """
        Ensures the network interface has an active link-local IPv6 address.
        CarPlay wired specification requires the host receiver to be fe80::2.
        Attempts to assign fe80::2/64 to the interface and enables IPv6 routing.
        """
        if not sys.platform.startswith("linux"):
            all_link_local = cls.get_all_interface_ipv6_link_local(iface_name) if iface_name else []
            actual = cls.get_interface_ipv6_link_local(iface_name) if iface_name else None
            if actual and actual not in all_link_local:
                all_link_local.append(actual)
            try:
                import socket
                for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET6):
                    addr = info[4][0].split("%")[0].strip()
                    if addr.lower().startswith("fe80:") and addr not in all_link_local:
                        all_link_local.append(addr)
            except Exception:
                pass
            if "fe80::2" not in all_link_local:
                all_link_local.insert(0, "fe80::2")
            return all_link_local

        if sys.platform.startswith("linux"):
            import shutil, subprocess
            ip_bin = shutil.which("ip") or "/usr/bin/ip"
            sysctl_bin = shutil.which("sysctl") or "/usr/bin/sysctl"
            iptables_bin = shutil.which("iptables") or "/usr/bin/iptables"
            ip6tables_bin = shutil.which("ip6tables") or "/usr/bin/ip6tables"
            # Harden the NCM link before addressing: a mid-session stall
            # (video+audio+RTSP frozen together while iAP2 bulk survives)
            # is the whole NCM netdev wedging. Best-effort only.
            nmcli_bin = shutil.which("nmcli")
            if nmcli_bin:
                try:
                    subprocess.run([nmcli_bin, "dev", "set", iface_name, "managed", "no"], capture_output=True, timeout=3)
                except Exception:
                    pass
            ethtool_bin = shutil.which("ethtool")
            if ethtool_bin:
                for args in (["-K", iface_name, "gro", "off", "gso", "off", "tso", "off"],):
                    try:
                        subprocess.run([ethtool_bin] + args, capture_output=True, timeout=3)
                    except Exception:
                        pass
            # Disable USB autosuspend for the backing USB device so the
            # kernel never parks the NCM function mid-stream.
            try:
                ctl = os.path.join("/sys/class/net", iface_name, "device", "power", "control")
                # Walk up a few levels (netdev -> interface -> device).
                for _ in range(4):
                    if os.path.exists(ctl):
                        try:
                            with open(ctl, "w") as f:
                                f.write("on")
                        except Exception:
                            pass
                        break
                    ctl = os.path.join(os.path.dirname(os.path.dirname(ctl)), "power", "control")
            except Exception:
                pass
            cmds = [
                [ip_bin, "link", "set", "dev", iface_name, "mtu", "1500"],
                [ip_bin, "link", "set", "dev", iface_name, "txqueuelen", "1000"],
                [ip_bin, "link", "set", "dev", iface_name, "up"],
                [sysctl_bin, "-w", f"net.ipv6.conf.{iface_name}.disable_ipv6=0"],
                [sysctl_bin, "-w", f"net.ipv6.conf.{iface_name}.accept_ra=2"],
                [sysctl_bin, "-w", f"net.ipv6.conf.{iface_name}.forwarding=0"],
                [ip_bin, "-6", "addr", "add", "fe80::2/64", "dev", iface_name, "nodad"],
                [ip_bin, "-6", "route", "add", "fe80::/64", "dev", iface_name],
            ]
            if ip6tables_bin:
                cmds.append([ip6tables_bin, "-I", "INPUT", "-i", iface_name, "-j", "ACCEPT"])
            if iptables_bin:
                cmds.append([iptables_bin, "-I", "INPUT", "-i", iface_name, "-j", "ACCEPT"])

            for cmd in cmds:
                try:
                    res = subprocess.run(cmd, capture_output=True, text=True, timeout=2)
                    if res.returncode != 0:
                        err = res.stderr.strip()
                        if "file exists" not in err.lower():
                            res_sudo = subprocess.run(["sudo", "-n"] + cmd, capture_output=True, text=True, timeout=2)
                            if res_sudo.returncode != 0 and "file exists" not in res_sudo.stderr.lower():
                                print(f"[USB] Config red ({cmd[1]}): {res_sudo.stderr.strip() or err}")
                except Exception as e:
                    print(f"[USB] Excepción al configurar red ({cmd}): {e}")

        all_link_local = cls.get_all_interface_ipv6_link_local(iface_name)
        actual = cls.get_interface_ipv6_link_local(iface_name)
        if actual and actual not in all_link_local:
            all_link_local.append(actual)

        # Check driver and operstate on Linux
        if sys.platform.startswith("linux"):
            driver_link = f"/sys/class/net/{iface_name}/device/driver"
            driver_name = os.path.basename(os.path.realpath(driver_link)) if os.path.exists(driver_link) else "desconocido"
            print(f"[USB] Interfaz {iface_name} utiliza el driver kernel: '{driver_name}'")

            # ─── Auto-fix: ipheth → cdc_ncm ───────────────────────────────
            if driver_name == "ipheth":
                print(f"[USB] [!] Driver 'ipheth' detectado — rebinding a cdc_ncm...")
                rebind_ok = cls._rebind_ipheth_to_cdc_ncm(iface_name)
                if rebind_ok:
                    # Re-read driver after rebind
                    driver_name = os.path.basename(os.path.realpath(driver_link)) if os.path.exists(driver_link) else "desconocido"
                    print(f"[USB] Driver tras rebind: '{driver_name}'")

            if driver_name == "ipheth":
                print(f"[USB] [!] ATENCIÓN: 'ipheth' sigue activo (Personal Hotspot USB, no CarPlay).")
                print(f"      Intenta: sudo modprobe -r ipheth && sudo modprobe cdc_ncm")
                print(f"      y desactiva 'Compartir Internet' en el iPhone.")

            operstate_path = f"/sys/class/net/{iface_name}/operstate"
            if os.path.exists(operstate_path):
                try:
                    with open(operstate_path, "r") as f:
                        state = f.read().strip()
                        if state.lower() == "down":
                            print(f"[USB] [!] ATENCIÓN: La interfaz {iface_name} está en estado DOWN.")
                            print(f"      Para habilitarla y permitir la transmisión de video:")
                            print(f"      sudo ip link set dev {iface_name} up")
                except Exception:
                    pass

            # Warm-up IPv6 neighbor discovery (NDP) across the link
            try:
                ping_bin = shutil.which("ping") or "/usr/bin/ping"
                subprocess.run([ping_bin, "-6", "-c", "2", "-W", "1", f"ff02::1%{iface_name}"], capture_output=True, timeout=2)
                neigh_res = subprocess.run([ip_bin, "-6", "neigh", "show", "dev", iface_name], capture_output=True, text=True, timeout=2)
                neigh_out = neigh_res.stdout.strip()
                if neigh_out:
                    print(f"[USB] Vecinos IPv6 (NDP) en {iface_name}:\n{neigh_out}")
            except Exception:
                pass

        if "fe80::2" in all_link_local:
            # fe80::2 is active on the interface; place it first canonically
            addresses: List[str] = ["fe80::2"]
            for addr in all_link_local:
                if addr != "fe80::2" and addr not in addresses:
                    addresses.append(addr)
            print(f"[USB] [+] Interfaz {iface_name} lista con fe80::2 (CarPlay Wired estándar)")
            return addresses
        else:
            print(f"[USB] [!] 'fe80::2' no asignada aún a la interfaz {iface_name}.")
            print(f"      Direcciones link-local detectadas: {all_link_local}")
            print(f"      Para forzar la asignación estándar de CarPlay:")
            print(f"      sudo ip link set dev {iface_name} up && sudo ip -6 addr add fe80::2/64 dev {iface_name}")
            return ["fe80::2"] + [a for a in all_link_local if a != "fe80::2"]
