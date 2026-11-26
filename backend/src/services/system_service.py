"""System service — collects system info via psutil."""

import os
import platform
import time
from datetime import datetime, timedelta
import psutil


def _get_os_pretty_name() -> str:
    """Get OS pretty name (e.g. 'Ubuntu 24.04.1 LTS') instead of kernel version."""
    try:
        info = platform.freedesktop_os_release()
        return info.get("PRETTY_NAME", f"{platform.system()} {platform.release()}")
    except (OSError, AttributeError):
        # Fallback: read /etc/os-release directly
        try:
            with open("/etc/os-release") as f:
                for line in f:
                    if line.startswith("PRETTY_NAME="):
                        return line.split("=", 1)[1].strip().strip('"')
        except FileNotFoundError:
            pass
    return f"{platform.system()} {platform.release()}"


def get_system_info() -> dict:
    """Get system overview: CPU, RAM, disk, network rate, disk IO, temperature, RAID, Docker."""
    # CPU
    cpu_percent = psutil.cpu_percent(interval=0.5)
    cpu_count = psutil.cpu_count()
    cpu_freq = psutil.cpu_freq()

    # Memory
    mem = psutil.virtual_memory()

    # Disk usage (root partition)
    disk = psutil.disk_usage("/")

    # Network I/O (cumulative)
    net = psutil.net_io_counters()

    # Network rate (per second) — sample twice
    net1 = psutil.net_io_counters()
    time.sleep(0.5)
    net2 = psutil.net_io_counters()
    net_upload_rate = round((net2.bytes_sent - net1.bytes_sent) * 2 / 1024, 1)  # KB/s
    net_download_rate = round((net2.bytes_recv - net1.bytes_recv) * 2 / 1024, 1)  # KB/s

    # Disk I/O rate
    dio1 = psutil.disk_io_counters()
    time.sleep(0.5)
    dio2 = psutil.disk_io_counters()
    if dio1 and dio2:
        disk_read_rate = round((dio2.read_bytes - dio1.read_bytes) * 2 / 1024, 1)  # KB/s
        disk_write_rate = round((dio2.write_bytes - dio1.write_bytes) * 2 / 1024, 1)  # KB/s
    else:
        disk_read_rate = 0
        disk_write_rate = 0

    # Temperature
    temperatures = {}
    try:
        temps = psutil.sensors_temperatures()
        for chip, entries in temps.items():
            for entry in entries:
                label = entry.label or chip
                temperatures[label] = {
                    "current": entry.current,
                    "high": entry.high,
                    "critical": entry.critical,
                }
    except (AttributeError, Exception):
        pass

    # RAID status
    raid_status = None
    try:
        with open("/proc/mdstat", "r") as f:
            mdstat = f.read()
        if "md" in mdstat and "active" in mdstat:
            import re
            # Parse basic raid info
            md_match = re.search(r"(md\d+)\s*:\s*active\s+(\w+)\s+(.+)", mdstat)
            if md_match:
                array_name = md_match.group(1)
                raid_level = md_match.group(2)
                members = md_match.group(3).split()
                # Check for [UU] or [_U] etc.
                status_match = re.search(r"\[(\d+)/(\d+)\]\s*\[([U_]+)\]", mdstat)
                if status_match:
                    total = int(status_match.group(1))
                    active = int(status_match.group(2))
                    health = status_match.group(3)
                    degraded = "_" in health
                else:
                    total = len(members)
                    active = total
                    health = "U" * total
                    degraded = False
                # Check rebuild progress
                recovery_match = re.search(r"recovery\s*=\s*([\d.]+)%.*finish=([\d.]+)min", mdstat)
                rebuild = None
                if recovery_match:
                    rebuild = {
                        "percent": float(recovery_match.group(1)),
                        "finish_min": float(recovery_match.group(2)),
                    }
                raid_status = {
                    "array": f"/dev/{array_name}",
                    "level": raid_level,
                    "total_devices": total,
                    "active_devices": active,
                    "health": health,
                    "degraded": degraded,
                    "rebuild": rebuild,
                }
    except FileNotFoundError:
        pass

    # Docker summary
    docker_summary = {"running": 0, "stopped": 0, "total": 0, "containers": []}
    try:
        import subprocess as _sp
        result = _sp.run(
            ["docker", "ps", "-a", "--format", "{{.Names}}\t{{.Status}}\t{{.Image}}"],
            capture_output=True, text=True, timeout=5
        )
        if result.returncode == 0 and result.stdout.strip():
            for line in result.stdout.strip().split("\n"):
                parts = line.split("\t")
                if len(parts) >= 3:
                    name, status, image = parts[0], parts[1], parts[2]
                    is_running = status.startswith("Up")
                    docker_summary["total"] += 1
                    if is_running:
                        docker_summary["running"] += 1
                    else:
                        docker_summary["stopped"] += 1
                    docker_summary["containers"].append({
                        "name": name,
                        "status": status,
                        "image": image,
                        "running": is_running,
                    })
    except Exception:
        pass

    # Uptime
    boot_time = psutil.boot_time()
    uptime_seconds = int(time.time() - boot_time)
    days, remainder = divmod(uptime_seconds, 86400)
    hours, remainder = divmod(remainder, 3600)
    minutes, _ = divmod(remainder, 60)

    return {
        "hostname": platform.node(),
        "os": _get_os_pretty_name(),
        "arch": platform.machine(),
        "cpu": {
            "percent": cpu_percent,
            "cores": cpu_count,
            "freq_mhz": round(cpu_freq.current, 0) if cpu_freq else 0,
        },
        "memory": {
            "total_gb": round(mem.total / (1024**3), 2),
            "used_gb": round(mem.used / (1024**3), 2),
            "percent": mem.percent,
        },
        "disk": {
            "total_gb": round(disk.total / (1024**3), 2),
            "used_gb": round(disk.used / (1024**3), 2),
            "percent": disk.percent,
        },
        "disk_io": {
            "read_kb_s": disk_read_rate,
            "write_kb_s": disk_write_rate,
        },
        "network": {
            "bytes_sent_mb": round(net.bytes_sent / (1024**2), 2),
            "bytes_recv_mb": round(net.bytes_recv / (1024**2), 2),
            "upload_kb_s": net_upload_rate,
            "download_kb_s": net_download_rate,
        },
        "temperatures": temperatures,
        "raid": raid_status,
        "docker": docker_summary,
        "uptime": f"{days}d {hours}h {minutes}m",
        "uptime_seconds": uptime_seconds,
    }


