"""Small, dependency-free HTTP remote control for the CarPlay receiver.

The API is deliberately HTTP/JSON instead of a persistent WebSocket: the
commands are discrete (a key press, a volume step, a media button), so an idle
API consumes no socket or event-loop resources.  The built-in page is a thin
client for the same endpoints and maps arrow keys to the movement API.

Bind to loopback by default.  Exposing the API on a LAN requires a token; this
prevents an unauthenticated device on the car hotspot from restarting the app
or controlling the dashboard.
"""

import hmac
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Optional
from urllib.parse import parse_qs, urlparse

from PyQt6.QtCore import QObject, Qt, pyqtSignal

from carplay.i18n import t
from carplay.ui.remote_html import render_remote_html


MAX_BODY_BYTES = 128 * 1024
AUDIO_KEYS = frozenset({
    "music_volume",
    "app_volume",
    "audio_output",
    "microphone_enabled",
    "microphone_input",
})


class UiDispatcher(QObject):
    """Runs callables on the Qt GUI thread and optionally waits for a result."""

    _invoke = pyqtSignal(object)

    def __init__(self):
        super().__init__()
        self._invoke.connect(self._run, Qt.ConnectionType.QueuedConnection)

    def _run(self, job):
        func, result, done = job
        try:
            result["value"] = func()
        except Exception as exc:  # surfaced to the HTTP caller
            result["error"] = exc
        finally:
            done.set()

    def call(self, func: Callable[[], Any], timeout: float = 3.0):
        """Executes on the GUI thread and returns its result."""
        result: dict = {}
        done = threading.Event()
        self._invoke.emit((func, result, done))
        if not done.wait(timeout):
            raise TimeoutError(t("error.timeout"))
        if "error" in result:
            raise result["error"]
        return result.get("value")

    def post(self, func: Callable[[], Any]):
        """Queues a call without waiting (used for restart)."""
        result: dict = {}
        done = threading.Event()
        self._invoke.emit((func, result, done))


class RemoteControlServer:
    """Thread-backed HTTP server with callbacks supplied by main.py."""

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 8765,
        token: str = "",
        get_status: Callable[[], dict],
        get_settings: Callable[[], dict],
        update_settings: Callable[[dict], dict],
        update_audio: Optional[Callable[[dict], dict]] = None,
        media: Callable[[str], bool],
        input: Callable[[str, int], bool],
        restart: Callable[[], Any],
    ):
        self.host = str(host or "127.0.0.1")
        self.port = int(port or 8765)
        self.token = str(token or "")
        self.get_status_cb = get_status
        self.get_settings_cb = get_settings
        self.update_settings_cb = update_settings
        self.update_audio_cb = update_audio or update_settings
        self.media_cb = media
        self.input_cb = input
        self.restart_cb = restart
        self._httpd: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    def _is_exposed(self) -> bool:
        return self.host not in ("127.0.0.1", "localhost", "::1", "")

    @property
    def url(self) -> str:
        host = self.host
        if host in ("0.0.0.0", "::", ""):
            host = "127.0.0.1"
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        return f"http://{host}:{self.port}/"

    def token_ok(self, handler: BaseHTTPRequestHandler) -> bool:
        if not self.token:
            return True
        supplied = handler.headers.get("X-Control-Token", "")
        if not supplied:
            supplied = parse_qs(urlparse(handler.path).query).get("token", [""])[0]
        return hmac.compare_digest(str(supplied), self.token)

    def start(self) -> bool:
        if self._httpd is not None:
            return True
        if self._is_exposed() and not self.token:
            print(
                "[Control] [!] Para exponer la API fuera de loopback hace falta "
                "--control-token (o CARPLAY_CONTROL_TOKEN)."
            )
            return False
        try:
            httpd = ThreadingHTTPServer((self.host, self.port), _ControlHandler)
        except (OSError, OverflowError) as exc:
            print(f"[Control] [!] No se pudo abrir {self.host}:{self.port}: {exc}")
            return False

        httpd.daemon_threads = True
        httpd.controller = self  # type: ignore[attr-defined]
        self._httpd = httpd
        self.port = int(httpd.server_address[1])
        self._thread = threading.Thread(
            target=httpd.serve_forever,
            kwargs={"poll_interval": 0.25},
            daemon=True,
            name="CarPlay-Control",
        )
        self._thread.start()
        print(f"[Control] API y panel en {self.url}")
        if self.token:
            print("[Control] Token requerido (X-Control-Token o ?token=).")
        return True

    def stop(self):
        httpd = self._httpd
        if httpd is None:
            return
        self._httpd = None
        try:
            httpd.shutdown()
        except Exception:
            pass
        try:
            httpd.server_close()
        except Exception:
            pass
        thread = self._thread
        self._thread = None
        if thread is not None and thread is not threading.current_thread():
            try:
                thread.join(timeout=1.0)
            except Exception:
                pass


