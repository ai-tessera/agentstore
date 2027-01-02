"""AgentStore REST API thin client"""

import os
from pathlib import Path

import httpx
from rich.box import SQUARE
from rich.table import Table

DEFAULT_URL = "http://127.0.0.1:8080"


def make_table(*args, **kwargs) -> Table:
    """Unified table style: all thin lines (box.SQUARE) — default HEAVY_HEAD thick/thin layering looks inconsistent in doc recordings"""
    kwargs.setdefault("box", SQUARE)
    return Table(*args, **kwargs)


def resolve_url(url: str | None = None) -> str:
    """URL resolution priority: --url > $AGENTSTORE_URL > ~/.agentstore/agentstore.port > default 8080"""
    if url:
        return url.rstrip("/")
    if os.environ.get("AGENTSTORE_URL"):
        return os.environ["AGENTSTORE_URL"].rstrip("/")
    try:
        from agentstore_cli.daemon import read_port

        port = read_port()
        if port:
            return f"http://127.0.0.1:{port}"
    except Exception:
        pass
    return DEFAULT_URL


class Client:
    def __init__(self, url: str | None = None, timeout: float = 30.0):
        self.base = resolve_url(url)
        # follow_redirects: REST API uses 307 normalization redirects for trailing slashes (e.g. /artifacts/{id}/ →
        # /artifacts/{id})
        self._http = httpx.Client(timeout=timeout, follow_redirects=True)

    def _wrap(self, fn, *args, **kwargs) -> httpx.Response:
        """Unify network exceptions into friendly errors (connection refused/timeout, etc.)"""
        try:
            return fn(*args, **kwargs)
        except httpx.ConnectError:
            raise ApiError.from_message(
                f"Cannot connect to AgentStore service ({self.base}), run agentstore start first"
            )
        except httpx.TimeoutException:
            raise ApiError.from_message(f"Request timeout ({self.base})")
        except httpx.HTTPError as e:
            raise ApiError.from_message(f"Network error: {e}")

    def get(self, path: str, timeout: float | None = None, **params) -> httpx.Response:
        # NB: httpx request-level timeout uses a UseClientDefault sentinel; passing
        # None explicitly would DISABLE the timeout, so only pass it when set.
        kwargs: dict = {"params": params or None}
        if timeout is not None:
            kwargs["timeout"] = timeout
        return self._wrap(self._http.get, f"{self.base}{path}", **kwargs)

    def post(self, path: str, json: dict | None = None) -> httpx.Response:
        return self._wrap(self._http.post, f"{self.base}{path}", json=json)

    def delete(self, path: str, **params) -> httpx.Response:
        return self._wrap(self._http.delete, f"{self.base}{path}", params=params or None)

    def put(self, path: str, json: dict | None = None) -> httpx.Response:
        return self._wrap(self._http.put, f"{self.base}{path}", json=json)

    def patch(self, path: str, json: dict | None = None) -> httpx.Response:
        return self._wrap(self._http.patch, f"{self.base}{path}", json=json)

    def upload(self, path: str, file_path: str, fields: dict | None = None) -> httpx.Response:
        """Multipart file upload (raw bytes, no base64)"""
        import mimetypes

        mime, _ = mimetypes.guess_type(file_path)
        files = {"file": (Path(file_path).name, open(file_path, "rb"), mime or "application/octet-stream")}
        return self._wrap(
            self._http.post,
            f"{self.base}{path}",
            data=fields or {},
            files=files,
        )

    def close(self):
        self._http.close()


class ApiError(Exception):
    """API error (status code + server detail)"""

    def __init__(self, resp: httpx.Response):
        self.status = resp.status_code
        try:
            detail = resp.json().get("detail", resp.text)
        except Exception:
            detail = resp.text
        super().__init__(f"HTTP {self.status}: {detail}")

    @classmethod
    def from_message(cls, message: str) -> "ApiError":
        err = cls.__new__(cls)
        err.status = 0
        Exception.__init__(err, message)
        return err


def check(resp: httpx.Response) -> httpx.Response:
    """Non-2xx raises ApiError"""
    if resp.status_code >= 400:
        raise ApiError(resp)
    return resp
