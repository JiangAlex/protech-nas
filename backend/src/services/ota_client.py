"""OTA server client helpers: device token and the MAC of the primary network interface.

The OTA server (protech-nas-server-manager, Redmine #147) protects /api/ota/nas/check, download and
report with a per-device token:

- A device without a token sends "request_token": true in its check. The server issues a token once,
  in the check response ("device_token"). It is kept in OTA_TOKEN_FILE and sent as X-Device-Token on
  every later request.
- The server never issues a second token to an enrolled device; an admin "reset token" allows a new
  one. After a reset the old token gets 401: the check then forgets it and asks again, once.

The token file is shared with scripts/ota-update.sh (same default path, same format: the token alone,
mode 600). Default: backend/.ota_device_token (ignored by git; OTA updates only run `git checkout`, so
the file survives updates).
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Any

TOKEN_HEADER = "X-Device-Token"
_DEFAULT_TOKEN_FILE = Path(__file__).resolve().parents[2] / ".ota_device_token"
_SYS_NET = Path("/sys/class/net")
_PROC_ROUTE = Path("/proc/net/route")


def token_file() -> Path:
    return Path(os.getenv("OTA_TOKEN_FILE") or _DEFAULT_TOKEN_FILE)


def load_token() -> str:
    try:
        return token_file().read_text().strip()
    except OSError:
        return ""


def save_token(token: str) -> None:
    """Write the token atomically, readable by the owner only."""
    path = token_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".ota_device_token.", dir=str(path.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(token.strip())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def forget_token() -> None:
    try:
        token_file().unlink()
    except FileNotFoundError:
        pass


def auth_headers() -> dict[str, str]:
    token = load_token()
    return {TOKEN_HEADER: token} if token else {}


def _read_mac(iface: str) -> str:
    try:
        mac = (_SYS_NET / iface / "address").read_text().strip().lower()
    except OSError:
        return ""
    return "" if not mac or mac == "00:00:00:00:00:00" else mac


def _default_route_iface() -> str:
    """Interface of the IPv4 default route with the lowest metric, "" when there is none."""
    best, best_metric = "", None
    try:
        lines = _PROC_ROUTE.read_text().splitlines()[1:]
    except OSError:
        return ""
    for line in lines:
        cols = line.split()
        if len(cols) < 7 or cols[1] != "00000000":
            continue
        try:
            flags, metric = int(cols[3], 16), int(cols[6])
        except ValueError:
            continue
        if not flags & 0x1:  # RTF_UP
            continue
        if best_metric is None or metric < best_metric:
            best, best_metric = cols[0], metric
    return best


def primary_mac() -> str:
    """MAC of the primary interface: the default route's interface, else the first physical NIC.

    Virtual interfaces (Docker bridges, veth, VPN) are never used: their MAC can change when they are
    recreated, and the OTA server compares the MAC when it issues a token. Without a physical NIC (for
    example inside a container) the result is "" and no MAC is sent, like scripts/ota-update.sh.
    """
    iface = _default_route_iface()
    if iface and (_SYS_NET / iface / "device").exists():
        mac = _read_mac(iface)
        if mac:
            return mac
    try:
        names = sorted(p.name for p in _SYS_NET.iterdir())
    except OSError:
        names = []
    for name in names:  # physical NICs have a "device" link
        if name != "lo" and (_SYS_NET / name / "device").exists():
            mac = _read_mac(name)
            if mac:
                return mac
    return ""


def check(client: Any, server_url: str, payload: dict) -> dict:
    """POST /api/ota/nas/check with the device token; keep a newly issued token.

    `client` is an httpx.Client. Raises httpx.HTTPStatusError for error responses.
    """
    url = f"{server_url}/api/ota/nas/check"
    token = load_token()
    body = dict(payload)
    body["mac_address"] = primary_mac() or body.get("mac_address") or None
    body["request_token"] = not token
    resp = client.post(url, json=body, headers=auth_headers())
    if resp.status_code == 401 and token:
        # The server no longer accepts our token (for example an admin reset): ask for a new one, once
        forget_token()
        body["request_token"] = True
        resp = client.post(url, json=body)
    resp.raise_for_status()
    data = resp.json()
    issued = data.get("device_token")
    if issued:
        save_token(issued)
    return data
