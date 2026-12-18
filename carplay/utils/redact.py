"""Single owner for masking device identifiers and secrets on their way out.

Every value that leaves the receiver passes one of these boundaries:

* the console (``sys.stdout``/``sys.stderr``) — covered by
  :func:`install_output_redaction`, which wraps both streams once;
* the UI status sinks (``CarPlayWindow.set_connection_status`` and
  ``CarPlayMapWindow.set_status``) — covered by :func:`scrub_text`;
* shareable support artifacts (``diagnostics.export_diagnostic_report`` and
  ``diagnostics.backup_settings``) — covered by :func:`scrub_data`.

Masking policy lives only here so a new log line cannot invent its own format.
Values that are *functionally required* on disk (identity, pairing records
and the Wi-Fi passphrase in the data directory) are not touched: redacting
them would break pairing or the hotspot.

Identifiers are masked but stay correlatable: a MAC keeps its first and last
octet (``70:***:53``), long serials keep their ends (``0000***802E``), and
opaque key material is replaced wholesale (``<redacted:64-hex>``). The masks
are ASCII on purpose: diagnostics prints on consoles that are not UTF-8.
"""

import io
import re
import sys
import threading
from typing import Any, List

MASK = "***"
SECRET_MASK = "<redacted>"

_HEX = "0-9A-Fa-f"
_HEX_RE = re.compile(rf"[{_HEX}]+")

# 00:11:22:33:44:55 / 00-11-22-33-44-55
_MAC_RE = re.compile(rf"(?<![{_HEX}])(?:[{_HEX}]{{2}}[:-]){{5}}[{_HEX}]{{2}}(?![{_HEX}])")
# Apple UDID (00008030-001A2C3E0E38802E), UUID pairing ids (8-4-4-4-12) and the
# older 8-16-8 form all reduce to a dashed identifier.
_DASHED_ID_RE = re.compile(
    rf"(?<![{_HEX}-])[{_HEX}]{{8}}-(?:[{_HEX}]{{16}}|(?:[{_HEX}]{{4}}[-]){{3}}[{_HEX}]{{12}})(?![{_HEX}-])"
)
# usbmuxd strips the dashes from the UDID (24 hex characters).
_UDID_SERIAL_RE = re.compile(rf"(?<![{_HEX}])[{_HEX}]{{24}}(?![{_HEX}])")
# 32+ hex is key material / digests (pairing keys are 64 hex, SHA-1 UDIDs 40).
_LONG_HEX_RE = re.compile(rf"(?<![{_HEX}])[{_HEX}]{{32,}}(?![{_HEX}])")

_SECRETS_LOCK = threading.Lock()
_SECRETS: List[str] = []

# Keys whose values are identifier- or secret-shaped when an artifact is
# exported. They are matched as normalized fragments so ``wifi_password`` and
# ``SerialNumber`` are both covered.
_IDENTIFIER_MARKERS = (
    "serial",
    "udid",
    "imei",
    "meid",
    "mac",
    "bssid",
    "wifiaddress",
    "wlanaddress",
    "bluetoothaddress",
    "btaddress",
    "controllerid",
    "instanceid",
    "uniqueidentifier",
    "pairingid",
    "phonenumber",
)
_SECRET_MARKERS = ("password", "passphrase", "privatekey", "secret", "bearer")
_PLACEHOLDERS = {"unknown", "none", "n/a", "null", "undefined", "-"}


def _mask_token(token: str) -> str:
    """Keeps the ends of an identifier so logs remain correlatable."""
    length = len(token)
    if length >= 20:
        return f"{token[:4]}{MASK}{token[-4:]}"
    if length >= 6:
        return f"{token[:2]}{MASK}{token[-2:]}"
    return MASK


def _mask_mac(match: "re.Match") -> str:
    parts = match.group(0).replace("-", ":").split(":")
    return f"{parts[0]}:{MASK}:{parts[-1]}"


def redact_id(value: Any) -> str:
    """Masks one known identifier (UDID, serial, MAC, pairing/controller id).

    Use this at the point where a value is *known* to be an identifier: unlike
    :func:`scrub_text` it also masks serials that are not hex, such as Apple's
    alphanumeric ``F17…`` serials.
    """
    if value is None:
        return "None"
    text = str(value).strip()
    if not text:
        return MASK
    if text.lower() in _PLACEHOLDERS:
        return text
    mac = _MAC_RE.fullmatch(text)
    if mac is not None:
        return _mask_mac(mac)
    if _HEX_RE.fullmatch(text) and len(text) >= 32:
        return f"<redacted:{len(text)}-hex>"
    return _mask_token(text)


