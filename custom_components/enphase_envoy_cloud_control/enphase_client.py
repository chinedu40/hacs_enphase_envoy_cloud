from __future__ import annotations
import base64
import logging
import os
import json
import pickle
import re
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any
import requests

from .const import validate_envoy_host, validate_envoy_serial

_LOGGER = logging.getLogger(__name__)
_CACHE_LOCK = threading.Lock()

CACHE_DIR = os.path.join(os.path.dirname(__file__), ".cache")


def _atomic_write_text(path: str, text: str) -> None:
    tmp = f"{path}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    finally:
        try:
            os.remove(tmp)
        except FileNotFoundError:
            pass


def _atomic_write_bytes(path: str, data: bytes) -> None:
    tmp = f"{path}.tmp"
    try:
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    finally:
        try:
            os.remove(tmp)
        except FileNotFoundError:
            pass


def entry_cache_paths(entry_id: str) -> tuple[str, str]:
    """Return auth cache paths for a config entry."""
    return (
        os.path.join(CACHE_DIR, f"auth_{entry_id}.json"),
        os.path.join(CACHE_DIR, f"cookies_{entry_id}.pickle"),
    )


def _with_tmp_paths(paths: tuple[str, ...]) -> tuple[str, ...]:
    result: list[str] = []
    for path in paths:
        result.extend((path, f"{path}.tmp"))
    return tuple(result)


def _remove_cache_files(paths: tuple[str, ...]) -> None:
    with _CACHE_LOCK:
        for path in paths:
            try:
                os.remove(path)
            except FileNotFoundError:
                pass
            except OSError as err:
                _LOGGER.warning(
                    "[Enphase] Failed to remove cache file %s: %s", path, err
                )


def remove_entry_cache(entry_id: str) -> None:
    """Delete cached credentials for a config entry."""
    _remove_cache_files(_with_tmp_paths(entry_cache_paths(entry_id)))


def remove_legacy_cache() -> None:
    """Delete auth cache files from versions that used one shared cache."""
    base = (
        os.path.join(CACHE_DIR, "auth.json"),
        os.path.join(CACHE_DIR, "cookies.pickle"),
    )
    _remove_cache_files(_with_tmp_paths(base))


class AuthError(Exception):
    """Authentication or token error."""


class _SessionLock:
    """Reentrant read/write lock so logins cannot mutate an active session."""

    def __init__(self):
        self._cond = threading.Condition()
        self._readers = 0
        self._writer: int | None = None
        self._write_depth = 0

    @contextmanager
    def read(self):
        ident = threading.get_ident()
        if self._writer == ident:
            yield
            return
        with self._cond:
            while self._writer is not None:
                self._cond.wait()
            self._readers += 1
        try:
            yield
        finally:
            with self._cond:
                self._readers -= 1
                if self._readers == 0:
                    self._cond.notify_all()

    @contextmanager
    def write(self):
        ident = threading.get_ident()
        if self._writer == ident:
            self._write_depth += 1
            try:
                yield
            finally:
                self._write_depth -= 1
            return
        with self._cond:
            while self._writer is not None or self._readers:
                self._cond.wait()
            self._writer = ident
            self._write_depth = 1
        try:
            yield
        finally:
            with self._cond:
                self._write_depth -= 1
                if self._write_depth == 0:
                    self._writer = None
                    self._cond.notify_all()