import subprocess
import json
import re


def _run(cmd: list[str], timeout: int = 30) -> tuple[int, str, str]:
    """Run a command and return (returncode, stdout, stderr)."""
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout, r.stderr
    except subprocess.TimeoutExpired:
        return -1, "", "Command timed out"
    except Exception as e:
        return -1, "", str(e)


def _sudo_run(cmd: list[str], timeout: int = 60) -> tuple[int, str, str]:
    """Run a command with sudo and return (returncode, stdout, stderr)."""
    try:
        r = subprocess.run(["sudo"] + cmd, capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout, r.stderr
    except subprocess.TimeoutExpired:
        return -1, "", "Command timed out"
    except Exception as e:
        return -1, "", str(e)


# ─── System Logs ──────────────────────────────────────────────────────────────

def get_system_logs(unit: str = None, lines: int = 100, since: str = None) -> dict:
    """Read system logs via journalctl.

    Args:
        unit: Systemd unit to filter (e.g. "smbd", "docker"). None for all.
        lines: Number of lines to return (1-5000).
        since: Time filter (e.g. "1 hour ago", "2026-07-20"). None for no filter.

    Returns:
        {
            "success": bool,
            "logs": list[{"timestamp": str, "unit": str, "priority": str, "message": str}]
        }
    """
    # Validate lines
    lines = max(1, min(lines, 5000))

    cmd = ["journalctl", "--output=json", f"-n{lines}", "--no-pager"]

    if unit:
        # Validate unit name (prevent injection)
        if not re.match(r"^[a-zA-Z0-9\-_.@]+$", unit):
            return {"success": False, "error": f"Invalid unit name: {unit}"}
        cmd += ["-u", unit]

    if since:
        # Basic validation
        if not re.match(r"^[\d\-\s:a-zA-Z]+$", since):
            return {"success": False, "error": f"Invalid since format: {since}"}
        cmd += [f"--since={since}"]

    rc, out, err = _run(cmd, timeout=15)
    if rc != 0 and not out:
        return {"success": False, "error": err.strip() or "journalctl failed"}

    # Parse JSON lines
    log_entries = []
    for line in out.strip().split("\n"):
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
            log_entries.append({
                "timestamp": entry.get("__REALTIME_TIMESTAMP", ""),
                "unit": entry.get("_SYSTEMD_UNIT", entry.get("SYSLOG_IDENTIFIER", "")),
                "priority": str(entry.get("PRIORITY", "")),
                "message": entry.get("MESSAGE", ""),
            })
        except json.JSONDecodeError:
            continue

    return {"success": True, "logs": log_entries}


# ─── Power Management ─────────────────────────────────────────────────────────

_ALLOWED_POWER_ACTIONS = ("shutdown", "reboot")


def power_action(action: str) -> dict:
    """Execute a power action (shutdown or reboot).

    Args:
        action: "shutdown" or "reboot".

    Returns:
        {"success": bool, "message": str}

    WARNING: This will immediately shut down or reboot the system.
    """
    if action not in _ALLOWED_POWER_ACTIONS:
        return {"success": False, "error": f"Invalid action: {action}. Allowed: {', '.join(_ALLOWED_POWER_ACTIONS)}"}

    if action == "shutdown":
        cmd = ["shutdown", "-h", "now"]
    else:
        cmd = ["reboot"]

    rc, _, err = _sudo_run(cmd, timeout=10)
    # Command may not return if system shuts down immediately
    if rc != 0 and rc != -1:
        return {"success": False, "error": err.strip() or f"{action} failed"}

    return {"success": True, "message": f"System {action} initiated"}


# ─── Temperature ──────────────────────────────────────────────────────────────

def get_temperatures() -> dict:
    """Get CPU and disk temperatures.

    Returns:
        {
            "success": bool,
            "cpu_temp_c": float | None,
            "disks": list[{"device": str, "temp_c": int}]
        }
    """
    cpu_temp = _get_cpu_temperature()
    disk_temps = _get_disk_temperatures()

    return {
        "success": True,
        "cpu_temp_c": cpu_temp,
        "disks": disk_temps,
    }


def _get_cpu_temperature() -> float | None:
    """Read CPU temperature from lm-sensors or thermal zone."""
    # Try sensors first
    rc, out, _ = _run(["sensors", "--json"])
    if rc == 0 and out.strip():
        try:
            data = json.loads(out)
            # Look for coretemp or k10temp
            for chip_name, chip_data in data.items():
                if not isinstance(chip_data, dict):
                    continue
                for key, value in chip_data.items():
                    if isinstance(value, dict):
                        for sub_key, sub_val in value.items():
                            if "input" in sub_key and isinstance(sub_val, (int, float)):
                                return round(sub_val, 1)
        except (json.JSONDecodeError, KeyError):
            pass

    # Fallback: read thermal zone
    try:
        temp_str = open("/sys/class/thermal/thermal_zone0/temp").read().strip()
        return round(int(temp_str) / 1000.0, 1)
    except (FileNotFoundError, ValueError):
        pass

    return None


def _get_disk_temperatures() -> list[dict]:
    """Read disk temperatures via smartctl."""
    disks = []

    # Get list of block devices
    rc, out, _ = _run(["lsblk", "-dn", "-o", "NAME,TYPE"])
    if rc != 0:
        return disks

    for line in out.strip().split("\n"):
        parts = line.split()
        if len(parts) >= 2 and parts[1] == "disk":
            device = f"/dev/{parts[0]}"
            rc, smart_out, _ = _sudo_run(["smartctl", "-A", "--json=c", device])
            if rc in (0, 4):  # 4 = SMART ok but some attrs failing
                try:
                    data = json.loads(smart_out)
                    temp_obj = data.get("temperature", {})
                    if isinstance(temp_obj, dict) and "current" in temp_obj:
                        disks.append({"device": device, "temp_c": temp_obj["current"]})
                except (json.JSONDecodeError, KeyError):
                    continue

    return disks


# ─── Service Management ───────────────────────────────────────────────────────

def list_services() -> dict:
    """List systemd services and their status.

    Returns:
        {"success": bool, "services": list[{"name": str, "status": str, "enabled": bool, "description": str}]}
    """
    rc, out, err = _run(["systemctl", "list-units", "--type=service", "--all", "--no-pager", "--plain", "--no-legend"])
    if rc != 0:
        return {"success": False, "error": err.strip() or "systemctl failed"}

    services = []
    for line in out.strip().split("\n"):
        parts = line.split(None, 4)
        if len(parts) >= 4:
            name = parts[0].replace(".service", "")
            status = parts[2]  # active/inactive/failed
            description = parts[4] if len(parts) > 4 else ""

            # Check if enabled
            r = subprocess.run(["systemctl", "is-enabled", parts[0]], capture_output=True, text=True)
            enabled = r.stdout.strip() == "enabled"

            services.append({
                "name": name,
                "status": status,
                "enabled": enabled,
                "description": description,
            })

    return {"success": True, "services": services}


def control_service(name: str, action: str) -> dict:
    """Start, stop, restart, enable or disable a systemd service.

    Args:
        name: Service name (without .service suffix).
        action: "start" | "stop" | "restart" | "enable" | "disable"
    """
    allowed_actions = ("start", "stop", "restart", "enable", "disable")
    if action not in allowed_actions:
        return {"success": False, "error": f"Invalid action: {action}. Allowed: {', '.join(allowed_actions)}"}

    if not re.match(r"^[a-zA-Z0-9\-_.@]+$", name):
        return {"success": False, "error": f"Invalid service name: {name}"}

    rc, _, err = _run(["systemctl", action, f"{name}.service"])
    if rc != 0:
        return {"success": False, "error": f"systemctl {action} {name} failed: {err.strip()}"}

    return {"success": True, "message": f"Service {name} {action}ed"}


# ─── System Settings ──────────────────────────────────────────────────────────

def update_system_settings(config: dict) -> dict:
    """Update system settings (hostname, timezone, NTP).

    Args:
        config: {"hostname": str, "timezone": str, "ntp_enabled": bool}
    """
    errors = []

    hostname = config.get("hostname")
    if hostname:
        if not re.match(r"^[a-zA-Z0-9\-]{1,63}$", hostname):
            return {"success": False, "error": f"Invalid hostname: {hostname}"}
        rc, _, err = _run(["hostnamectl", "set-hostname", hostname])
        if rc != 0:
            errors.append(f"hostname: {err.strip()}")

    timezone = config.get("timezone")
    if timezone:
        rc, _, err = _run(["timedatectl", "set-timezone", timezone])
        if rc != 0:
            errors.append(f"timezone: {err.strip()}")

    ntp_enabled = config.get("ntp_enabled")
    if ntp_enabled is not None:
        val = "true" if ntp_enabled else "false"
        rc, _, err = _run(["timedatectl", "set-ntp", val])
        if rc != 0:
            errors.append(f"ntp: {err.strip()}")

    if errors:
        return {"success": False, "error": "; ".join(errors)}
    return {"success": True, "message": "System settings updated"}


# ─── Hardware Info ────────────────────────────────────────────────────────────

def get_hardware_info() -> dict:
    """Get detailed hardware information.

    Returns:
        {"success": bool, "cpu": dict, "memory": dict, "pci_devices": list}
    """
    # CPU
    cpu_info = {}
    rc, out, _ = _run(["lscpu"])
    if rc == 0:
        for line in out.split("\n"):
            if ":" in line:
                key, _, val = line.partition(":")
                key = key.strip()
                val = val.strip()
                if "Model name" in key:
                    cpu_info["model"] = val
                elif key == "CPU(s)":
                    cpu_info["cores"] = int(val) if val.isdigit() else val
                elif "Thread(s) per core" in key:
                    cpu_info["threads_per_core"] = int(val) if val.isdigit() else val

    # Memory
    memory_info = {}
    rc, out, _ = _run(["free", "-b", "--si"])
    if rc == 0:
        lines = out.strip().split("\n")
        if len(lines) >= 2:
            parts = lines[1].split()
            if len(parts) >= 2:
                memory_info["total_gb"] = round(int(parts[1]) / (1000 ** 3), 1)

    # PCI
    pci_devices = []
    rc, out, _ = _run(["lspci", "-m"])
    if rc == 0:
        for line in out.strip().split("\n")[:20]:  # Limit to 20
            pci_devices.append(line.strip())

    return {
        "success": True,
        "cpu": cpu_info,
        "memory": memory_info,
        "pci_devices": pci_devices,
    }


# ─── System Updates (OTA) ─────────────────────────────────────────────────────

import hashlib
import shutil
import tarfile
import tempfile

try:
    import httpx
    _HAS_HTTPX = True
except ImportError:
    _HAS_HTTPX = False

from ..config import settings
from . import ota_client


def _get_current_version() -> str:
    """Read current version from VERSION file."""
    version_file = os.path.join(settings.OTA_APP_DIR, "VERSION")
    try:
        with open(version_file) as f:
            return f.read().strip()
    except FileNotFoundError:
        # Fallback: try relative path (dev mode)
        fallback = os.path.join(os.path.dirname(__file__), "..", "..", "..", "VERSION")
        try:
            with open(os.path.abspath(fallback)) as f:
                return f.read().strip()
        except FileNotFoundError:
            return "unknown"


def _get_mac_address() -> str:
    """Get the MAC address of the primary network interface (default route, else the first physical NIC).

    Docker bridges and other virtual interfaces are skipped: the OTA server compares the MAC when it
    issues the device token, and their MAC changes when they are recreated.
    """
    return ota_client.primary_mac()


def _get_current_git_hash() -> str:
    """Get current git commit hash."""
    rc, out, _ = _run(["git", "-C", settings.OTA_APP_DIR, "rev-parse", "--short", "HEAD"])
    if rc == 0:
        return out.strip()
    # Fallback: try CWD (dev mode)
    rc, out, _ = _run(["git", "rev-parse", "--short", "HEAD"])
    return out.strip() if rc == 0 else "unknown"


def check_updates() -> dict:
    """Check for available OTA updates from the update server.

    Calls POST /api/ota/check on the OTA server.

    Returns:
        {
            "success": bool,
            "update_available": bool,
            "current_version": str,
            "latest_version": str,
            "latest_git_hash": str,
            "changelog": str,
            "released_at": str,
        }
    """
    if not _HAS_HTTPX:
        return {"success": False, "error": "httpx not installed. Run: pip install httpx"}

    current_version = _get_current_version()
    current_hash = _get_current_git_hash()

    try:
        with httpx.Client(timeout=15) as client:
            # Sends the device token (X-Device-Token), or asks for one; see ota_client
            data = ota_client.check(
                client,
                settings.OTA_SERVER_URL,
                {
                    "device_id": settings.OTA_DEVICE_ID,
                    "current_version": current_version,
                    "current_git_hash": current_hash,
                    "mac_address": _get_mac_address(),
                    "device_type": "nas",
                    "deploy_mode": settings.OTA_DEPLOY_MODE,
                },
            )
    except httpx.ConnectError:
        return {"success": False, "error": f"Cannot connect to OTA server: {settings.OTA_SERVER_URL}"}
    except httpx.HTTPStatusError as e:
        if e.response.status_code == 401:
            return {
                "success": False,
                "error": "OTA server rejected this device (401): no valid device token. "
                         "Ask the server admin to check the device's authentication log or reset its token.",
            }
        return {"success": False, "error": f"OTA server error: {e.response.status_code}"}
    except Exception as e:
        return {"success": False, "error": f"OTA check failed: {str(e)}"}

    return {
        "success": True,
        "update_available": data.get("update_available", False),
        "current_version": data.get("current_version", current_version),
        "latest_version": data.get("latest_version", current_version),
        "latest_git_hash": data.get("latest_git_hash", ""),
        "changelog": data.get("changelog", ""),
        "frontend_artifact_url": data.get("frontend_artifact_url"),
        "released_at": data.get("released_at", ""),
    }


def _get_download_info() -> dict | None:
    """Fetch download info from OTA server (GET /api/ota/download/{device_id})."""
    try:
        with httpx.Client(timeout=15) as client:
            resp = client.get(
                f"{settings.OTA_SERVER_URL}/api/ota/nas/download/{settings.OTA_DEVICE_ID}",
                headers=ota_client.auth_headers(),
            )
            if resp.status_code == 404:
                return None
            resp.raise_for_status()
            return resp.json()
    except Exception:
        return None


def _report_update(from_version: str, to_version: str, to_git_hash: str, status: str, error_message: str = "") -> None:
    """Report update result to OTA server (POST /api/ota/report)."""
    try:
        with httpx.Client(timeout=15) as client:
            client.post(
                f"{settings.OTA_SERVER_URL}/api/ota/nas/report",
                headers=ota_client.auth_headers(),
                json={
                    "device_id": settings.OTA_DEVICE_ID,
                    "from_version": from_version,
                    "to_version": to_version,
                    "to_git_hash": to_git_hash,
                    "status": status,
                    "error_message": error_message,
                },
            )
    except Exception:
        pass  # Best effort


def _download_frontend_artifact(artifact_url: str, checksum: str | None) -> str | None:
    """Download and verify frontend artifact. Returns temp file path or None."""
    try:
        full_url = f"{settings.OTA_SERVER_URL}{artifact_url}"
        tmp_file = tempfile.mktemp(suffix=".tar.gz", prefix="frontend-")

        with httpx.Client(timeout=120) as client:
            with client.stream("GET", full_url) as resp:
                resp.raise_for_status()
                with open(tmp_file, "wb") as f:
                    for chunk in resp.iter_bytes(chunk_size=8192):
                        f.write(chunk)

        # Verify checksum
        if checksum and checksum != "null":
            expected = checksum.replace("sha256:", "")
            sha256 = hashlib.sha256()
            with open(tmp_file, "rb") as f:
                for chunk in iter(lambda: f.read(8192), b""):
                    sha256.update(chunk)
            if sha256.hexdigest() != expected:
                os.unlink(tmp_file)
                return None

        return tmp_file
    except Exception:
        return None


def apply_updates() -> dict:
    """Apply OTA update: git pull backend + download frontend artifact + restart.

    Follows the OTA flow:
    1. Get download info from server
    2. Git fetch + checkout target hash
    3. pip install requirements
    4. Download & deploy frontend artifact (systemd mode)
    5. Restart service
    6. Health check
    7. Rollback on failure
    8. Report result to server

    Returns:
        {"success": bool, "message": str, "from_version": str, "to_version": str, "status": str}
    """
    if not _HAS_HTTPX:
        return {"success": False, "error": "httpx not installed. Run: pip install httpx"}

    # Check lock file
    lock_file = "/tmp/protech-nas-update.lock"
    if os.path.exists(lock_file):
        return {"success": False, "error": "Update already in progress"}

    current_version = _get_current_version()
    app_dir = settings.OTA_APP_DIR
    web_dir = settings.OTA_WEB_DIR

    # Get download info
    download_info = _get_download_info()
    if not download_info:
        return {"success": False, "error": "No update available or cannot fetch download info"}

    target_version = download_info.get("version", "")
    target_hash = download_info.get("git_hash", "")
    frontend_url = download_info.get("frontend_artifact_url")
    frontend_checksum = download_info.get("frontend_checksum")
    deploy_mode = download_info.get("deploy_mode", settings.OTA_DEPLOY_MODE)

    # Create lock
    try:
        with open(lock_file, "w") as f:
            f.write(str(os.getpid()))
    except OSError:
        pass

    error_message = ""
    status = ""

    try:
        # Record old hash for rollback
        rc, old_hash_out, _ = _run(["git", "-C", app_dir, "rev-parse", "HEAD"])
        old_hash = old_hash_out.strip() if rc == 0 else ""

        if deploy_mode == "docker":
            # ─── Docker mode ─────────────────────────────────────────────
            # git fetch + checkout
            rc, _, err = _run(["git", "-C", app_dir, "fetch", "origin", "main"], timeout=120)
            if rc != 0:
                error_message = f"git fetch failed: {err.strip()}"
                status = "failed"
                _report_update(current_version, target_version, target_hash, status, error_message)
                return {"success": False, "error": error_message}

            rc, _, err = _run(["git", "-C", app_dir, "checkout", target_hash])
            if rc != 0:
                error_message = f"git checkout failed: {err.strip()}"
                status = "failed"
                _report_update(current_version, target_version, target_hash, status, error_message)
                return {"success": False, "error": error_message}

            # docker compose up --build
            rc, _, err = _run(["docker", "compose", "-f", f"{app_dir}/docker-compose.yml", "up", "-d", "--build"], timeout=600)
            if rc != 0:
                error_message = f"docker compose up failed: {err.strip()}"
                status = "failed"
                # Rollback
                _run(["git", "-C", app_dir, "checkout", old_hash])
                _run(["docker", "compose", "-f", f"{app_dir}/docker-compose.yml", "up", "-d", "--build"], timeout=600)
                _report_update(current_version, target_version, target_hash, "rolled_back", error_message)
                return {"success": False, "error": error_message}

        else:
            # ─── Systemd mode ────────────────────────────────────────────
            # Backup frontend
            web_backup = f"{web_dir}.bak"
            if os.path.exists(web_dir):
                _sudo_run(["cp", "-r", web_dir, web_backup])

            # git fetch + checkout
            rc, _, err = _run(["git", "-C", app_dir, "fetch", "origin", "main"], timeout=120)
            if rc != 0:
                error_message = f"git fetch failed: {err.strip()}"
                status = "failed"
                _report_update(current_version, target_version, target_hash, status, error_message)
                return {"success": False, "error": error_message}

            rc, _, err = _run(["git", "-C", app_dir, "checkout", target_hash])
            if rc != 0:
                error_message = f"git checkout failed: {err.strip()}"
                status = "failed"
                _report_update(current_version, target_version, target_hash, status, error_message)
                return {"success": False, "error": error_message}

            # pip install
            venv_pip = os.path.join(app_dir, "backend", ".venv", "bin", "pip")
            req_file = os.path.join(app_dir, "backend", "requirements.txt")
            rc, _, err = _run([venv_pip, "install", "-r", req_file, "-q"], timeout=300)
            if rc != 0:
                error_message = f"pip install failed: {err.strip()}"
                status = "failed"
                # Rollback git
                _run(["git", "-C", app_dir, "checkout", old_hash])
                _report_update(current_version, target_version, target_hash, "rolled_back", error_message)
                return {"success": False, "error": error_message}

            # Download frontend artifact
            if frontend_url and frontend_url != "null":
                tmp_file = _download_frontend_artifact(frontend_url, frontend_checksum)
                if not tmp_file:
                    error_message = "Frontend artifact download or checksum verification failed"
                    status = "failed"
                    # Rollback
                    _run(["git", "-C", app_dir, "checkout", old_hash])
                    _run([venv_pip, "install", "-r", req_file, "-q"], timeout=300)
                    _report_update(current_version, target_version, target_hash, "rolled_back", error_message)
                    return {"success": False, "error": error_message}

                # Deploy frontend
                _sudo_run(["rm", "-rf", web_dir])
                _sudo_run(["mkdir", "-p", web_dir])
                rc, _, err = _sudo_run(["tar", "-xzf", tmp_file, "-C", web_dir, "--strip-components=1"])
                os.unlink(tmp_file)
                if rc != 0:
                    error_message = f"Frontend extraction failed: {err.strip()}"
                    status = "failed"
                    # Restore backup
                    _sudo_run(["rm", "-rf", web_dir])
                    _sudo_run(["mv", web_backup, web_dir])
                    _run(["git", "-C", app_dir, "checkout", old_hash])
                    _report_update(current_version, target_version, target_hash, "rolled_back", error_message)
                    return {"success": False, "error": error_message}

            # Restart service (delayed — so this API call can return first)
            # Use 'systemd-run' to schedule restart after 2 seconds
            rc, _, err = _sudo_run(["systemd-run", "--on-active=2s", "systemctl", "restart", "protech-nas"])
            if rc != 0:
                # Fallback: try direct restart (will kill ourselves but update is done)
                _sudo_run(["systemctl", "restart", "protech-nas"])

            # Cleanup backup
            if os.path.exists(web_backup):
                _sudo_run(["rm", "-rf", web_backup])

        # For systemd mode: we've done git checkout + pip install + frontend deploy
        # and scheduled a delayed restart. Report success and return.
        # Health check will be done by the OTA script separately if needed.
        if deploy_mode != "docker":
            # Update VERSION file
            version_file = os.path.join(app_dir, "VERSION")
            try:
                with open(version_file, "w") as f:
                    f.write(target_version + "\n")
            except OSError:
                pass

            status = "completed"
            _report_update(current_version, target_version, target_hash, status)

            current_hash = _get_current_git_hash()
            return {
                "success": True,
                "message": f"系統已從 {current_version}-{current_hash} 更新至 {target_version}-{target_hash}，服務即將重啟...",
                "from_version": current_version,
                "from_git_hash": current_hash,
                "to_version": target_version,
                "to_git_hash": target_hash,
                "status": "completed",
            }

        # Health check (Docker mode only — container restart doesn't kill us)
        import time as _time
        _time.sleep(5)
        rc, out, _ = _run(["curl", "-sf", "http://localhost:8000/api/health"], timeout=10)
        if rc != 0:
            error_message = "Health check failed after update"
            status = "failed"
            # Rollback
            if deploy_mode == "docker":
                _run(["git", "-C", app_dir, "checkout", old_hash])
                _run(["docker", "compose", "-f", f"{app_dir}/docker-compose.yml", "up", "-d", "--build"], timeout=600)
            else:
                _run(["git", "-C", app_dir, "checkout", old_hash])
                _run([venv_pip, "install", "-r", req_file, "-q"], timeout=300)
                if os.path.exists(web_backup):
                    _sudo_run(["rm", "-rf", web_dir])
                    _sudo_run(["mv", web_backup, web_dir])
                _sudo_run(["systemctl", "restart", "protech-nas"])
            _report_update(current_version, target_version, target_hash, "rolled_back", error_message)
            return {"success": False, "error": error_message}

        # Success — update VERSION file
        version_file = os.path.join(app_dir, "VERSION")
        try:
            with open(version_file, "w") as f:
                f.write(target_version + "\n")
        except OSError:
            pass

        status = "completed"
        _report_update(current_version, target_version, target_hash, status)

        return {
            "success": True,
            "message": f"System updated from {current_version} to {target_version}",
            "from_version": current_version,
            "to_version": target_version,
            "status": "completed",
        }

    except Exception as e:
        error_message = str(e)
        _report_update(current_version, target_version, target_hash, "failed", error_message)
        return {"success": False, "error": f"Update failed: {error_message}"}

    finally:
        # Remove lock
        try:
            os.unlink(lock_file)
        except OSError:
            pass


# ─── Cron Jobs ────────────────────────────────────────────────────────────────

def list_cron_jobs() -> dict:
    """List crontab entries for root.

    Returns:
        {"success": bool, "jobs": list[{"id": int, "schedule": str, "command": str}]}
    """
    rc, out, err = _run(["crontab", "-l"])
    if rc != 0:
        if "no crontab" in err.lower():
            return {"success": True, "jobs": []}
        return {"success": False, "error": err.strip()}

    jobs = []
    for i, line in enumerate(out.strip().split("\n")):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 5)
        if len(parts) >= 6:
            jobs.append({
                "id": i,
                "schedule": " ".join(parts[:5]),
                "command": parts[5],
            })

    return {"success": True, "jobs": jobs}


