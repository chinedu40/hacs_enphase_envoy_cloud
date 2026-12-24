"""Constants for Enphase Envoy Cloud Control integration."""

import ipaddress
import logging
import re

DOMAIN = "enphase_envoy_cloud_control"
NAME = "Enphase Envoy Cloud Control"
VERSION = "1.6.0"
DEVICE_KIND_BATTERY = "battery"
DEVICE_KIND_SCHEDULE_EDITOR = "schedule_editor"

# Common Enphase API URLs
BASE_URL = "https://enlighten.enphaseenergy.com"
LOGIN_URL = f"{BASE_URL}/login"
JWT_URL = f"{BASE_URL}/app-api/jwt_token.json"
SCHEDULE_URL = f"{BASE_URL}/service/batteryConfig/api/v1/battery/sites"
BATTERY_URL = f"{BASE_URL}/service/batteryConfig/api/v1/batterySettings"

# Create a shared logger for the integration
LOGGER = logging.getLogger(__package__)

# Config keys
CONF_EMAIL = "email"
CONF_PASSWORD = "password"
CONF_USER_ID = "user_id"
CONF_BATTERY_ID = "battery_id"
CONF_SITE_ID = "site_id"

# Defaults
DEFAULT_POLL_INTERVAL = 30


_HOSTNAME_RE = re.compile(
    r"^(?=.{1,253}$)(?!-)[A-Za-z0-9-]{1,63}(?<!-)"
    r"(?:\.(?!-)[A-Za-z0-9-]{1,63}(?<!-))*$"
)


def _is_ip(value: str, version: int | None = None) -> bool:
    try:
        ip = ipaddress.ip_address(value)
    except ValueError:
        return False
    return version is None or ip.version == version


def validate_envoy_host(value: str) -> str:
    """Return a cleaned IQ Gateway host or raise ValueError."""
    host = (value or "").strip()
    if not host:
        return ""
    if any(ord(ch) < 33 or ord(ch) > 126 for ch in host):
        raise ValueError("Use only the IQ Gateway IP address or hostname")

    port = None
    if host.startswith("["):
        end = host.find("]")
        if end == -1:
            raise ValueError("Use only the IQ Gateway IP address or hostname")
        address = host[1:end]
        remainder = host[end + 1 :]
        if remainder:
            if not remainder.startswith(":"):
                raise ValueError("Use only the IQ Gateway IP address or hostname")
            port = remainder[1:]
        if not _is_ip(address, version=6):
            raise ValueError("Use only the IQ Gateway IP address or hostname")
    else:
        if host.count(":") > 1:
            raise ValueError("Wrap IPv6 addresses in brackets")
        address = host
        if ":" in host:
            address, port = host.rsplit(":", 1)
        if not address:
            raise ValueError("Use only the IQ Gateway IP address or hostname")
        if not _is_ip(address):
            if re.fullmatch(r"[0-9.]+", address) or not _HOSTNAME_RE.match(address):
                raise ValueError("Use only the IQ Gateway IP address or hostname")

    if port is not None:
        if not port.isdigit() or not (1 <= int(port) <= 65535):
            raise ValueError("Use a valid port")
    return host


def validate_envoy_serial(value: str) -> str:
    """Return a cleaned numeric IQ Gateway serial or raise ValueError."""
    serial = (value or "").strip()
    if not serial:
        return ""
    if not (serial.isascii() and serial.isdigit()):
        raise ValueError("Use only the numeric IQ Gateway serial number")
    return serial
