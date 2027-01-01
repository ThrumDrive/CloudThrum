"""Loopback OAuth 2.0 callback listener with strict state, lifetime, and host checks."""

from __future__ import annotations

import http.server
import threading
import urllib.parse
from dataclasses import dataclass

_CONFIRMATION_HTML = (
    "<!doctype html><html><head><meta charset='utf-8'>"
    "<title>CloudThrum Authorization</title></head><body>"
    "<h2>Authorization received</h2>"
    "<p>You may close this browser tab and return to CloudThrum.</p>"
    "</body></html>"
)


@dataclass(frozen=True)
class OAuthCallbackResult:
    """Validated OAuth callback authorization code or error."""

    ok: bool
    code: str = ""
    state: str = ""
    error: str = ""


class LoopbackOAuthListener:
    """Single-use loopback HTTP listener bound exclusively to 127.0.0.1."""

    def __init__(
        self,
        expected_state: str,
        callback_path: str = "/callback",
        port: int = 0,
    ) -> None:
        self._expected_state = expected_state
        self._callback_path = callback_path
        self._done_event = threading.Event()
        self._lock = threading.Lock()
        self._result: OAuthCallbackResult | None = None
        self._closed = False

        listener = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args) -> None:  # noqa: A002
                # Never log OAuth callback URLs or authorization codes.
                return

            def do_GET(self) -> None:  # noqa: N802
                parsed = urllib.parse.urlparse(self.path)
                if parsed.path != listener._callback_path:
                    self.send_response(404)
                    self.end_headers()
                    return

                params = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)
                state_vals = params.get("state", [])
                code_vals = params.get("code", [])
                err_vals = params.get("error", [])

                if not state_vals or state_vals[0] != listener._expected_state:
                    self.send_response(400)
                    self.end_headers()
                    self.wfile.write(b"Invalid or missing OAuth state.")
                    return

                with listener._lock:
                    if listener._closed or listener._result is not None:
                        self.send_response(409)
                        self.end_headers()
                        self.wfile.write(b"Duplicate or expired callback.")
                        return

                    if err_vals:
                        listener._result = OAuthCallbackResult(
                            ok=False,
                            state=state_vals[0],
                            error=f"Authorization declined ({err_vals[0]}).",
                        )
                    elif code_vals and code_vals[0]:
                        listener._result = OAuthCallbackResult(
                            ok=True,
                            code=code_vals[0],
                            state=state_vals[0],
                        )
                    else:
                        self.send_response(400)
                        self.end_headers()
                        self.wfile.write(b"Missing authorization code.")
                        return

                    listener._done_event.set()

                body = _CONFIRMATION_HTML.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

        self._server = http.server.HTTPServer(("127.0.0.1", port), _Handler)
        self._server.timeout = 0.5
        self._thread = threading.Thread(
            target=self._serve,
            name="cloudthrum-oauth-loopback",
            daemon=True,
        )

    @property
    def redirect_uri(self) -> str:
        """Return the exact loopback redirect URI for this listener."""
        _, actual_port = self._server.server_address
        return f"http://127.0.0.1:{actual_port}{self._callback_path}"

    def start(self) -> None:
        """Start listening on 127.0.0.1 before launching the browser."""
        self._thread.start()

    def _serve(self) -> None:
        while not self._closed:
            self._server.handle_request()

    def wait_for_callback(
        self,
        timeout_seconds: float = 300.0,
        cancel_event: threading.Event | None = None,
    ) -> OAuthCallbackResult:
        """Wait up to `timeout_seconds` or cancellation for a valid callback."""
        elapsed = 0.0
        step = 0.1
        while elapsed < timeout_seconds:
            if self._done_event.wait(timeout=step):
                with self._lock:
                    assert self._result is not None
                    return self._result
            if cancel_event is not None and cancel_event.is_set():
                return OAuthCallbackResult(ok=False, error="Authorization cancelled.")
            elapsed += step
        return OAuthCallbackResult(ok=False, error="Authorization timed out.")

    def stop(self) -> None:
        """Shut down the loopback listener cleanly."""
        with self._lock:
            self._closed = True
        try:
            self._server.server_close()
        except OSError:
            pass
        if self._thread.is_alive():
            self._thread.join(timeout=1.0)