def register_secret(value: Any) -> None:
    """Registers a human-readable secret (e.g. the Wi-Fi passphrase) so any
    occurrence of it is removed from emitted text, whatever the message."""
    if value is None:
        return
    text = str(value)
    if len(text) < 4:  # too short to search for without destroying output
        return
    with _SECRETS_LOCK:
        if text not in _SECRETS:
            _SECRETS.append(text)


def scrub_text(text: str) -> str:
    """Masks every identifier and registered secret inside free-form text."""
    if not text:
        return text
    try:
        with _SECRETS_LOCK:
            secrets = tuple(sorted(_SECRETS, key=len, reverse=True))
        for secret in secrets:
            if secret in text:
                text = text.replace(secret, SECRET_MASK)

        text = _MAC_RE.sub(_mask_mac, text)
        text = _DASHED_ID_RE.sub(lambda m: _mask_token(m.group(0)), text)
        text = _UDID_SERIAL_RE.sub(lambda m: _mask_token(m.group(0)), text)
        text = _LONG_HEX_RE.sub(lambda m: f"<redacted:{len(m.group(0))}-hex>", text)
        return text
    except Exception:
        # Fail closed: an unexpected scrub failure must not leak the payload.
        return MASK


def _normalize_key(key: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(key).lower())


def _artifact_key_kind(normalized: str) -> str:
    """Classifies an exported key as ``identifier``, ``secret`` or unknown."""
    if normalized == "vin":
        return "identifier"
    if any(marker in normalized for marker in _IDENTIFIER_MARKERS):
        return "identifier"
    if any(marker in normalized for marker in _SECRET_MARKERS) or normalized.endswith("token"):
        return "secret"
    return ""


def _is_blank(item: Any) -> bool:
    return item is None or (isinstance(item, str) and not item)


def scrub_data(value: Any, _depth: int = 0) -> Any:
    """Deep-copies an artifact (dict/list/tuple) masking identifiers and
    secrets by key as well as by value. Used for JSON diagnostics/backups."""
    if _depth > 20:
        return SECRET_MASK
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            kind = _artifact_key_kind(_normalize_key(key))
            if _is_blank(item):
                result[key] = item
            elif kind == "identifier":
                result[key] = redact_id(item)
            elif kind == "secret":
                result[key] = SECRET_MASK
            else:
                result[key] = scrub_data(item, _depth + 1)
        return result
    if isinstance(value, list):
        return [scrub_data(item, _depth + 1) for item in value]
    if isinstance(value, tuple):
        return tuple(scrub_data(item, _depth + 1) for item in value)
    if isinstance(value, str):
        return scrub_text(value)
    return value


class RedactingStream(io.TextIOBase):
    """Text stream that scrubs identifiers/secrets before delegating writes."""

    def __init__(self, wrapped):
        self._wrapped = wrapped

    def write(self, text):
        if not isinstance(text, str):
            text = str(text)
        return self._wrapped.write(scrub_text(text))

    def flush(self):
        return self._wrapped.flush()

    def isatty(self):
        return bool(getattr(self._wrapped, "isatty", lambda: False)())

    def fileno(self):
        return self._wrapped.fileno()

    def writable(self):
        return True

    def readable(self):
        return False

    def seekable(self):
        return False

    @property
    def closed(self):
        return bool(getattr(self._wrapped, "closed", False))

    @property
    def encoding(self):
        return getattr(self._wrapped, "encoding", "utf-8")

    @property
    def errors(self):
        return getattr(self._wrapped, "errors", "strict")

    def reconfigure(self, **kwargs):
        reconfigure = getattr(self._wrapped, "reconfigure", None)
        if callable(reconfigure):
            return reconfigure(**kwargs)
        return None

    def __getattr__(self, name):
        return getattr(self._wrapped, name)


_INSTALL_LOCK = threading.Lock()
_INSTALLED = False


def install_output_redaction() -> bool:
    """Wraps ``sys.stdout``/``sys.stderr`` once so every ``print`` is scrubbed.

    Returns True when it installed the wrappers in this call, False when they
    were already in place. Idempotent; safe to call from every entry point.
    """
    global _INSTALLED
    with _INSTALL_LOCK:
        if _INSTALLED:
            return False
        for name in ("stdout", "stderr"):
            stream = getattr(sys, name, None)
            if stream is not None and not isinstance(stream, RedactingStream):
                setattr(sys, name, RedactingStream(stream))
        _INSTALLED = True
        return True
