"""Cross-platform helpers (Linux + Windows).

Centralizes OS detection and network-interface queries so transports,
diagnostics and audio sinks degrade gracefully instead of crashing on
the "wrong" OS. Stdlib only; ``psutil`` is used opportunistically when
installed (handy on Windows where /sys and `ip` don't exist).

PowerShell is always invoked through :func:`_run_powershell`, which pins
UTF-8 on both sides: Windows PowerShell otherwise encodes piped output with
the console/OEM code page, which mangles non-ASCII adapter and device names
(or drops the whole query) depending on the system locale.
"""

import contextlib
import os
import shutil
import socket
import subprocess
import sys

def _detect_windows() -> bool:
    """True on native Windows *and* MSYS2/Cygwin shells (UCRT64, MINGW, Git-Bash).

    In those shells ``sys.platform`` is ``msys``/``cygwin`` while ``os.name``
    stays ``nt`` — checking only ``win32`` misdetects Windows as Linux and
    prints Linux-only errors (D-Bus/MPRIS, BlueZ) on Windows.
    """
    try:
        plat = (sys.platform or "").lower()
    except Exception:
        plat = ""
    if os.name == "nt":
        return True
    return plat in ("win32", "msys", "cygwin") or plat.startswith(("msys", "cygwin", "mingw"))


IS_WINDOWS = _detect_windows()
IS_LINUX = sys.platform.startswith("linux") and os.name == "posix" and not IS_WINDOWS
IS_MAC = sys.platform == "darwin"
IS_POSIX = os.name == "posix"


def has_tool(name: str) -> bool:
    """True when an external helper binary is on PATH."""
    try:
        return shutil.which(name) is not None
    except Exception:
        return False


def _ps_quote(value) -> str:
    """Single-quotes a value for a PowerShell command (embedded quotes doubled)."""
    return "'" + str(value).replace("'", "''") + "'"


def _run_powershell(command: str, timeout: float = 5.0):
    """Runs a PowerShell command with UTF-8 pipes; None when it cannot start.

    ``capture_output`` plus ``text=True`` alone would decode with the locale
    codec, so a device named "iPhone de Álvaro" becomes mojibake or raises
    ``UnicodeDecodeError`` on a Spanish Windows install. Forcing the console
    output encoding to UTF-8 and decoding the same way makes the helper
    locale-independent. ``errors="replace"`` guarantees a usable string even
    when the host refuses to change the encoding.
    """
    script = (
        "$OutputEncoding=[Text.UTF8Encoding]::new($false); "
        "try { [Console]::OutputEncoding=$OutputEncoding } catch {}; " + command
    )
    try:
        return subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except Exception:
        return None


def _psutil_addrs():
    try:
        import psutil  # type: ignore

        return psutil.net_if_addrs()
    except Exception:
        return None


def list_net_interfaces():
    """Returns interface/adapter names on any OS. Never raises."""
    addrs = _psutil_addrs()
    if addrs:
        try:
            return sorted(addrs.keys())
        except Exception:
            pass
    if IS_LINUX and os.path.exists("/sys/class/net"):
        try:
            import glob

            return sorted(
                os.path.basename(p)
                for p in glob.glob("/sys/class/net/*")
                if os.path.basename(p) != "lo"
            )
        except Exception:
            pass
    if IS_WINDOWS:
        try:
            res = _run_powershell(
                "Get-NetAdapter | Select-Object -ExpandProperty Name", timeout=4
            )
            if res is not None and res.returncode == 0:
                names = [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]
                if names:
                    return names
        except Exception:
            pass
    try:
        return sorted(name for _idx, name in socket.if_nameindex())
    except Exception:
        return []


