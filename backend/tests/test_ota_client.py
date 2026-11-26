"""OTA client: device token storage, primary MAC and the check flow (src/services/ota_client.py)."""

import json
import stat

import httpx
import pytest

from src.services import ota_client


@pytest.fixture
def token_path(tmp_path, monkeypatch):
    path = tmp_path / "backend" / ".ota_device_token"
    monkeypatch.setenv("OTA_TOKEN_FILE", str(path))
    return path


def _fake_net(tmp_path, monkeypatch, ifaces: dict, route_iface: str | None):
    """ifaces: name -> (mac, physical)"""
    net = tmp_path / "net"
    for name, (mac, physical) in ifaces.items():
        d = net / name
        d.mkdir(parents=True)
        (d / "address").write_text(mac + "\n")
        if physical:
            (d / "device").mkdir()
    route = tmp_path / "route"
    lines = ["Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\tMTU\tWindow\tIRTT"]
    if route_iface:
        lines.append(f"{route_iface}\t00000000\t0102A8C0\t0003\t0\t0\t100\t00000000\t0\t0\t0")
    lines.append("docker0\t000011AC\t00000000\t0001\t0\t0\t0\t0000FFFF\t0\t0\t0")
    route.write_text("\n".join(lines) + "\n")
    monkeypatch.setattr(ota_client, "_SYS_NET", net)
    monkeypatch.setattr(ota_client, "_PROC_ROUTE", route)


# ── token file ───────────────────────────────────────────────────────────────


def test_token_roundtrip_and_mode(token_path):
    assert ota_client.load_token() == ""
    assert ota_client.auth_headers() == {}
    ota_client.save_token("abc123\n")
    assert ota_client.load_token() == "abc123"
    assert ota_client.auth_headers() == {"X-Device-Token": "abc123"}
    assert stat.S_IMODE(token_path.stat().st_mode) == 0o600
    ota_client.forget_token()
    ota_client.forget_token()  # no error when already gone
    assert ota_client.load_token() == ""


# ── primary MAC ──────────────────────────────────────────────────────────────


def test_mac_of_default_route_not_docker_bridge(tmp_path, monkeypatch):
    _fake_net(tmp_path, monkeypatch, {
        "br-1a2b": ("02:42:aa:bb:cc:dd", False),
        "docker0": ("02:42:11:22:33:44", False),
        "enp3s0": ("00:05:1B:A1:87:69", True),
        "lo": ("00:00:00:00:00:00", False),
    }, route_iface="enp3s0")
    assert ota_client.primary_mac() == "00:05:1b:a1:87:69"


def test_mac_falls_back_to_physical_nic(tmp_path, monkeypatch):
    # default route over a VPN interface (no "device" link): use the physical NIC
    _fake_net(tmp_path, monkeypatch, {
        "br-1a2b": ("02:42:aa:bb:cc:dd", False),
        "eno1": ("aa:bb:cc:00:11:22", True),
        "wg0": ("00:00:00:00:00:00", False),
    }, route_iface="wg0")
    assert ota_client.primary_mac() == "aa:bb:cc:00:11:22"


def test_mac_empty_inside_a_container(tmp_path, monkeypatch):
    # only a veth with the default route (no "device" link): no MAC, like ota-update.sh
    _fake_net(tmp_path, monkeypatch, {"eth0": ("f6:5d:c1:11:ef:03", False)}, route_iface="eth0")
    assert ota_client.primary_mac() == ""


def test_mac_empty_without_interfaces(tmp_path, monkeypatch):
    _fake_net(tmp_path, monkeypatch, {"lo": ("00:00:00:00:00:00", False)}, route_iface=None)
    assert ota_client.primary_mac() == ""


# ── check flow ───────────────────────────────────────────────────────────────


class FakeServer:
    """Minimal stand-in for the OTA server's device token rules."""

    def __init__(self):
        self.token = None
        self.requests = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        sent = request.headers.get("x-device-token")
        self.requests.append((body, sent))
        if sent:
            if sent != self.token:
                return httpx.Response(401, json={"detail": "Invalid device token"})
            return httpx.Response(200, json={"update_available": False})
        if body.get("request_token") and self.token is None:
            self.token = f"tok-{len(self.requests)}"
            return httpx.Response(200, json={"update_available": False, "device_token": self.token})
        return httpx.Response(200, json={"update_available": False, "device_token": None})


def _client(server: FakeServer) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(server.handler))


def test_check_enrolls_then_uses_token(token_path, monkeypatch):
    monkeypatch.setattr(ota_client, "primary_mac", lambda: "aa:bb:cc:00:11:22")
    server = FakeServer()
    with _client(server) as c:
        ota_client.check(c, "http://ota", {"device_id": 3})
        assert ota_client.load_token() == server.token
        ota_client.check(c, "http://ota", {"device_id": 3})
    (first, first_tok), (second, second_tok) = server.requests
    assert first["request_token"] is True and first_tok is None
    assert first["mac_address"] == "aa:bb:cc:00:11:22"
    assert second["request_token"] is False and second_tok == server.token


def test_check_recovers_after_admin_reset(token_path, monkeypatch):
    monkeypatch.setattr(ota_client, "primary_mac", lambda: "")
    ota_client.save_token("old-token")
    server = FakeServer()  # the admin reset: the server has no token
    with _client(server) as c:
        data = ota_client.check(c, "http://ota", {"device_id": 3})
    assert data["device_token"] == server.token
    assert ota_client.load_token() == server.token
    assert [t for _, t in server.requests] == ["old-token", None]


def test_check_401_without_token_raises(token_path, monkeypatch):
    monkeypatch.setattr(ota_client, "primary_mac", lambda: "")
    transport = httpx.MockTransport(lambda r: httpx.Response(401, json={"detail": "Device token required"}))
    with httpx.Client(transport=transport) as c, pytest.raises(httpx.HTTPStatusError):
        ota_client.check(c, "http://ota", {"device_id": 3})
    assert ota_client.load_token() == ""


def test_check_keeps_no_token_when_refused(token_path, monkeypatch):
    """The server refuses to enroll (already enrolled elsewhere): nothing is saved, the next check asks again."""
    monkeypatch.setattr(ota_client, "primary_mac", lambda: "")
    server = FakeServer()
    server.token = "someone-else"
    with _client(server) as c:
        data = ota_client.check(c, "http://ota", {"device_id": 3})
    assert data["device_token"] is None
    assert ota_client.load_token() == ""
