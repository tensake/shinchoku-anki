"""HTTP client for the Shinchoku REST API."""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import os
import re
from urllib import request
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit, urlunsplit
from uuid import UUID

DEFAULT_URL = "http://localhost:1040"


def _loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def server_origin(value: str) -> str:
    value = value.strip()
    if "://" not in value:
        host = urlsplit(f"//{value}").hostname or ""
        scheme = "http" if _loopback(host) else "https"
        value = f"{scheme}://{value}"
    parts = urlsplit(value)
    if (
        parts.scheme not in ("http", "https")
        or not parts.hostname
        or parts.username is not None
        or parts.path not in ("", "/", "/api/japanese-progress")
        or parts.query
        or parts.fragment
    ):
        raise ValueError("Enter a server origin such as http://localhost:1040.")
    if parts.scheme == "http" and not _loopback(parts.hostname):
        raise ValueError("Use HTTPS for a remote Shinchoku server.")
    _ = parts.port  # Validate an explicit port.
    return urlunsplit((parts.scheme, parts.netloc, "", "", ""))


def _aesgcm():
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError:
        raise RuntimeError("Encrypted logs need cryptography installed in Anki's Python environment.") from None
    return AESGCM


def _account_key(password: str, salt: str) -> tuple[str, bytes]:
    salt_bytes = base64.b64decode(salt, validate=True)
    if len(salt_bytes) != 16:
        raise ValueError("Invalid Shinchoku account salt.")
    root = hashlib.pbkdf2_hmac("sha256", password.encode(), salt_bytes, 600_000, dklen=32)
    credential = "sk1." + hmac.digest(root, b"shinchoku-sign-in-v1", "sha256").hex()
    wrapping = hmac.digest(root, b"shinchoku-key-wrapping-v1", "sha256")
    return credential, wrapping


def _unwrap_key(wrapped: dict, salt: str, wrapping: bytes) -> bytes:
    if wrapped.get("salt") != salt:
        raise RuntimeError("Shinchoku account credentials changed. Try syncing again.")
    nonce = base64.b64decode(wrapped["nonce"], validate=True)
    ciphertext = base64.b64decode(wrapped["ciphertext"], validate=True)
    if len(nonce) != 12 or len(ciphertext) != 48:
        raise RuntimeError("Invalid Shinchoku log key.")
    cipher = _aesgcm()(wrapping)
    from cryptography.exceptions import InvalidTag

    try:
        return cipher.decrypt(
            nonce, ciphertext, f"shinchoku-log-key-v1:{salt}".encode()
        )
    except InvalidTag:
        raise RuntimeError("Could not open the Shinchoku log key.") from None


def _private_record(payload: dict, key: bytes, origin: str) -> dict:
    identity = f"anki-private-id-v1\0{origin}\0{payload['external_id']}".encode()
    external_id = hmac.new(key, identity, hashlib.sha256).hexdigest()
    nonce = os.urandom(12)
    data = json.dumps({"kind": "metric", "entry": payload}).encode()
    ciphertext = _aesgcm()(key).encrypt(
        nonce, data, f"shinchoku-private-v1:{external_id}".encode()
    )
    return {
        "version": 1,
        "external_id": external_id,
        "nonce": base64.b64encode(nonce).decode("ascii"),
        "ciphertext": base64.b64encode(ciphertext).decode("ascii"),
    }