def get_ipv4_of_interface(iface_name: str):
    """Returns the IPv4 address of an interface, or None. Never raises."""
    if not iface_name:
        return None
    addrs = _psutil_addrs()
    if addrs:
        try:
            import socket as _sock

            for addr in addrs.get(iface_name, []):
                if getattr(addr, "family", None) == _sock.AF_INET and getattr(
                    addr, "address", None
                ):
                    ip = addr.address.split("%")[0]
                    if ip and not ip.startswith("127."):
                        return ip
        except Exception:
            pass
    if IS_LINUX:
        try:
            res = subprocess.run(
                ["ip", "-4", "addr", "show", iface_name],
                capture_output=True,
                text=True,
                timeout=2,
            )
            for line in (res.stdout or "").splitlines():
                line = line.strip()
                if line.startswith("inet "):
                    return line.split()[1].split("/")[0]
        except Exception:
            pass
    elif IS_WINDOWS:
        try:
            res = _run_powershell(
                f"(Get-NetIPAddress -InterfaceAlias {_ps_quote(iface_name)} -AddressFamily IPv4"
                " | Where-Object IPAddress -notlike '127.*'"
                " | Select-Object -ExpandProperty IPAddress)",
                timeout=4,
            )
            if res is not None and res.returncode == 0:
                for ln in (res.stdout or "").splitlines():
                    ip = ln.strip().split("%")[0]
                    if ip and not ip.startswith("127."):
                        return ip
        except Exception:
            pass
    return None


def get_interface_driver_name(iface_name: str):
    """Driver/description behind an interface, or None when unknown.

    Linux reads the sysfs driver symlink (``cdc_ncm``, ``brcmfmac``...);
    Windows asks the adapter's ``InterfaceDescription``. Diagnostics uses
    this so a Linux-only sysfs path is never assumed on Windows.
    """
    if not iface_name:
        return None
    if IS_LINUX:
        link = f"/sys/class/net/{iface_name}/device/driver"
        try:
            if os.path.exists(link):
                name = os.path.basename(os.path.realpath(link))
                return name or None
        except OSError:
            return None
        return None
    if IS_WINDOWS:
        res = _run_powershell(
            f"(Get-NetAdapter -Name {_ps_quote(iface_name)} -ErrorAction SilentlyContinue)"
            ".InterfaceDescription",
            timeout=4,
        )
        if res is not None and res.returncode == 0:
            for line in (res.stdout or "").splitlines():
                name = line.strip()
                if name:
                    return name
    return None


def usbmux_reachable(host: str = "127.0.0.1", port: int = 27015, timeout: float = 1.0) -> bool:
    """True when something answers the usbmux port (usbmuxd/AMDS). Never raises."""
    try:
        import socket as _sock

        s = _sock.create_connection((host, port), timeout=timeout)
        try:
            s.close()
        except Exception:
            pass
        return True
    except Exception:
        return False


def list_apple_usb_pnp():
    """Apple USB devices visible to the OS PnP layer (VID_05AC).

    On Windows pyusb/libusb cannot see the iPhone (Apple's own driver
    owns it), so this CIM query is the reliable "is it plugged in" check.
    Returns a list of {name, status, instance_id}; [] elsewhere/on error.
    Never raises.
    """
    if not IS_WINDOWS:
        return []
    try:
        import json as _json

        res = _run_powershell(
            "Get-PnpDevice -PresentOnly | Where-Object HardwareID -match 'VID_05AC'"
            " | Select-Object FriendlyName, Status, InstanceId | ConvertTo-Json",
            timeout=6,
        )
        if res is None:
            return []
        raw = (res.stdout or "").strip()
        if not raw:
            return []
        data = _json.loads(raw)
        if isinstance(data, dict):
            data = [data]
        out = []
        for item in data:
            if not isinstance(item, dict):
                continue
            out.append(
                {
                    "name": str(item.get("FriendlyName") or "Apple USB device"),
                    "status": str(item.get("Status") or "Unknown"),
                    "instance_id": str(item.get("InstanceId") or ""),
                }
            )
        return out
    except Exception:
        return []


def apple_mobile_service_status():
    """Status of Apple's usbmux service (AMDS) on Windows: Running/Stopped/None.

    None also means "not Windows" or "service not installed" (iTunes /
    Apple Devices app missing). Never raises.
    """
    if not IS_WINDOWS:
        return None
    for svc in ("Apple Mobile Device Service", "AppleMobileDeviceService"):
        try:
            res = _run_powershell(
                f"(Get-Service -Name {_ps_quote(svc)} -ErrorAction SilentlyContinue).Status",
                timeout=5,
            )
            if res is None:
                continue
            status = (res.stdout or "").strip()
            if status:
                return status
        except Exception:
            continue
    return None


