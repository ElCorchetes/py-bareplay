"""
Linux BlueZ Bluetooth RFCOMM service for Wireless Apple CarPlay.
Advertises the CarPlay iAP2 RFCOMM channel, handles automatic pairing via BlueZ agent,
and actively connects to the iPhone's CarPlay RFCOMM service (00000000-deca-fade-deca-deafdecacafe)
matching the Apple CarPlay Head Unit specification and DiPlay architecture.
"""

import os
import re
import socket
import subprocess
import threading
import time
from typing import Callable, Optional, List, Tuple

from carplay.utils.redact import redact_id


class BluezPairingAgent:
    """
    Persistent BlueZ agent that auto-authorizes pairing, PIN, and connection
    requests from iPhones without requiring user terminal input.
    """

    def __init__(self, device_name: str = "", on_device_event: Optional[Callable[[str], None]] = None):
        if not device_name:
            from carplay.utils.paths import default_car_name
            device_name = default_car_name()
        self.device_name = device_name
        self.on_device_event = on_device_event
        self.process: Optional[subprocess.Popen] = None
        self.running = False
        self._thread: Optional[threading.Thread] = None

    def start(self):
        try:
            self.process = subprocess.Popen(
                ["bluetoothctl"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
            )
            self.running = True
            self._thread = threading.Thread(target=self._monitor_agent, daemon=True, name="CarPlay-BlueZAgent")
            self._thread.start()

            setup_commands = [
                "power on\n",
                "discoverable-timeout 0\n",
                "discoverable on\n",
                "pairable on\n",
                "agent NoInputNoOutput\n",
                "default-agent\n",
                f"system-alias '{self.device_name}'\n",
            ]
            for cmd in setup_commands:
                if self.process and self.process.stdin:
                    self.process.stdin.write(cmd)
                    self.process.stdin.flush()
                    time.sleep(0.05)
            print(f"[BluetoothAgent] Agente BlueZ iniciado y visible como '{self.device_name}'.")
        except Exception as e:
            print(f"[BluetoothAgent] Aviso al iniciar agente BlueZ: {e}")

    def _monitor_agent(self):
        if not self.process or not self.process.stdout:
            return
        while self.running and self.process.poll() is None:
            try:
                line = self.process.stdout.readline()
                if not line:
                    break
                line_lower = line.lower()

                # Extract MAC address if present in line
                mac_match = re.search(r"([0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5})", line)
                dev_mac = mac_match.group(1).upper() if mac_match else None

                # BlueZ prompts for numeric comparison or service authorization
                if any(prompt in line_lower for prompt in [
                    "confirm passkey", "authorize service", "request confirmation",
                    "accept pairing", "authorize name", "(yes/no):"
                ]):
                    print(f"[BluetoothAgent] Auto-autorizando solicitud: {line.strip()}")
                    if self.process and self.process.stdin:
                        self.process.stdin.write("yes\n")
                        self.process.stdin.flush()
                    if dev_mac and self.process and self.process.stdin:
                        # Trust device immediately so it can auto-reconnect without prompting
                        self.process.stdin.write(f"trust {dev_mac}\n")
                        self.process.stdin.flush()
                    if dev_mac and self.on_device_event:
                        self.on_device_event(dev_mac)

                elif dev_mac and any(kw in line_lower for kw in ["connected: yes", "paired: yes", "bonded: yes"]):
                    print(f"[BluetoothAgent] Dispositivo detectado: {redact_id(dev_mac)} ({line.strip()})")
                    if self.process and self.process.stdin:
                        self.process.stdin.write(f"trust {dev_mac}\n")
                        self.process.stdin.flush()
                    if self.on_device_event:
                        self.on_device_event(dev_mac)

            except Exception:
                break

    def stop(self):
        self.running = False
        if self.process:
            try:
                if self.process.stdin:
                    self.process.stdin.write("quit\n")
                    self.process.stdin.flush()
            except Exception:
                pass
            try:
                self.process.terminate()
                self.process.wait(timeout=1.0)
            except Exception:
                pass
            self.process = None


class LinuxBluetoothRfcommServer:
    # 00000000-deca-fade-deca-deafdecacaff is the Apple CarPlay Accessory SDP UUID
    CARPLAY_ACCESSORY_UUID = "00000000-deca-fade-deca-deafdecacaff"
    # 00000000-deca-fade-deca-deafdecacafe is the Apple CarPlay Client (iPhone) SDP UUID
    CARPLAY_CLIENT_UUID = "00000000-deca-fade-deca-deafdecacafe"

    def __init__(
        self,
        on_duplex_stream: Callable[[Callable[[bytes], None], Callable[[bytes], None]], None],
        device_name: str = "",
    ):
        self.on_duplex_stream = on_duplex_stream
        self.device_name = device_name
        self.server_sock: Optional[socket.socket] = None
        self.active_sock: Optional[socket.socket] = None
        self.agent: Optional[BluezPairingAgent] = None
        self.running = False
        self._thread_accept: Optional[threading.Thread] = None
        self._thread_connector: Optional[threading.Thread] = None
        self._recheck_event = threading.Event()
        self._stream_lock = threading.Lock()
        self._has_active_stream = False

    @property
    def is_connected(self) -> bool:
        with self._stream_lock:
            return self._has_active_stream

    @staticmethod
    def get_local_bluetooth_mac(runner=None) -> Optional[str]:
        """
        Discovers the Bluetooth adapter MAC address (BD_ADDR) on Linux.
        Checks sysfs (/sys/class/bluetooth/*/address) first, then bluetoothctl, then hciconfig.
        """
        bt_dir = "/sys/class/bluetooth"
        if os.path.isdir(bt_dir):
            try:
                for adapter in sorted(os.listdir(bt_dir)):
                    addr_path = os.path.join(bt_dir, adapter, "address")
                    if os.path.isfile(addr_path):
                        with open(addr_path, "r") as f:
                            mac = f.read().strip().upper()
                            if re.match(r"^([0-9A-F]{2}:){5}[0-9A-F]{2}$", mac) and mac != "00:00:00:00:00:00":
                                return mac
            except Exception:
                pass

        runner = runner or (lambda cmd: subprocess.run(cmd, capture_output=True, text=True, timeout=2))
        try:
            res = runner(["bluetoothctl", "list"])
            out = (res.stdout if hasattr(res, "stdout") else (res[1] if isinstance(res, tuple) else "")) or ""
            match = re.search(r"Controller\s+(([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2})", out)
            if match:
                return match.group(1).upper()
        except Exception:
            pass

        try:
            res = runner(["hciconfig"])
            out = (res.stdout if hasattr(res, "stdout") else (res[1] if isinstance(res, tuple) else "")) or ""
            match = re.search(r"BD Address:\s+(([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2})", out)
            if match:
                return match.group(1).upper()
        except Exception:
            pass

        return None

    @staticmethod
    def parse_devices_output(output: str) -> List[Tuple[str, str]]:
        """Parses 'Device XX:XX:XX:XX:XX:XX Device Name' lines from bluetoothctl output."""
        devices = []
        if not output:
            return devices
        for line in output.splitlines():
            line = line.strip()
            parts = line.split()
            if len(parts) >= 2 and parts[0] == "Device":
                mac = parts[1].upper()
                name = " ".join(parts[2:]) if len(parts) > 2 else "Unknown"
                devices.append((mac, name))
        return devices

    @staticmethod
    def get_paired_devices(runner=None) -> List[Tuple[str, str]]:
        runner = runner or (lambda cmd: subprocess.run(cmd, capture_output=True, text=True, timeout=2))
        try:
            res = runner(["bluetoothctl", "paired-devices"])
            out = (res.stdout if hasattr(res, "stdout") else (res[1] if isinstance(res, tuple) else "")) or ""
            return LinuxBluetoothRfcommServer.parse_devices_output(out)
        except Exception:
            return []

    @staticmethod
    def get_connected_devices(runner=None) -> List[Tuple[str, str]]:
        runner = runner or (lambda cmd: subprocess.run(cmd, capture_output=True, text=True, timeout=2))
        try:
            res = runner(["bluetoothctl", "devices", "Connected"])
            out = (res.stdout if hasattr(res, "stdout") else (res[1] if isinstance(res, tuple) else "")) or ""
            return LinuxBluetoothRfcommServer.parse_devices_output(out)
        except Exception:
            return []

    @staticmethod
    def find_iphone_rfcomm_channel(device_mac: str, runner=None) -> int:
        """
        Queries SDP on the remote iPhone for the Apple CarPlay UUID
        (00000000-deca-fade-deca-deafdecacafe) to find its RFCOMM channel.
        Defaults to 1 if not discoverable via SDP.
        """
        runner = runner or (lambda cmd: subprocess.run(cmd, capture_output=True, text=True, timeout=3))
        try:
            res = runner(["sdptool", "search", "--bdaddr", device_mac, LinuxBluetoothRfcommServer.CARPLAY_CLIENT_UUID])
            out = (res.stdout if hasattr(res, "stdout") else (res[1] if isinstance(res, tuple) else "")) or ""
            match = re.search(r"Channel:\s*(\d+)", out)
            if match:
                return int(match.group(1))
        except Exception:
            pass
        return 1

    @staticmethod
    def select_target_iphone(
        connected: List[Tuple[str, str]],
        paired: List[Tuple[str, str]],
    ) -> Optional[Tuple[str, str]]:
        """
        Selects the best iPhone candidate to connect to, following DiPlay's selection precedence:
        1. A connected device with 'iPhone' in its name.
        2. Any connected device.
        3. A paired device with 'iPhone' in its name.
        4. If only one device is paired in total, that device.
        """
        for mac, name in connected:
            if "iphone" in name.lower():
                return mac, name

        if connected:
            return connected[0]

        for mac, name in paired:
            if "iphone" in name.lower():
                return mac, name

        if len(paired) == 1:
            return paired[0]

        return None

    def start(self, channel: int = 1):
        """Starts the RFCOMM listening socket, BlueZ agent, and outbound connector worker."""
        try:
            from carplay.utils.platform import IS_LINUX, IS_WINDOWS
        except Exception:
            import sys as _sys
            _p = (getattr(_sys, "platform", "") or "").lower()
            IS_WINDOWS = os.name == "nt" or _p in ("win32", "msys", "cygwin")
            IS_LINUX = _p.startswith("linux") and not IS_WINDOWS

        self.running = True

        if IS_WINDOWS:
            print("[Bluetooth] En Windows el enlace inicial va por USB o Wi-Fi directo (sin BlueZ).")

        if IS_LINUX:
            # 1. Start persistent pairing agent with instant event trigger
            def on_bt_event(mac: str):
                self._recheck_event.set()

            self.agent = BluezPairingAgent(device_name=self.device_name, on_device_event=on_bt_event)
            self.agent.start()

            # 2. Configure Class of Device for Car Audio / Hands-free (0x240408)
            try:
                subprocess.run(["hciconfig", "hci0", "class", "0x240408"], capture_output=True, timeout=2)
            except Exception:
                pass

            # 3. Register SDP profile via busctl (BlueZ ProfileManager1) and sdptool
            try:
                busctl_cmd = [
                    "busctl", "call", "org.bluez", "/org/bluez", "org.bluez.ProfileManager1",
                    "RegisterProfile", "osa{sv}", "/carplay/rfcomm", self.CARPLAY_ACCESSORY_UUID,
                    2, "Channel", "q", str(channel), "Name", "s", "Apple CarPlay"
                ]
                subprocess.run(busctl_cmd, capture_output=True, timeout=2)
            except Exception:
                pass

            for sdp_cmd in [
                ["sdptool", "add", f"--channel={channel}", self.CARPLAY_ACCESSORY_UUID],
                ["sdptool", "add", f"--channel={channel}", "SP"],
            ]:
                try:
                    res = subprocess.run(sdp_cmd, capture_output=True, timeout=2)
                    if res.returncode == 0:
                        print(f"[Bluetooth] Registro SDP añadido: {sdp_cmd[-1]}")
                        break
                except Exception:
                    pass

            print(f"[Bluetooth] Adaptador activo y visible como '{self.device_name}'.")
            print(f"            -> En tu iPhone abre Ajustes > General > CarPlay (o Ajustes > Bluetooth) y toca '{self.device_name}'.")

            # 4. Start active outbound connector thread (Head Unit connects to iPhone's CarPlay service)
            self._thread_connector = threading.Thread(
                target=self._outbound_connector_loop,
                daemon=True,
                name="CarPlay-BT-Connector",
            )
            self._thread_connector.start()

        # 5. Start inbound RFCOMM listener (dual mode: accepts inbound or connects outbound)
        try:
            if hasattr(socket, "AF_BLUETOOTH") and hasattr(socket, "BTPROTO_RFCOMM"):
                sock = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_STREAM, socket.BTPROTO_RFCOMM)
                bound = False
                last_err = None
                for candidate_addr in ["00:00:00:00:00:00", ""]:
                    try:
                        sock.bind((candidate_addr, channel))
                        bound = True
                        break
                    except Exception as e:
                        last_err = e
                        continue

                if bound:
                    sock.listen(1)
                    self.server_sock = sock
                    self._thread_accept = threading.Thread(target=self._run_accept, daemon=True, name="CarPlay-BT-RFCOMM")
                    self._thread_accept.start()
                    print(f"[Bluetooth] Servidor RFCOMM escuchando en canal {channel}")
                else:
                    print(f"[Bluetooth] Aviso: Servidor RFCOMM entrante no disponible ({last_err}); modo saliente activo.")
        except Exception as e:
            print(f"[Bluetooth] Aviso Bluetooth socket: {e}")

    def stop(self):
        self.running = False
        self._recheck_event.set()

        if self.agent:
            try:
                self.agent.stop()
            except Exception:
                pass
            self.agent = None

        if self.server_sock:
            try:
                self.server_sock.close()
            except Exception:
                pass
            self.server_sock = None

        with self._stream_lock:
            if self.active_sock:
                try:
                    self.active_sock.close()
                except Exception:
                    pass
                self.active_sock = None
            self._has_active_stream = False

    def _handle_connected_socket(self, sock: socket.socket, info_str: str):
        """Bridges an established RFCOMM socket (inbound or outbound) to the duplex stream."""
        with self._stream_lock:
            if self._has_active_stream:
                try:
                    sock.close()
                except Exception:
                    pass
                return
            self._has_active_stream = True
            self.active_sock = sock

        print(f"[Bluetooth] Canal de transporte RFCOMM activo con {info_str}")

        def send_func(data: bytes):
            try:
                sock.sendall(data)
            except Exception:
                pass

        def register_reader(data_handler: Callable[[bytes], None]):
            def _reader_worker():
                try:
                    while self.running:
                        chunk = sock.recv(2048)
                        if not chunk:
                            break
                        data_handler(chunk)
                except Exception:
                    pass
                finally:
                    with self._stream_lock:
                        self._has_active_stream = False
                        if self.active_sock is sock:
                            self.active_sock = None
                    try:
                        sock.close()
                    except Exception:
                        pass
                    print(f"[Bluetooth] Canal de transporte RFCOMM cerrado con {info_str}")
                    self._recheck_event.set()

            t = threading.Thread(
                target=_reader_worker,
                daemon=True,
                name="CarPlay-BT-Reader",
            )
            t.start()

        self.on_duplex_stream(send_func, register_reader)

    def _run_accept(self):
        while self.running and self.server_sock:
            try:
                client_sock, client_info = self.server_sock.accept()
                print(f"[Bluetooth] Conexión RFCOMM entrante aceptada desde {client_info}")
                self._handle_connected_socket(client_sock, str(client_info))
            except Exception:
                if not self.running:
                    break

    def _outbound_connector_loop(self):
        """
        Actively checks for paired / connected iPhones in BlueZ and connects
        to the iPhone's CarPlay service (00000000-deca-fade-deca-deafdecacafe)
        matching the official Apple CarPlay architecture and DiPlay.
        """
        while self.running:
            if not self.is_connected:
                try:
                    connected = self.get_connected_devices()
                    paired = self.get_paired_devices()
                    target = self.select_target_iphone(connected, paired)

                    if target:
                        target_mac, target_name = target
                        self._connect_outbound(target_mac, target_name)
                except Exception:
                    pass

            self._recheck_event.wait(timeout=2.0)
            self._recheck_event.clear()

    def _connect_outbound(self, target_mac: str, target_name: str) -> bool:
        """Attempts outbound RFCOMM connection to the iPhone with bounded retries."""
        channel = self.find_iphone_rfcomm_channel(target_mac)
        channels_to_try = [channel] + [c for c in [1, 2, 25, 3] if c != channel]

        print(f"[Bluetooth] Conectando RFCOMM saliente con iPhone '{target_name}' ({redact_id(target_mac)}) en canal {channel}...")
        for ch in channels_to_try:
            if not self.running or self.is_connected:
                return False
            try:
                sock = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_STREAM, socket.BTPROTO_RFCOMM)
                sock.settimeout(3.5)
                sock.connect((target_mac, ch))
                sock.settimeout(None)
                print(f"[Bluetooth] ¡Conexión RFCOMM establecida con {target_name} ({redact_id(target_mac)}) en canal {ch}!")
                self._handle_connected_socket(sock, f"{target_name} ({target_mac})")
                return True
            except Exception:
                try:
                    sock.close()
                except Exception:
                    pass
                time.sleep(0.3)
        return False