def add_cron_job(schedule: str, command: str) -> dict:
    """Add a cron job.

    Args:
        schedule: Cron expression (5 fields).
        command: Command to execute.

    Returns:
        {"success": bool, "message": str}
    """
    # Validate schedule
    parts = schedule.strip().split()
    if len(parts) != 5:
        return {"success": False, "error": f"Invalid cron schedule: {schedule}. Expected 5 fields."}

    if not command.strip():
        return {"success": False, "error": "command is required"}

    # Get existing crontab
    rc, existing, _ = _run(["crontab", "-l"])
    if rc != 0:
        existing = ""

    new_entry = f"{schedule} {command}\n"
    new_crontab = existing.rstrip("\n") + "\n" + new_entry

    # Write back
    import tempfile
    with tempfile.NamedTemporaryFile(mode="w", suffix=".cron", delete=False) as f:
        f.write(new_crontab)
        tmp_path = f.name

    rc, _, err = _run(["crontab", tmp_path])
    _os.unlink(tmp_path) if _os.path.exists(tmp_path) else None

    if rc != 0:
        return {"success": False, "error": f"crontab failed: {err.strip()}"}
    return {"success": True, "message": "Cron job added"}


def remove_cron_job(job_id: int) -> dict:
    """Remove a cron job by line index.

    Args:
        job_id: Line index (from list_cron_jobs).

    Returns:
        {"success": bool, "message": str}
    """
    rc, out, _ = _run(["crontab", "-l"])
    if rc != 0:
        return {"success": False, "error": "No crontab found"}

    lines = out.strip().split("\n")
    if job_id < 0 or job_id >= len(lines):
        return {"success": False, "error": f"Invalid job_id: {job_id}"}

    lines.pop(job_id)
    new_crontab = "\n".join(lines) + "\n"

    import tempfile
    with tempfile.NamedTemporaryFile(mode="w", suffix=".cron", delete=False) as f:
        f.write(new_crontab)
        tmp_path = f.name

    rc, _, err = _run(["crontab", tmp_path])
    _os.unlink(tmp_path) if _os.path.exists(tmp_path) else None

    if rc != 0:
        return {"success": False, "error": f"crontab failed: {err.strip()}"}
    return {"success": True, "message": "Cron job removed"}