class _NoRedirects(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Requests carry Basic credentials. Use the exact origin in Settings.
        return None


class _NotFound(RuntimeError):
    pass


class Client:
    def __init__(self, server: dict) -> None:
        self.origin = server_origin(str(server.get("url") or ""))
        self.private_key: bytes | None = None
        self.username = str(server.get("username") or "").strip()
        self.password = str(server.get("password") or "")
        if not self.username or not self.password or ":" in self.username:
            raise ValueError("Enter your Shinchoku username and password in Anki settings.")
        self.headers = {
            "Accept": "application/json",
            "User-Agent": "shinchoku-anki/0.2",
        }
        self.profile: dict | None = None
        handlers: list[request.BaseHandler] = [_NoRedirects()]
        if _loopback(urlsplit(self.origin).hostname or ""):
            handlers.append(request.ProxyHandler({}))
        self.opener = request.build_opener(*handlers)

    def _connect(self) -> dict:
        if self.profile is not None:
            return self.profile
        self.headers.pop("Authorization", None)
        self.private_key = None
        mode = self._json("/credentials?" + urlencode({"username": self.username}), allow_missing=True)
        if "salt" not in mode:
            raise RuntimeError("Shinchoku returned an invalid sign-in mode.")
        salt = mode.get("salt")
        if salt is None:
            credential = self.password
        else:
            credential, wrapping = _account_key(self.password, salt)
        token = base64.b64encode(f"{self.username}:{credential}".encode()).decode("ascii")
        self.headers["Authorization"] = f"Basic {token}"

        if salt is not None:
            wrapped = self._json("/credentials/unlock")
            if wrapped.get("enabled"):
                self.private_key = _unwrap_key(wrapped, salt, wrapping)
        profile = self._json("/me")
        if profile.get("must_change_password"):
            raise RuntimeError("Finish account setup in the Shinchoku web app first.")
        if profile.get("private_logs_enabled") and self.private_key is None and salt is None:
            key = os.environ.get("SHINCHOKU_PRIVATE_KEY", "")
            if re.fullmatch(r"[0-9a-fA-F]{64}", key):
                self.private_key = bytes.fromhex(key)
        if bool(profile.get("private_logs_enabled")) != (self.private_key is not None):
            raise RuntimeError("Check log encryption in Shinchoku Settings → Data and sync again.")
        self.profile = profile
        return profile

    def _request_json(self, path: str, data: dict | None = None, *, allow_missing: bool = False,
                      method: str | None = None):
        req = request.Request(self.origin + "/api/v1" + path, headers=self.headers, method=method)
        if data is not None:
            req.data = json.dumps(data).encode()
            req.add_header("Content-Type", "application/json")
        try:
            with self.opener.open(req, timeout=10) as response:
                return {} if response.status == 204 else json.load(response)
        except HTTPError as error:
            with error:
                if error.code == 404 and allow_missing:
                    return {"salt": None}
                if error.code == 404:
                    raise _NotFound("Shinchoku returned HTTP 404.") from None
                if 300 <= error.code < 400:
                    message = "The server redirected the request. Enter its final URL in settings."
                elif error.code == 401:
                    message = "Shinchoku rejected your username or password."
                elif error.code == 403:
                    message = "Shinchoku denied access. Finish account setup in the browser first."
                elif error.code == 429:
                    message = "Too many sign-in attempts. Try again later."
                else:
                    message = f"Shinchoku returned HTTP {error.code}."
            raise RuntimeError(message) from None
        except (URLError, OSError) as error:
            raise RuntimeError("Could not reach the Shinchoku server.") from error
        except (UnicodeError, ValueError) as error:
            raise RuntimeError("Shinchoku returned invalid JSON.") from error

    def _json(self, path: str, data: dict | None = None, *, allow_missing: bool = False) -> dict:
        value = self._request_json(path, data, allow_missing=allow_missing)
        if not isinstance(value, dict):
            raise RuntimeError("Shinchoku returned an unexpected response.")
        return value

    def account_id(self) -> str:
        return _uuid(self._connect())

    def learning_data_revision(self) -> int | None:
        revision = self._connect().get("learning_data_revision")
        if revision is not None and (type(revision) is not int or revision < 0):
            raise RuntimeError("Shinchoku returned an invalid learning data revision.")
        return revision

    def replace_kanji_maturity(self, collection_id: str, language: str, intervals: dict[str, int]) -> None:
        revision = self.learning_data_revision()
        if self.private_key is not None or revision is None:
            return
        try:
            self._request_json("/anki/kanji-maturity", {
                "collection_id": collection_id,
                "language": language,
                "revision": revision,
                "intervals": intervals,
            })
        except _NotFound:
            # Older servers can still receive the regular learning entries.
            pass

    def has_anki_history(self, language: str) -> bool:
        query = urlencode({"source": "anki", "language": language, "max": 1})
        logs = self._json("/logs?" + query).get("logs")
        if not isinstance(logs, list):
            raise RuntimeError("Shinchoku returned an invalid log list.")
        if logs or "private_logs_enabled" not in self._connect():
            return bool(logs)
        private = self._request_json("/private-logs?max=1")
        if not isinstance(private, list):
            raise RuntimeError("Shinchoku returned an invalid encrypted log list.")
        # Older servers cannot filter encrypted records by their original source.
        return bool(private)

    def add_event(self, payload: dict) -> str:
        self._connect()
        if self.private_key is not None:
            return _uuid(self._json("/private-logs", _private_record(payload, self.private_key, self.origin)))
        return _uuid(self._json("/logs", payload))

    def replace_events(self, removed: list[str], events: list[dict]) -> list[str]:
        self._connect()
        payload: dict = {"remove": removed}
        if self.private_key is not None:
            payload["encrypted"] = [
                _private_record(event, self.private_key, self.origin) for event in events
            ]
        else:
            payload["events"] = events
        try:
            result = self._json("/anki/reconcile", payload)
        except _NotFound:
            # Older servers expose writes and deletes separately. The sync journal
            # keeps the same upload IDs and retries deletes until they all succeed.
            ids = [self.add_event(event) for event in events]
            for event_id in removed:
                try:
                    self._request_json(f"/logs/{event_id}", method="DELETE")
                except _NotFound:
                    if "private_logs_enabled" in self._connect():
                        try:
                            self._request_json(f"/private-logs/{event_id}", method="DELETE")
                        except _NotFound:
                            pass
            return ids
        ids = result.get("ids")
        if not isinstance(ids, list) or len(ids) != len(events):
            raise RuntimeError("Shinchoku did not confirm the updated Anki records.")
        return [_uuid({"id": event_id}) for event_id in ids]

    def progress(self) -> dict:
        self._connect()
        result = self._json("/progress/japanese")
        stage = result.get("stage")
        percentage = result.get("percentage")
        if not isinstance(stage, dict) or not isinstance(percentage, (int, float)):
            raise RuntimeError("Shinchoku returned an invalid progress result.")
        return {
            "percentage": percentage,
            "stage_title": str(stage.get("title") or ""),
            "description": str(stage.get("description") or ""),
        }


def _uuid(payload: dict) -> str:
    try:
        return str(UUID(payload["id"]))
    except (KeyError, TypeError, AttributeError, ValueError) as error:
        raise RuntimeError("Shinchoku did not return a valid ID.") from error