def get_ipv6_link_locals(iface_name: str):
    """Returns every fe80:: address of an interface. Never raises.

    Single implementation for usb, hotspot and diagnostics code: psutil first,
    then the fastest native source per OS (procfs/`ip` on Linux, PowerShell on
    Windows) when psutil has no answer.
    """
    out = []

    def _add(value):
        ip = (value or "").split("%")[0].strip()
        if ip.lower().startswith("fe80:") and ip not in out:
            out.append(ip)

    if not iface_name:
        return out
    addrs = _psutil_addrs()
    if addrs:
        try:
            for addr in addrs.get(iface_name, []):
                if getattr(addr, "family", None) == socket.AF_INET6:
                    _add(getattr(addr, "address", None))
            if out:
                return out
        except Exception:
            pass

    if IS_LINUX:
        if os.path.exists("/proc/net/if_inet6"):
            try:
                import ipaddress

                with open("/proc/net/if_inet6", "r", encoding="ascii", errors="replace") as handle:
                    for line in handle:
                        parts = line.strip().split()
                        if len(parts) >= 6 and parts[5] == iface_name:
                            raw = parts[0]
                            groups = [raw[i:i + 4] for i in range(0, 32, 4)]
                            _add(str(ipaddress.IPv6Address(":".join(groups))))
            except Exception:
                pass
        try:
            res = subprocess.run(
                ["ip", "-6", "addr", "show", "dev", iface_name],
                capture_output=True,
                text=True,
                timeout=2,
            )
            for line in (res.stdout or "").splitlines():
                if line.strip().startswith("inet6 "):
                    _add(line.split()[1].split("/")[0])
        except Exception:
            pass
    elif IS_WINDOWS:
        try:
            res = _run_powershell(
                f"(Get-NetIPAddress -InterfaceAlias {_ps_quote(iface_name)} -AddressFamily IPv6"
                " | Where-Object IPAddress -like 'fe80*'"
                " | Select-Object -ExpandProperty IPAddress)",
                timeout=3,
            )
            if res is None:
                return out
            for line in (res.stdout or "").strip().splitlines():
                _add(line)
        except Exception:
            pass
    return out


_ALSA_HANDLER_REF = None

# Internal/virtual ALSA plugins that are not physical/usable audio endpoints.
# Probing these with snd_pcm_open causes locks, ALSA library stderr dumps
# (e.g. "pcm_dmix.c unable to open slave"), and multi-second UI freezes.
_ALSA_INTERNAL_NAMES = frozenset(
    {
        "dmix",
        "dsnoop",
        "surround40",
        "surround41",
        "surround50",
        "surround51",
        "surround71",
        "iec958",
        "spdif",
        "samplerate",
        "speexrate",
        "lavrate",
        "upmix",
        "vdownmix",
        "null",
    }
)


def is_alsa_internal_device(name: str) -> bool:
    """True if name is an internal ALSA plugin/slave rather than a usable endpoint."""
    folded = str(name or "").casefold().strip()
    for prefix in _ALSA_INTERNAL_NAMES:
        if (
            folded == prefix
            or folded.startswith(f"{prefix}:")
            or folded.startswith(f"{prefix} ")
        ):
            return True
    return False


def suppress_alsa_errors():
    """Silences ALSA's default C-level stderr error output (e.g. snd_pcm_dmix_open)."""
    global _ALSA_HANDLER_REF
    if not IS_LINUX:
        return
    try:
        import ctypes

        asound = ctypes.cdll.LoadLibrary("libasound.so.2")
        handler_t = ctypes.CFUNCTYPE(
            None,
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.c_char_p,
        )
        handler = handler_t(lambda *args: None)
        asound.snd_lib_error_set_handler(handler)
        _ALSA_HANDLER_REF = handler
    except Exception:
        pass


@contextlib.contextmanager
def suppress_c_stderr():
    """Temporarily silences file descriptor 2 (stderr) during PortAudio C probing on Linux."""
    if not IS_LINUX:
        yield
        return
    try:
        stderr_fd = 2
        devnull = os.open(os.devnull, os.O_WRONLY)
        old_stderr = os.dup(stderr_fd)
        try:
            os.dup2(devnull, stderr_fd)
            yield
        finally:
            os.dup2(old_stderr, stderr_fd)
            os.close(old_stderr)
            os.close(devnull)
    except Exception:
        yield