# ─── Metrics History ──────────────────────────────────────────────────────────

import os as _os

METRICS_FILE = _os.path.join(_os.path.expanduser("~"), ".protech-nas/metrics.json")


def record_metrics() -> dict:
    """Record current system metrics (called periodically by scheduler).

    Returns:
        {"success": bool, "recorded_at": str}
    """
    _os.makedirs(_os.path.dirname(METRICS_FILE), exist_ok=True)

    entry = {
        "timestamp": datetime.now().isoformat(),
        "cpu_percent": psutil.cpu_percent(interval=0.5),
        "memory_percent": psutil.virtual_memory().percent,
    }

    # Try to get temperature
    try:
        temp_str = open("/sys/class/thermal/thermal_zone0/temp").read().strip()
        entry["temperature"] = round(int(temp_str) / 1000.0, 1)
    except (FileNotFoundError, ValueError):
        entry["temperature"] = None

    # Load existing
    try:
        with open(METRICS_FILE) as f:
            metrics = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        metrics = []

    metrics.append(entry)

    # Keep last 8640 entries (1 per 10s = 24h, or 1 per min = 6 days)
    metrics = metrics[-8640:]

    with open(METRICS_FILE, "w") as f:
        json.dump(metrics, f)

    return {"success": True, "recorded_at": entry["timestamp"]}