class EnphaseClient:
    """Handles Enphase Cloud authentication and API calls."""

    def __init__(
        self,
        email: str,
        password: str,
        user_id: str | None,
        battery_id: str | None,
        entry_id: str | None = None,
    ):
        self.email = email
        self.password = password
        self.user_id = user_id
        self.battery_id = battery_id
        self.entry_id = entry_id
        self.session = requests.Session()
        self.local_session = requests.Session()
        self._session_lock = _SessionLock()
        if entry_id:
            self._cache_file, self._cookie_file = entry_cache_paths(entry_id)
        else:
            self._cache_file = os.path.join(CACHE_DIR, "auth.json")
            self._cookie_file = os.path.join(CACHE_DIR, "cookies.pickle")
        self.jwt_token: str | None = None
        self.xsrf_token: str | None = None
        self.jwt_exp: int | None = None
        self._local_token: tuple[str | None, str | None] = (None, None)
        self.envoy_location: tuple[str | None, str | None] = (None, None)
        self._auth_generation = 0
        self._local_login_cooldown: dict[str, float] = {}
        self.closed = False

    def _session_get(self, url, **kwargs):
        with self._session_lock.read():
            return self.session.get(url, **kwargs)

    def _session_post(self, url, **kwargs):
        with self._session_lock.read():
            return self.session.post(url, **kwargs)

    def _cookie_get(self, url, *, label, timeout=30):
        """GET a cloud URL that only needs session cookies, retrying once on 401."""
        with self._session_lock.read():
            generation = self._auth_generation
            r = self.session.get(url, timeout=timeout)
        if r.status_code == 401:
            _LOGGER.info(
                "[Enphase] Session expired for %s — re-authenticating.", label
            )
            self._login(expected_generation=generation)
            with self._session_lock.read():
                r = self.session.get(url, timeout=timeout)
        return r

    def _auth_request(self, method, url, *, headers=None, **kwargs):
        """Send a cloud request with a consistent auth snapshot."""
        extra_headers = dict(headers or {})
        generation = None
        for attempt in (0, 1):
            if attempt == 0:
                self._ensure_tokens()
            else:
                self._ensure_tokens(
                    force_refresh=True, failed_generation=generation
                )
            with self._session_lock.read():
                generation = self._auth_generation
                request_headers = dict(extra_headers)
                request_headers.setdefault("content-type", "application/json")
                request_headers["e-auth-token"] = self.jwt_token
                request_headers["x-xsrf-token"] = self.xsrf_token
                request_headers["username"] = str(self.user_id)
                r = self.session.request(
                    method, url, headers=request_headers, timeout=30, **kwargs
                )
            if r.status_code in (401, 403) and attempt == 0:
                _LOGGER.warning(
                    "[Enphase] %s on %s – refreshing tokens.", r.status_code, url
                )
                continue
            return r
        return r

    # -------------------------------------------------------------------------
    # CACHE
    # -------------------------------------------------------------------------

    def load_cache(self):
        """Load cached JWT/XSRF tokens if present."""
        try:
            if os.path.exists(self._cache_file):
                with open(self._cache_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    self.jwt_token = data.get("jwt")
                    self.xsrf_token = data.get("xsrf")
                    self.jwt_exp = data.get("jwt_exp")
                    if not self.user_id:
                        self.user_id = data.get("user_id")
                    if not self.battery_id:
                        self.battery_id = data.get("battery_id")
                    self.envoy_location = (
                        data.get("envoy_host"),
                        data.get("envoy_serial"),
                    )
                    self._local_token = (
                        data.get("local_token"),
                        data.get("local_token_serial"),
                    )
                    _LOGGER.debug("[Enphase] Loaded cached tokens")
            # Restore the full cookiejar (preserving domain/path attributes) so the
            # host-scoped session cookie (enlighten_manager_token_production) is sent
            # to the battery API; a dict round-trip would drop those attributes.
            if os.path.exists(self._cookie_file):
                with open(self._cookie_file, "rb") as f:
                    cookies = pickle.load(f)
                with self._session_lock.write():
                    self.session.cookies.update(cookies)
                _LOGGER.debug("[Enphase] Loaded cached cookies")
        except Exception as exc:
            _LOGGER.warning("[Enphase] Failed to load cache: %s", exc)

    def _save_cache(self):
        """Persist JWT/XSRF and local gateway auth data."""
        try:
            with self._session_lock.write():
                with _CACHE_LOCK:
                    if self.closed:
                        return
                    host, serial = self.envoy_location
                    local_token, local_token_serial = self._local_token
                    data = {
                        "jwt": self.jwt_token,
                        "xsrf": self.xsrf_token,
                        "jwt_exp": self.jwt_exp,
                        "user_id": self.user_id,
                        "battery_id": self.battery_id,
                        "envoy_host": host,
                        "envoy_serial": serial,
                        "local_token": local_token,
                        "local_token_serial": local_token_serial,
                    }
                    cookies_data = pickle.dumps(self.session.cookies)
                    os.makedirs(CACHE_DIR, exist_ok=True)
                    _atomic_write_text(self._cache_file, json.dumps(data))
                    _atomic_write_bytes(self._cookie_file, cookies_data)
            _LOGGER.debug("[Enphase] Cache saved.")
        except Exception as exc:
            _LOGGER.warning("[Enphase] Failed to save cache: %s", exc)

    # -------------------------------------------------------------------------
    # AUTH
    # -------------------------------------------------------------------------

    def _csrf_login_token(self, session):
        """Get authenticity_token for login."""
        r = session.get("https://enlighten.enphaseenergy.com/login", timeout=30)
        if not r.ok:
            raise AuthError("Failed to access login page.")
        match = re.search(
            r'name=["\']authenticity_token["\'][^>]*value=["\']([^"\']+)["\']', r.text
        )
        if not match:
            raise AuthError("Could not find authenticity_token on login page.")
        return match.group(1)

    def _login(self, expected_generation: int | None = None):
        """Perform login to retrieve JWT."""
        if not self.email or not self.password:
            raise AuthError("Email and password are required for login.")

        with self._session_lock.write():
            if (
                expected_generation is not None
                and self._auth_generation != expected_generation
            ):
                _LOGGER.debug(
                    "[Enphase] Authentication already refreshed by another request."
                )
                return
            temp = requests.Session()
            authenticity = self._csrf_login_token(session=temp)
            payload = {
                "utf8": "✓",
                "authenticity_token": authenticity,
                "user[email]": self.email,
                "user[password]": self.password,
            }

            r = temp.post(
                "https://enlighten.enphaseenergy.com/login/login",
                data=payload,
                timeout=30,
            )
            if not r.ok:
                raise AuthError("Login failed.")

            jwt_resp = temp.get(
                "https://enlighten.enphaseenergy.com/app-api/jwt_token.json", timeout=30
            )
            jwt_json = jwt_resp.json()
            jwt_token = jwt_json.get("token")
            if not jwt_token:
                raise AuthError("JWT not found in response.")

            self._discover_ids(session=temp)
            xsrf = self._update_xsrf(session=temp, jwt=jwt_token)

            self.session.cookies.clear()
            self.session.cookies.update(temp.cookies)
            self.jwt_token = jwt_token
            self.jwt_exp = self._jwt_exp(jwt_token)
            self.xsrf_token = xsrf
            self._auth_generation += 1
            _LOGGER.info("[Enphase] JWT retrieved successfully.")
            self._save_cache()

    def _update_xsrf(self, session=None, jwt: str | None = None):
        """Fetch new XSRF token using JWT."""
        target_session = session if session is not None else self.session
        token = jwt if jwt is not None else self.jwt_token

        def _fetch_xsrf():
            if not self.battery_id or not self.user_id:
                self._discover_ids(session=session)
            if not self.battery_id or not self.user_id:
                raise AuthError("Missing battery/user IDs for XSRF request.")

            url = (
                f"https://enlighten.enphaseenergy.com/service/batteryConfig/api/v1/"
                f"battery/sites/{self.battery_id}/schedules/isValid"
            )
            headers = {
                "content-type": "application/json",
                "origin": "https://battery-profile-ui.enphaseenergy.com",
                "referer": "https://battery-profile-ui.enphaseenergy.com/",
                "e-auth-token": token,
                "username": str(self.user_id),
            }
            payload = {"scheduleType": "dtg"}
            r = (
                session.post(url, json=payload, headers=headers, timeout=30)
                if session is not None
                else self._session_post(url, json=payload, headers=headers, timeout=30)
            )
            xsrf = target_session.cookies.get("BP-XSRF-Token")
            if not xsrf and "BP-XSRF-Token" in r.headers.get("Set-Cookie", ""):
                match = re.search(r"BP-XSRF-Token=([^;]+)", r.headers["Set-Cookie"])
                if match:
                    xsrf = match.group(1)
            if not xsrf:
                raise AuthError("Failed to retrieve XSRF token.")
            target_session.cookies.set(
                "BP-XSRF-Token",
                xsrf,
                domain="enlighten.enphaseenergy.com",
                path="/",
            )
            return xsrf

        if session is None:
            with self._session_lock.write():
                xsrf = _fetch_xsrf()
                self.xsrf_token = xsrf
        else:
            xsrf = _fetch_xsrf()
        _LOGGER.debug("[Enphase] XSRF token updated.")
        return xsrf

    def _ensure_tokens(self, force_refresh=False, failed_generation: int | None = None):
        """Ensure JWT/XSRF tokens are present and valid."""
        with self._session_lock.read():
            generation = self._auth_generation
            if force_refresh:
                needs_login = (
                    failed_generation is None or failed_generation == generation
                )
            else:
                needs_login = not self._jwt_valid() or not self._cookies_present()
        if needs_login:
            _LOGGER.info("[Enphase] Refreshing authentication tokens.")
            self._login(expected_generation=generation)
        else:
            if not self.user_id or not self.battery_id:
                self._discover_ids()

        if not self.xsrf_token:
            self._update_xsrf()

        self._save_cache()
        return self.jwt_token, self.xsrf_token

    def ensure_authenticated(self) -> dict[str, str | None]:
        """Ensure authentication and return resolved identifiers."""
        self._ensure_tokens()
        return {"user_id": self.user_id, "battery_id": self.battery_id}

    def _cookies_present(self) -> bool:
        with self._session_lock.read():
            return bool(self.session.cookies)

    def _jwt_valid(self) -> bool:
        if not self.jwt_token:
            return False
        exp = self.jwt_exp or self._jwt_exp(self.jwt_token)
        if not exp:
            return False
        self.jwt_exp = exp
        now = int(datetime.now(timezone.utc).timestamp())
        return exp > (now + 3600)

    def _jwt_exp(self, jwt: str) -> int | None:
        payload = self._jwt_payload_json(jwt)
        exp = payload.get("exp") if isinstance(payload, dict) else None
        if isinstance(exp, int):
            return exp
        return None

    def _jwt_payload_json(self, jwt: str) -> dict[str, Any]:
        try:
            payload = jwt.split(".")[1]
        except IndexError:
            return {}
        decoded = self._b64url_decode(payload)
        if not decoded:
            return {}
        try:
            return json.loads(decoded)
        except json.JSONDecodeError:
            return {}

    def _b64url_decode(self, data: str) -> str:
        data = data.replace("_", "/").replace("-", "+")
        pad = (4 - len(data) % 4) % 4
        data = data + ("=" * pad)
        try:
            return base64.b64decode(data).decode("utf-8")
        except Exception:
            return ""

    def _discover_ids(self, session=None) -> None:
        """Auto-discover numeric battery/site ID and user ID."""
        if session is not None:
            final_url = session.get(
                "https://enlighten.enphaseenergy.com/",
                timeout=30,
                allow_redirects=True,
            ).url
        else:
            final_url = self._session_get(
                "https://enlighten.enphaseenergy.com/",
                timeout=30,
                allow_redirects=True,
            ).url

        match = re.search(r"/(web|pv/systems|systems)/([0-9]+)", final_url)
        site_id = match.group(2) if match else None
        if not site_id:
            raise AuthError(f"Could not extract site/battery id from URL: {final_url}")

        app_url = (
            "https://enlighten.enphaseenergy.com/app-api/"
            f"{site_id}/data.json?app=1&device_status=non_retired&is_mobile=0"
        )
        if session is not None:
            app_data = session.get(app_url, timeout=30).json()
        else:
            app_data = self._session_get(app_url, timeout=30).json()
        app_block = app_data.get("app", {})
        user_id = (
            app_block.get("userId")
            or app_block.get("user_id")
            or app_block.get("user", {}).get("id")
        )

        if not user_id or not str(user_id).isdigit():
            raise AuthError("Could not extract numeric user ID from app data.")

        if not self.battery_id:
            self.battery_id = str(site_id)
        if not self.user_id:
            self.user_id = str(user_id)

        _LOGGER.info(
            "[Enphase] Discovered IDs (user_id=%s, battery_id=%s)",
            self.user_id,
            self.battery_id,
        )

    # -------------------------------------------------------------------------
    # DATA
    # -------------------------------------------------------------------------

    def battery_settings(self):
        """Fetch current battery configuration."""
        url = (
            f"https://enlighten.enphaseenergy.com/service/batteryConfig/api/v1/"
            f"batterySettings/{self.battery_id}?userId={self.user_id}&source=enho"
        )
        r = self._auth_request("GET", url)
        r.raise_for_status()
        _LOGGER.debug("[Enphase] Battery settings fetched.")
        return r.json()

    # -------------------------------------------------------------------------
    # LOCAL IQ GATEWAY
    # -------------------------------------------------------------------------

    def set_envoy_location(self, host: str | None, serial: str | None) -> None:
        """Remember the discovered IQ Gateway host and serial."""
        location = (host, serial)
        if location == self.envoy_location:
            return
        self.envoy_location = location
        self._save_cache()

    def _set_local_token(self, serial: str, token: str) -> None:
        self._local_token = (token, serial)
        self._save_cache()

    def _clear_local_token(self) -> None:
        self._local_token = (None, None)
        self._save_cache()

    def get_local_gateway_token(self, serial: str) -> str:
        """Fetch a local IQ Gateway API token using the Enlighten session."""
        if time.monotonic() < self._local_login_cooldown.get(serial, 0):
            raise AuthError(
                "Local gateway login cooldown is active; skipping cloud login."
            )
        url = f"https://enlighten.enphaseenergy.com/entrez-auth-token?serial_num={serial}"
        with self._session_lock.read():
            generation = self._auth_generation
        auth_error: Exception | None = None
        for attempt in (0, 1):
            r = self._session_get(url, timeout=30)
            if r.status_code in (401, 403):
                auth_error = AuthError(
                    f"Local gateway token request returned HTTP {r.status_code}."
                )
            else:
                r.raise_for_status()
                try:
                    payload = r.json()
                except ValueError:
                    payload = None
                token = payload.get("token") if isinstance(payload, dict) else None
                if token:
                    _LOGGER.debug(
                        "[Enphase] Local gateway token fetched for %s.", serial
                    )
                    self._local_login_cooldown.pop(serial, None)
                    return token
                auth_error = AuthError(
                    "Local gateway token response was invalid."
                )
            if attempt == 0:
                _LOGGER.info(
                    "[Enphase] Local gateway token request failed — re-authenticating."
                )
                self._local_login_cooldown[serial] = time.monotonic() + 900
                self._login(expected_generation=generation)
        raise auth_error or AuthError("Local gateway token request failed.")

    def _local_get(self, url: str, token: str) -> requests.Response:
        """GET a local IQ Gateway URL with a bearer token."""
        return self.local_session.get(
            url,
            timeout=5,
            verify=False,
            allow_redirects=False,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
            },
        )

    def local_status(self, host: str, serial: str) -> dict[str, Any]:
        """Fetch live readings from the IQ Gateway local API."""
        host = validate_envoy_host(host)
        serial = validate_envoy_serial(serial)
        if not host:
            raise ValueError("IQ Gateway host is empty.")
        if not serial:
            raise ValueError("IQ Gateway serial is empty.")

        cached_token, cached_serial = self._local_token
        token = cached_token if cached_serial == serial else None
        fresh_token = False
        if token is None:
            token = self.get_local_gateway_token(serial)
            self._set_local_token(serial, token)
            fresh_token = True

        url = f"https://{host}/ivp/livedata/status"
        r = self._local_get(url, token)
        if r.status_code in (401, 403) and not fresh_token:
            _LOGGER.info("[Enphase] Local gateway token rejected — refreshing.")
            token = self.get_local_gateway_token(serial)
            self._set_local_token(serial, token)
            r = self._local_get(url, token)
        if r.status_code in (401, 403):
            self._clear_local_token()
            raise AuthError(
                f"Local gateway rejected the gateway token (HTTP {r.status_code})."
            )
        r.raise_for_status()
        payload = r.json()
        if not isinstance(payload, dict):
            raise ValueError("Local gateway status response was not an object.")
        return payload

    # -------------------------------------------------------------------------
    # CONSUMPTION / ENERGY STATS
    # -------------------------------------------------------------------------

    def get_today_stats(self) -> dict[str, Any]:
        """Fetch today's energy production, consumption, import/export data.

        Calls /pv/systems/{site_id}/today which returns 15-minute interval
        data and totals (in Wh) for the current day. Only needs the session
        cookie (no JWT/XSRF required).
        """
        site_id = self.battery_id
        if not site_id:
            raise AuthError("No site/battery ID available for today stats query.")

        url = f"https://enlighten.enphaseenergy.com/pv/systems/{site_id}/today"
        r = self._cookie_get(url, label="today stats")
        r.raise_for_status()
        _LOGGER.debug("[Enphase] Today stats fetched for site %s.", site_id)
        return r.json()

    def get_daily_energy(self, start_date: str) -> dict[str, Any]:
        """Fetch daily energy stats from a start date onward.

        Calls /pv/systems/{site_id}/daily_energy?start_date=YYYY-MM-DD
        which returns an array of per-day stats objects, each with totals
        in Wh. Only needs the session cookie.
        """
        site_id = self.battery_id
        if not site_id:
            raise AuthError("No site/battery ID available for daily energy query.")

        url = (
            f"https://enlighten.enphaseenergy.com/pv/systems/"
            f"{site_id}/daily_energy?start_date={start_date}"
        )
        r = self._cookie_get(url, label="daily energy")
        r.raise_for_status()
        _LOGGER.debug("[Enphase] Daily energy fetched for site %s from %s.", site_id, start_date)
        return r.json()

    def get_lifetime_energy(self) -> dict[str, Any]:
        """Fetch lifetime daily energy arrays.

        Calls /pv/systems/{site_id}/lifetime_energy which returns daily
        production and consumption arrays (in Wh) since the system was
        commissioned. Only needs the session cookie.
        """
        site_id = self.battery_id
        if not site_id:
            raise AuthError("No site/battery ID available for lifetime energy query.")

        url = f"https://enlighten.enphaseenergy.com/pv/systems/{site_id}/lifetime_energy"
        r = self._cookie_get(url, label="lifetime energy")
        r.raise_for_status()
        _LOGGER.debug("[Enphase] Lifetime energy fetched for site %s.", site_id)
        return r.json()

    # -------------------------------------------------------------------------
    # ACTIONS (toggles)
    # -------------------------------------------------------------------------

    def set_mode(self, mode: str, enable: bool, start_time: str | None = None, end_time: str | None = None):
        """
        Toggle Enphase battery control modes via the cloud API.

        Accepts either short names (cfg/dtg/rbd) or full keys (cfgControl/dtgControl/rbdControl).
        """
        valid_modes = ["cfg", "dtg", "rbd", "cfgControl", "dtgControl", "rbdControl"]
        if mode not in valid_modes:
            raise ValueError(f"Invalid mode: {mode}")

        # Normalise key
        short_mode = mode.replace("Control", "")
        _LOGGER.info("[Enphase] Setting mode '%s' -> %s", short_mode, enable)

        extra_headers = {
            "origin": "https://battery-profile-ui.enphaseenergy.com",
            "referer": "https://battery-profile-ui.enphaseenergy.com/",
        }

        # Enphase's batterySettings PUT rejects PARTIAL bodies for the schedule
        # controls: sending {"rbdControl": {"enabled": true}} returns HTTP 500
        # ("Request contains invalid or missing parameters required for
        # schedules"). The battery-profile web UI PUTs the FULL settings object,
        # so replicate that: GET current settings, change only the target
        # control block, PUT the whole object back. cfg uses a distinct
        # top-level shape (chargeFromGrid) and is left unchanged.
        if short_mode == "cfg":
            payload = {
                "chargeFromGrid": enable,
                "acceptedItcDisclaimer": self._now_iso(),
            }
        elif short_mode in ("dtg", "rbd"):
            current = self.battery_settings()
            payload = current.get("data", current) if isinstance(current, dict) else {}
            control_key = f"{short_mode}Control"
            control = dict(payload.get(control_key) or {})
            control["enabled"] = enable
            if short_mode == "dtg":
                control["scheduleSupported"] = True
            if start_time and end_time:
                control["startTime"] = self._time_to_minutes(start_time)
                control["endTime"] = self._time_to_minutes(end_time)
            payload[control_key] = control
        else:
            raise ValueError(f"Unsupported mode: {short_mode}")

        url = (
            f"https://enlighten.enphaseenergy.com/service/batteryConfig/api/v1/"
            f"batterySettings/{self.battery_id}?userId={self.user_id}&source=enho"
        )

        _LOGGER.debug(
            "[Enphase] set_mode request: url=%s headers=%s payload=%s",
            url,
            extra_headers,
            payload,
        )
        r = self._auth_request("PUT", url, headers=extra_headers, json=payload)
        _LOGGER.debug(
            "[Enphase] set_mode response: status=%s body=%s",
            r.status_code,
            r.text,
        )

        if not r.ok:
            _LOGGER.error("[Enphase] set_mode(%s) failed: %s %s", short_mode, r.status_code, r.text)
            r.raise_for_status()

        _LOGGER.info("[Enphase] Mode '%s' set successfully (HTTP %s)", short_mode, r.status_code)
        return True

    # -------------------------------------------------------------------------
    # SCHEDULE MANAGEMENT
    # -------------------------------------------------------------------------

    def get_schedules(self):
        """Return all schedules for this site/battery."""
        url = (
            f"https://enlighten.enphaseenergy.com/service/batteryConfig/api/v1/"
            f"battery/sites/{self.battery_id}/schedules"
        )
        r = self._auth_request(
            "GET",
            url,
            headers={
                "origin": "https://battery-profile-ui.enphaseenergy.com",
                "referer": "https://battery-profile-ui.enphaseenergy.com/",
            },
        )
        r.raise_for_status()
        return r.json()

    def add_schedule(
        self,
        schedule_type,
        start_time,
        end_time,
        limit,
        days,
        timezone="UTC",
    ):
        """Add a new schedule entry (mirrors your REST command)."""
        schedule_type = str(schedule_type).upper()
        url = (
            f"https://enlighten.enphaseenergy.com/service/batteryConfig/api/v1/"
            f"battery/sites/{self.battery_id}/schedules"
        )
        extra_headers = {
            "origin": "https://battery-profile-ui.enphaseenergy.com",
            "referer": "https://battery-profile-ui.enphaseenergy.com/",
        }
        payload = {
            "timezone": timezone or "UTC",
            "startTime": start_time[:5],
            "endTime": end_time[:5],
            "limit": int(limit),
            "scheduleType": schedule_type,
            "days": [int(d) for d in days],
        }
        _LOGGER.info("[Enphase] Adding schedule: %s", payload)
        _LOGGER.debug(
            "[Enphase] add_schedule request: url=%s headers=%s payload=%s",
            url,
            extra_headers,
            payload,
        )
        r = self._auth_request("POST", url, headers=extra_headers, json=payload)
        _LOGGER.debug(
            "[Enphase] add_schedule response: status=%s body=%s",
            r.status_code,
            r.text,
        )
        r.raise_for_status()
        _LOGGER.info("[Enphase] Schedule added successfully.")
        return r.json()

    def update_schedule(
        self,
        schedule_id,
        schedule_type,
        start_time,
        end_time,
        limit,
        days,
        timezone="UTC",
    ):
        """Update an existing schedule in-place via PUT (atomic, no delete+create)."""
        schedule_type = str(schedule_type).upper()
        url = (
            f"https://enlighten.enphaseenergy.com/service/batteryConfig/api/v1/"
            f"battery/sites/{self.battery_id}/schedules/{schedule_id}"
        )
        extra_headers = {
            "origin": "https://battery-profile-ui.enphaseenergy.com",
            "referer": "https://battery-profile-ui.enphaseenergy.com/",
        }
        payload = {
            "timezone": timezone or "UTC",
            "startTime": start_time[:5],
            "endTime": end_time[:5],
            "limit": int(limit),
            "scheduleType": schedule_type,
            "days": [int(d) for d in days],
        }
        _LOGGER.info("[Enphase] Updating schedule %s: %s", schedule_id, payload)
        _LOGGER.debug(
            "[Enphase] update_schedule request: url=%s headers=%s payload=%s",
            url,
            extra_headers,
            payload,
        )
        r = self._auth_request("PUT", url, headers=extra_headers, json=payload)
        _LOGGER.debug(
            "[Enphase] update_schedule response: status=%s body=%s",
            r.status_code,
            r.text,
        )
        r.raise_for_status()
        _LOGGER.info("[Enphase] Schedule %s updated successfully.", schedule_id)
        return r.json()

    def delete_schedule(self, schedule_id):
        """Delete a schedule by ID (mirrors your REST command)."""
        url = (
            f"https://enlighten.enphaseenergy.com/service/batteryConfig/api/v1/"
            f"battery/sites/{self.battery_id}/schedules/{schedule_id}/delete"
        )
        extra_headers = {
            "accept": "application/json, text/plain, */*",
            "accept-language": "en-GB,en-US;q=0.9,en;q=0.8",
            "origin": "https://battery-profile-ui.enphaseenergy.com",
            "referer": "https://battery-profile-ui.enphaseenergy.com/",
            "user-agent": "curl/8.14.1",
        }
        _LOGGER.info("[Enphase] Deleting schedule ID %s", schedule_id)
        _LOGGER.debug(
            "[Enphase] delete_schedule request: url=%s headers=%s",
            url,
            extra_headers,
        )
        r = self._auth_request("POST", url, headers=extra_headers, json={})
        _LOGGER.debug(
            "[Enphase] delete_schedule response: status=%s body=%s",
            r.status_code,
            r.text,
        )
        r.raise_for_status()
        _LOGGER.info("[Enphase] Schedule %s deleted successfully.", schedule_id)
        return True

    def validate_schedule(self, schedule_type="dtg", force_opted=False):
        """Validate schedule feasibility (isValid endpoint)."""
        schedule_type = str(schedule_type).upper()
        url = (
            f"https://enlighten.enphaseenergy.com/service/batteryConfig/api/v1/"
            f"battery/sites/{self.battery_id}/schedules/isValid"
        )
        payload = {"scheduleType": schedule_type}
        if schedule_type == "CFG" and force_opted:
            payload["forceScheduleOpted"] = True
        extra_headers = {
            "origin": "https://battery-profile-ui.enphaseenergy.com",
            "referer": "https://battery-profile-ui.enphaseenergy.com/",
        }
        _LOGGER.debug(
            "[Enphase] validate_schedule request: url=%s headers=%s payload=%s",
            url,
            extra_headers,
            payload,
        )
        r = self._auth_request("POST", url, headers=extra_headers, json=payload)
        _LOGGER.debug(
            "[Enphase] validate_schedule response: status=%s body=%s",
            r.status_code,
            r.text,
        )
        r.raise_for_status()
        return r.json()

    # -------------------------------------------------------------------------
    # UTILS
    # -------------------------------------------------------------------------

    def _now_iso(self):
        """Return current UTC time in ISO format (milliseconds precision)."""
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"

    def _time_to_minutes(self, time_value: str | int) -> int:
        """Convert HH:MM strings into minutes since midnight."""
        if isinstance(time_value, int):
            return time_value
        match = re.match(r"^(\d{1,2}):(\d{2})$", str(time_value).strip())
        if not match:
            raise ValueError(f"Invalid time value: {time_value}")
        hours = int(match.group(1))
        minutes = int(match.group(2))
        return hours * 60 + minutes
