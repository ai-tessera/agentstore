"""AgentStore service daemon management (start/stop/restart/status/logs)

State directory: ~/.agentstore/ (agentstore.pid + agentstore.log)
"""

import json
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx

DEFAULT_PORT = 8080
READY_TIMEOUT = 60


def _state_dir() -> Path:
    """~/.agentstore (evaluated at call time, supports test HOME replacement)"""
    return Path.home() / ".agentstore"


def _pid_file() -> Path:
    return _state_dir() / "agentstore.pid"


def _log_file() -> Path:
    return _state_dir() / "agentstore.log"


def _port_file() -> Path:
    return _state_dir() / "agentstore.port"


# Public interface (used by main.py / setup.py / doctor.py): all functions to support test HOME replacement
def state_dir() -> Path:
    return _state_dir()


def pid_file() -> Path:
    return _pid_file()


def log_file() -> Path:
    return _log_file()


def port_file() -> Path:
    return _port_file()


def read_port() -> int | None:
    """Read last used port (agentstore.port), return None if missing"""
    try:
        return int(_port_file().read_text().strip())
    except (FileNotFoundError, ValueError):
        return None


def default_port() -> int:
    """Default port: agentstore.port (last used) > 8080"""
    return read_port() or DEFAULT_PORT


def port_available(port: int, host: str = "127.0.0.1") -> bool:
    """True when ``host:port`` can be bound right now."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((host, port))
        return True
    except OSError:
        return False


def find_available_port(start: int = DEFAULT_PORT, span: int = 100) -> int:
    """First free port in ``start..start+span``; OS-assigned fallback when all are taken."""
    for port in range(start, start + span):
        if port_available(port):
            return port
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def select_port(
    value: str | int | None,
    *,
    existing: int | None = None,
    existing_active: bool = False,
) -> int:
    """Resolve an explicit/auto/unspecified service port with availability checks."""
    if isinstance(value, str) and value.strip().lower() == "auto":
        if existing is not None and (existing_active or port_available(existing)):
            return existing
        preferred = read_port()
        if preferred and port_available(preferred):
            return preferred
        return find_available_port()
    if value not in (None, ""):
        try:
            port = int(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"invalid port {value!r}; use a number or 'auto'") from exc
        if port < 1 or port > 65535:
            raise ValueError(f"port {port} is outside 1..65535")
        if not port_available(port) and not (existing == port and existing_active):
            raise ValueError(f"port {port} is already in use; use --port auto or another port")
        return port
    if existing is not None and (existing_active or port_available(existing)):
        return existing
    preferred = read_port()
    if preferred and preferred != existing and port_available(preferred):
        return preferred
    return find_available_port(DEFAULT_PORT)


def _repo_root_if_dev() -> Path | None:
    """Dev repo root (only considered dev mode if api_server.py exists; returns None for wheel install)"""
    root = Path(__file__).resolve().parent.parent
    return root if (root / "api_server.py").exists() else None


def _parse_exports_file(path: Path) -> dict[str, str]:
    """Parse exports file (export KEY="VALUE" lines) into environment variable dict"""
    env = {}
    if not path.exists():
        return env
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line.startswith("export "):
            continue
        kv = line[len("export ") :]
        if "=" not in kv:
            continue
        k, v = kv.split("=", 1)
        env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def _credentials_from_config(config_path: Path) -> dict[str, str]:
    """Extract credentials from config.yaml literals (plan A: config as unified entry point)

    Reads storage.s3 (endpoint_url/region/access_key/secret_key) and
    llm.config (openai_base_url/api_key), env section switches, maps to standard env var names.
    """
    env = {}
    if not config_path.exists():
        return env
    try:
        import yaml

        cfg = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    except Exception:
        return env
    s3 = (cfg.get("storage") or {}).get("s3") or {}
    mapping = {
        "endpoint_url": "S3_ENDPOINT",
        "region": "VECTOR_REGION",
        "access_key": "VECTOR_ACCESS_KEY",
        "secret_key": "VECTOR_SECRET_KEY",
    }
    for src, dst in mapping.items():
        v = s3.get(src)
        if v and isinstance(v, str) and not v.startswith("${"):
            env[dst] = v
    llm_cfg = (cfg.get("llm") or {}).get("config") or {}
    for src, dst in {"openai_base_url": "AIGATEWAY_BASE_URL", "api_key": "AIGATEWAY_API_KEY"}.items():
        v = llm_cfg.get(src)
        if v and isinstance(v, str) and not v.startswith("${"):
            env[dst] = v
    for k, v in (cfg.get("env") or {}).items():
        if v and isinstance(v, (str, int, float, bool)) and not str(v).startswith("${"):
            env[k] = str(v)
    return env


def load_exports(exports_path: str | None) -> dict[str, str]:
    """Credential resolution chain (plan A): --exports specified > ~/.agentstore/exports > ~/.agentstore/config.yaml
    literals > project root exports

    Existing users' exports file takes priority over config.yaml literals (seamless migration);
    new users only need to maintain config.yaml as a single file.
    """
    if exports_path:
        return _parse_exports_file(Path(exports_path))

    user_exports = _state_dir() / "exports"
    if user_exports.exists():
        return _parse_exports_file(user_exports)

    cfg_env = _credentials_from_config(_state_dir() / "config.yaml")
    if cfg_env:
        return cfg_env

    repo = _repo_root_if_dev()
    if repo and (repo / "exports").exists():
        return _parse_exports_file(repo / "exports")
    return {}


def _pid_by_port(port: int) -> int | None:
    """Reverse-lookup pid of process listening on port (orphan fallback management): lsof preferred (Linux/mac), ss fallback"""
    # lsof -nP -iTCP:<port> -sTCP:LISTEN -t outputs pure pid on both platforms
    try:
        out = subprocess.run(
            ["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"],
            capture_output=True,
            text=True,
            timeout=5,
        ).stdout.strip()
        if out:
            return int(out.splitlines()[0])
    except Exception:
        pass
    # ss (Linux iproute2; macOS lacks this command)
    try:
        out = subprocess.run(["ss", "-tlnp"], capture_output=True, text=True, timeout=5).stdout
        import re

        for line in out.splitlines():
            if f":{port} " in line or line.rstrip().endswith(f":{port}"):
                m = re.search(r"pid=(\d+)", line)
                if m:
                    return int(m.group(1))
    except Exception:
        pass
    return None


def read_pid() -> int | None:
    try:
        pid = int(_pid_file().read_text().strip())
    except (FileNotFoundError, ValueError):
        return None
    try:
        os.kill(pid, 0)
        return pid
    except OSError:
        return None


def is_ready(port: int, timeout: float = 2.0) -> bool:
    try:
        resp = httpx.get(f"http://127.0.0.1:{port}/health", timeout=timeout)
        return resp.status_code == 200
    except httpx.HTTPError:
        return False


def is_agentstore_ready(port: int, timeout: float = 2.0) -> bool:
    """Readiness check that also verifies the /health identity is AgentStore."""
    try:
        resp = httpx.get(f"http://127.0.0.1:{port}/health", timeout=timeout)
        return resp.status_code == 200 and (resp.json() or {}).get("service") == "agentstore"
    except (httpx.HTTPError, ValueError):
        return False


def wait_agentstore_ready(port: int, timeout: float = 60.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if is_agentstore_ready(port):
            return True
        time.sleep(1)
    return False


def start(exports: str | None, config: str | None, port: int) -> int:
    """Start service (setsid to detach from process group), return PID. Returns existing PID if already running."""
    existing = read_pid()
    if existing:
        if is_ready(port):
            _port_file().write_text(str(port))
            return existing
        raise RuntimeError(
            f"Service is already running (pid={existing}), but port {port} is unresponsive — please agentstore stop first then try again, or check its actual port"
        )

    _state_dir().mkdir(exist_ok=True)
    env = dict(os.environ)
    env.update(load_exports(exports))
    if config:
        env["AGENTSTORE_CONFIG"] = config
    env["AGENTSTORE_PORT"] = str(port)

    log = open(_log_file(), "a")
    # cwd uses user's current directory: api_server imported from installed package (wheel scenario),
    # dev mode imported from repo root; uvicorn in serve depends on sys.path not cwd
    cwd = _repo_root_if_dev() or Path.cwd()
    proc = subprocess.Popen(
        [sys.executable, "-m", "agentstore_cli.main", "serve"],
        cwd=cwd,
        env=env,
        stdout=log,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        _pid_file().write_text(str(proc.pid))
    except OSError as e:
        # Disk full scenarios: process started but pid file cannot be written — explicit warning instead of silent
        # failure
        # (status/stop management will be inaccurate; status port fallback can identify but stop needs --port reverse
        # lookup)
        print(
            f"⚠️ pid file write failed ({e}) — service started but management state inaccurate, recommend restart after resolving"
        )
    _port_file().write_text(str(port))

    deadline = time.time() + READY_TIMEOUT
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"Service start failed (exit={proc.returncode}), log: {_log_file()}")
        if is_ready(port):
            _heal_mcp_url(port)
            return proc.pid
        time.sleep(1)
    raise RuntimeError(f"Service not ready within {READY_TIMEOUT}s, log: {_log_file()}")


def stop(port: int | None = None) -> int | None:
    """Stop service, return stopped PID

    Management priority: pid file > systemd unit running then refuse and guide > port reverse-lookup fallback (orphan
    process)
    """
    pid = read_pid()
    if pid:
        os.kill(pid, signal.SIGTERM)
        for _ in range(10):
            try:
                os.kill(pid, 0)
                time.sleep(0.5)
            except OSError:
                break
        else:
            os.kill(pid, signal.SIGKILL)
        _pid_file().unlink(missing_ok=True)
        return pid
    # pid file invalid: systemd-managed instances are not ours to stop
    try:
        r = subprocess.run(
            ["systemctl", "--user", "is-active", "agentstore"], capture_output=True, text=True, timeout=5
        )
        if r.stdout.strip() == "active":
            print("Service is managed by systemd — please use systemctl --user stop agentstore")
            return None
    except Exception:
        pass
    # launchd-managed instances (macOS): KeepAlive would respawn a killed process — refuse and guide
    # (label mirrors service.LAUNCHD_LABEL; hardcoded here to keep the import direction one-way)
    if sys.platform == "darwin":
        try:
            r = subprocess.run(
                ["launchctl", "print", f"gui/{os.getuid()}/com.agentstore.server"],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if r.returncode == 0:
                print(
                    "Service is managed by launchd — please use "
                    "launchctl bootout gui/$(id -u)/com.agentstore.server (or agentstore service uninstall)"
                )
                return None
        except Exception:
            pass
    # Orphan fallback: port reverse-lookup (e.g. disk full scenario where pid file couldn't be written)
    if port and is_ready(port):
        pid = _pid_by_port(port)
        if pid:
            os.kill(pid, signal.SIGTERM)
            print(f"Orphan process stopped via port reverse-lookup (pid={pid})")
            return pid
    _pid_file().unlink(missing_ok=True)
    return None


def status(port: int) -> dict:
    """Service status: pid + health (port fallback when pid file invalid — systemd/external startup scenarios)"""
    pid = read_pid()
    healthy = is_ready(port)
    managed_by = "daemon" if pid else ("other" if healthy else None)
    return {
        "running": bool(pid) or healthy,
        "pid": pid,
        "healthy": healthy,
        "managed_by": managed_by,
        "port": port,
        "log": str(_log_file()),
    }


def _heal_mcp_url(port: int):
    """Post-startup self-heal MCP URL port drift: when opencode.json mcp.agentstore.url port doesn't match actual port, rewrite it (backup discipline same as setup)"""
    try:
        from agentstore_cli.commands.setup import _backup, _find_opencode_config

        cfg_path = _find_opencode_config(Path.cwd(), None)
        if not cfg_path or not cfg_path.exists():
            return
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        mcp = (cfg.get("mcp") or {}).get("agentstore")
        if not mcp or not isinstance(mcp, dict):
            return
        url = mcp.get("url", "")
        import re

        m = re.match(r"^(https?://[^/]+:\d+)(/mcp/?)$", url)
        if not m:
            return
        want = f"http://127.0.0.1:{port}/mcp/"
        if url == want:
            return
        _backup(cfg_path)
        mcp["url"] = want
        cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"🔧 MCP URL port drift self-healed: {url} → {want} (opencode.json backed up)")
    except Exception:
        pass  # Self-heal failure does not block startup


def tail_logs(lines: int, follow: bool = False):
    """Output log tail (continuous follow when follow=True)"""
    if not _log_file().exists():
        raise FileNotFoundError(f"Log not found: {_log_file()} (service never started?)")
    with open(_log_file()) as f:
        content = f.readlines()
    for line in content[-lines:]:
        print(line, end="")
    if follow:
        with open(_log_file()) as f:
            f.seek(0, 2)
            try:
                while True:
                    line = f.readline()
                    if line:
                        print(line, end="", flush=True)
                    else:
                        time.sleep(0.5)
            except KeyboardInterrupt:
                pass
