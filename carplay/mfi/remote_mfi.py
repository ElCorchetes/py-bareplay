"""
Remote MFi Authentication Client.
Treats a remote HTTP service as an MFi coprocessor (e.g. for shared hardware dongles or BAA servers).
"""

import json
import base64
import urllib.request
import urllib.error
from typing import Optional
from carplay.mfi.authenticator import MfiAuthenticator


class RemoteMfiAuthenticationClient(MfiAuthenticator):
    def __init__(self, base_url: str, bearer_token: Optional[str] = None, timeout_seconds: float = 10.0):
        self.base_url = base_url.rstrip("/")
        self.bearer_token = bearer_token
        self.timeout = timeout_seconds
        self._cached_cert: Optional[bytes] = None

    def protocol_major(self) -> int:
        return 3

    def _request(self, method: str, path: str, data: Optional[dict] = None) -> dict:
        url = f"{self.base_url}{path}"
        body = json.dumps(data).encode("utf-8") if data is not None else None
        headers = {"Content-Type": "application/json"}
        if self.bearer_token:
            headers["Authorization"] = f"Bearer {self.bearer_token}"

        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8")
            raise RuntimeError(f"Remote MFi error {e.code}: {err_body}")

    def read_certificate(self, max_length: int = 65535) -> bytes:
        if self._cached_cert is not None:
            return self._cached_cert

        resp = self._request("GET", "/mfi/certificate")
        cert_b64 = resp.get("certificate") or resp.get("cert")
        if not cert_b64:
            raise ValueError("No certificate returned by remote MFi service")

        cert_bytes = base64.b64decode(cert_b64)
        if len(cert_bytes) > max_length:
            raise ValueError("Remote certificate exceeds requested maximum length")

        self._cached_cert = cert_bytes
        return cert_bytes

    def sign_challenge(self, challenge: bytes) -> bytes:
        challenge_b64 = base64.b64encode(challenge).decode("ascii")
        resp = self._request("POST", "/mfi/sign", {"challenge": challenge_b64})
        sig_b64 = resp.get("signature") or resp.get("sig")
        if not sig_b64:
            raise ValueError("No signature returned by remote MFi service")
        return base64.b64decode(sig_b64)