def get_metrics_history(hours: int = 24) -> dict:
    """Get historical metrics.

    Args:
        hours: Number of hours to look back (1-720).

    Returns:
        {"success": bool, "data": list[dict]}
    """
    hours = max(1, min(hours, 720))

    try:
        with open(METRICS_FILE) as f:
            metrics = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {"success": True, "data": []}

    # Filter by time
    cutoff = (datetime.now() - timedelta(hours=hours)).isoformat()
    filtered = [m for m in metrics if m.get("timestamp", "") >= cutoff]

    return {"success": True, "data": filtered}


# ─── Fan Control ──────────────────────────────────────────────────────────────

import glob as _glob


def get_fans() -> dict:
    """Get fan speeds and PWM status.

    Returns:
        {
            "success": bool,
            "fans": [{
                "id": int,
                "rpm": int,
                "pwm": int (0-255),
                "percent": int (0-100),
                "mode": str ("manual" | "auto" | "off"),
                "hwmon": str
            }]
        }
    """
    fans = []
    # Find all hwmon devices with fan inputs
    for fan_path in sorted(_glob.glob("/sys/class/hwmon/*/fan*_input")):
        try:
            hwmon_dir = fan_path.rsplit("/", 1)[0]
            fan_file = fan_path.rsplit("/", 1)[1]
            fan_num = fan_file.replace("fan", "").replace("_input", "")

            # Read RPM
            with open(fan_path) as f:
                rpm = int(f.read().strip())

            # Read PWM if available
            pwm_path = f"{hwmon_dir}/pwm{fan_num}"
            pwm_enable_path = f"{hwmon_dir}/pwm{fan_num}_enable"
            pwm = None
            mode = "unknown"
            if os.path.exists(pwm_path):
                with open(pwm_path) as f:
                    pwm = int(f.read().strip())
                if os.path.exists(pwm_enable_path):
                    with open(pwm_enable_path) as f:
                        enable_val = int(f.read().strip())
                        mode = {0: "off", 1: "manual", 2: "auto"}.get(enable_val, "unknown")

            # Read hwmon name
            name_path = f"{hwmon_dir}/name"
            hwmon_name = ""
            if os.path.exists(name_path):
                with open(name_path) as f:
                    hwmon_name = f.read().strip()

            fans.append({
                "id": int(fan_num),
                "rpm": rpm,
                "pwm": pwm,
                "percent": round(pwm / 255 * 100) if pwm is not None else None,
                "mode": mode,
                "hwmon": hwmon_name,
            })
        except (OSError, ValueError):
            continue

    return {"success": True, "fans": fans}