class _ControlHandler(BaseHTTPRequestHandler):
    server_version = "CarPlayControl/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        # Keep the CarPlay console free of one line per poll/button press.
        return

    @property
    def controller(self) -> RemoteControlServer:
        return self.server.controller  # type: ignore[attr-defined]

    def _json(self, status: int, payload: dict):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _html(self, status: int, body: str):
        encoded = body.encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _error(self, status: int, message: str):
        self._json(status, {"ok": False, "error": message})

    def _authorized(self) -> bool:
        if self.controller.token_ok(self):
            return True
        self._error(401, t("error.auth"))
        return False

    def _body(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise ValueError(t("error.content_length"))
        if length < 0 or length > MAX_BODY_BYTES:
            raise ValueError(t("error.body_too_large"))
        raw = self.rfile.read(length) if length else b"{}"
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise ValueError(t("error.invalid_json"))
        if not isinstance(data, dict):
            raise ValueError(t("error.body_object"))
        return data

    def _update_for_path(self, path: str, payload: dict) -> dict:
        """Routes audio changes separately from full settings changes."""
        if path == "/api/audio":
            payload = {
                key: value for key, value in payload.items()
                if key in AUDIO_KEYS
            }
            if not payload:
                raise ValueError(t("error.no_audio_settings"))
            return self.controller.update_audio_cb(payload)
        return self.controller.update_settings_cb(payload)

    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            self._html(200, render_remote_html())
            return
        if not self._authorized():
            return
        try:
            if path == "/api/health":
                self._json(200, {"ok": True})
            elif path == "/api/status":
                self._json(200, self.controller.get_status_cb())
            elif path == "/api/settings":
                self._json(200, self.controller.get_settings_cb())
            else:
                self._error(404, t("error.not_found"))
        except TimeoutError as exc:
            self._error(503, str(exc))
        except Exception as exc:
            print(f"[Control] Error GET {path}: {exc}")
            self._error(500, str(exc))

    def do_POST(self):
        if not self._authorized():
            return
        path = urlparse(self.path).path
        try:
            payload = self._body()
            if path in ("/api/settings", "/api/audio"):
                result = self._update_for_path(path, payload)
                self._json(200, {"ok": True, **(result or {})})
                return
            if path == "/api/media":
                action = str(payload.get("action") or "").strip().lower()
                if not action:
                    raise ValueError(t("error.missing_action"))
                ok = bool(self.controller.media_cb(action))
                self._json(200, {"ok": ok, "action": action})
                return
            if path == "/api/input":
                action = str(payload.get("action") or "").strip().lower()
                if not action:
                    raise ValueError(t("error.missing_action"))
                try:
                    steps = max(1, min(10, int(payload.get("steps", 1))))
                except (TypeError, ValueError):
                    raise ValueError(t("error.steps_int"))
                ok = bool(self.controller.input_cb(action, steps))
                self._json(200, {"ok": ok, "action": action, "steps": steps})
                return
            if path == "/api/restart":
                self.controller.restart_cb()
                self._json(202, {"ok": True, "restarting": True})
                return
            self._error(404, t("error.not_found"))
        except ValueError as exc:
            self._error(400, str(exc))
        except TimeoutError as exc:
            self._error(503, str(exc))
        except Exception as exc:
            print(f"[Control] Error POST {path}: {exc}")
            self._error(500, str(exc))

    def do_PATCH(self):
        if not self._authorized():
            return
        path = urlparse(self.path).path
        if path not in ("/api/settings", "/api/audio"):
            self._error(404, t("error.not_found"))
            return
        try:
            payload = self._body()
            result = self._update_for_path(path, payload)
            self._json(200, {"ok": True, **(result or {})})
        except ValueError as exc:
            self._error(400, str(exc))
        except TimeoutError as exc:
            self._error(503, str(exc))
        except Exception as exc:
            print(f"[Control] Error PATCH {path}: {exc}")
            self._error(500, str(exc))

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Allow", "GET, POST, PATCH, OPTIONS")
        self.send_header("Content-Length", "0")
        self.end_headers()