def set_fan_speed(fan_id: int, percent: int) -> dict:
    """Set fan speed manually (0-100%).

    Args:
        fan_id: Fan number (1, 2, 3...)
        percent: Speed percentage (0-100). 0 = minimum, 100 = full speed.

    Returns:
        {"success": bool, "message": str}
    """
    if percent < 0 or percent > 100:
        return {"success": False, "error": "percent must be 0-100"}

    # Find the correct hwmon path
    pwm_path = None
    enable_path = None
    for path in _glob.glob(f"/sys/class/hwmon/*/pwm{fan_id}"):
        pwm_path = path
        enable_path = f"{path}_enable"
        break

    if not pwm_path or not os.path.exists(pwm_path):
        return {"success": False, "error": f"Fan {fan_id} PWM control not found"}

    pwm_value = round(percent * 255 / 100)

    # Set to manual mode first
    rc, _, err = _sudo_run(["bash", "-c", f"echo 1 > {enable_path}"])
    if rc != 0:
        return {"success": False, "error": f"Failed to set manual mode: {err.strip()}"}

    # Set PWM value
    rc, _, err = _sudo_run(["bash", "-c", f"echo {pwm_value} > {pwm_path}"])
    if rc != 0:
        return {"success": False, "error": f"Failed to set PWM: {err.strip()}"}

    return {"success": True, "message": f"Fan {fan_id} set to {percent}% ({pwm_value}/255)"}


def set_fan_auto(fan_id: int) -> dict:
    """Set fan back to automatic (temperature-controlled) mode.

    Args:
        fan_id: Fan number (1, 2, 3...)

    Returns:
        {"success": bool, "message": str}
    """
    enable_path = None
    for path in _glob.glob(f"/sys/class/hwmon/*/pwm{fan_id}_enable"):
        enable_path = path
        break

    if not enable_path or not os.path.exists(enable_path):
        return {"success": False, "error": f"Fan {fan_id} PWM control not found"}

    rc, _, err = _sudo_run(["bash", "-c", f"echo 2 > {enable_path}"])
    if rc != 0:
        return {"success": False, "error": f"Failed to set auto mode: {err.strip()}"}

    return {"success": True, "message": f"Fan {fan_id} set to automatic mode"}
