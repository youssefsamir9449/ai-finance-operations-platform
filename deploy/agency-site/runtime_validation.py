#!/usr/bin/env python3
"""Read-only host and standalone Frappe Bench Redis validation."""
from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import shlex
import socket
import ssl
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import unquote, urlsplit


class RuntimeValidationError(RuntimeError):
    """A host or Bench runtime requirement was not satisfied."""


def _run(command: list[str]) -> str:
    try:
        result = subprocess.run(command, capture_output=True, text=True, check=False)
    except FileNotFoundError:
        raise RuntimeValidationError(f"Required platform detection tool is missing: {command[0]}") from None
    except OSError:
        raise RuntimeValidationError(f"Could not execute required tool: {command[0]}") from None
    if result.returncode:
        raise RuntimeValidationError(f"Required command failed: {command[0]}")
    return result.stdout.strip()


def check_host_platform(os_release_path: str | Path = "/etc/os-release",
                        command_runner: Callable[..., Any] | None = None) -> None:
    """Require Debian 13 (trixie), Linux, dpkg amd64 and x86_64."""
    path = Path(os_release_path)
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        raise RuntimeValidationError("OS metadata is missing or unreadable: /etc/os-release") from None
    values: dict[str, str] = {}
    for number, line in enumerate(lines, 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise RuntimeValidationError(f"Malformed /etc/os-release metadata at line {number}")
        key, raw = line.split("=", 1)
        if not re.fullmatch(r"[A-Z][A-Z0-9_]*", key) or key in values:
            raise RuntimeValidationError(f"Malformed /etc/os-release metadata at line {number}")
        try:
            parsed = shlex.split(raw, comments=False, posix=True)
        except ValueError:
            raise RuntimeValidationError(f"Malformed /etc/os-release metadata at line {number}") from None
        if len(parsed) > 1:
            raise RuntimeValidationError(f"Malformed /etc/os-release metadata at line {number}")
        values[key] = parsed[0] if parsed else ""
    if values.get("ID") != "debian":
        raise RuntimeValidationError("Unsupported operating system: ID must be debian")
    if values.get("VERSION_ID") != "13":
        raise RuntimeValidationError("Unsupported Debian release: VERSION_ID must be 13")
    if values.get("VERSION_CODENAME") != "trixie" and values.get("DEBIAN_CODENAME") != "trixie":
        raise RuntimeValidationError("Unsupported Debian codename: expected trixie")
    if any(values.get(key) not in (None, "", "trixie")
           for key in ("VERSION_CODENAME", "DEBIAN_CODENAME")):
        raise RuntimeValidationError("Conflicting Debian codename metadata; expected trixie")
    runner = command_runner or subprocess.run
    for command, expected, label in (
        (["uname", "-s"], "Linux", "operating-system kernel"),
        (["dpkg", "--print-architecture"], "amd64", "dpkg architecture"),
        (["uname", "-m"], "x86_64", "machine architecture"),
    ):
        try:
            result = runner(command, capture_output=True, text=True, check=False)
        except FileNotFoundError:
            raise RuntimeValidationError(f"Required platform detection tool is missing: {command[0]}") from None
        except OSError:
            raise RuntimeValidationError(f"Could not execute platform detection tool: {command[0]}") from None
        if result.returncode:
            raise RuntimeValidationError(f"Platform detection failed: {command[0]} returned an error")
        actual = result.stdout.strip()
        if actual != expected:
            raise RuntimeValidationError(f"Unsupported {label}: expected {expected}, found {actual or '<empty>'}")


@dataclass(frozen=True)
class Endpoint:
    scheme: str
    host: str
    port: int
    username: str | None
    password: str | None
    database: int

    @property
    def identity(self) -> tuple[Any, ...]:
        return (self.scheme, self.host, self.port, self.username, self.password, self.database)

    @property
    def address(self) -> str:
        return f"{self.host}:{self.port}"


def _endpoint(value: object, setting: str) -> Endpoint:
    if not isinstance(value, str) or not value.strip():
        raise RuntimeValidationError(f"Redis setting {setting} is missing or empty")
    try:
        parsed = urlsplit(value)
        scheme, host, port = parsed.scheme.lower(), parsed.hostname, parsed.port
        database = int(parsed.path.lstrip("/") or "0")
    except (ValueError, TypeError):
        raise RuntimeValidationError(f"Redis setting {setting} is malformed") from None
    if scheme not in ("redis", "rediss") or not host or not port:
        raise RuntimeValidationError(f"Redis setting {setting} must be a complete redis:// URL")
    if parsed.query or parsed.fragment or database != 0:
        raise RuntimeValidationError(f"Redis setting {setting} must use database 0 without URL options")
    try:
        local = host.lower() == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        local = False
    if not local:
        raise RuntimeValidationError(f"Redis setting {setting} must point to a local Bench Redis process")
    return Endpoint(scheme, host, port, unquote(parsed.username) if parsed.username else None,
                    unquote(parsed.password) if parsed.password is not None else None, database)


def _read_config(path: Path, label: str) -> dict[str, list[str]]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        raise RuntimeValidationError(f"Bench Redis config is missing or unreadable: {label}") from None
    result: dict[str, list[str]] = {}
    for line in lines:
        try:
            parts = shlex.split(line, comments=True, posix=True)
        except ValueError:
            raise RuntimeValidationError(f"Bench Redis config is malformed: {label}") from None
        if parts:
            result.setdefault(parts[0].lower(), []).append(" ".join(parts[1:]))
    return result


def _expect(config: dict[str, list[str]], key: str, expected: str, label: str) -> None:
    if config.get(key) != [expected]:
        raise RuntimeValidationError(f"Bench Redis {label} configuration is incorrect")


def _read_line(sock: Any) -> bytes:
    data = bytearray()
    while not data.endswith(b"\r\n"):
        chunk = sock.recv(1)
        if not chunk:
            raise RuntimeValidationError("Redis closed the connection during validation")
        data.extend(chunk)
        if len(data) > 1024 * 1024:
            raise RuntimeValidationError("Redis response exceeded the validation limit")
    return bytes(data[:-2])


def _read_exact(sock: Any, length: int) -> bytes:
    data = bytearray()
    while len(data) < length:
        chunk = sock.recv(length - len(data))
        if not chunk:
            raise RuntimeValidationError("Redis closed the connection during validation")
        data.extend(chunk)
    return bytes(data)


def _read_resp(sock: Any) -> Any:
    prefix = _read_exact(sock, 1)
    if prefix in (b"+", b"-"):
        value = _read_line(sock)
        if prefix == b"-":
            raise RuntimeValidationError("Redis rejected a validation command")
        return value.decode("utf-8", "replace")
    if prefix == b":":
        return int(_read_line(sock))
    if prefix == b"$":
        length = int(_read_line(sock))
        if length < 0:
            return None
        value = _read_exact(sock, length)
        _read_exact(sock, 2)
        return value.decode("utf-8", "replace")
    if prefix == b"*":
        count = int(_read_line(sock))
        return None if count < 0 else [_read_resp(sock) for _ in range(count)]
    raise RuntimeValidationError("Redis returned an unsupported protocol response")


def _command(sock: Any, *parts: str) -> Any:
    encoded = [part.encode("utf-8") for part in parts]
    request = b"*" + str(len(encoded)).encode() + b"\r\n"
    request += b"".join(b"$" + str(len(part)).encode() + b"\r\n" + part + b"\r\n"
                        for part in encoded)
    sock.sendall(request)
    return _read_resp(sock)


def _connect(endpoint: Endpoint, connector: Callable[..., Any]) -> Any:
    try:
        sock = connector((endpoint.host, endpoint.port), timeout=3)
        if endpoint.scheme == "rediss":
            context = ssl.create_default_context()
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            sock = context.wrap_socket(sock, server_hostname=endpoint.host)
        if endpoint.username is not None:
            _command(sock, "AUTH", endpoint.username, endpoint.password or "")
        elif endpoint.password is not None:
            _command(sock, "AUTH", endpoint.password)
        return sock
    except (OSError, ssl.SSLError, ValueError):
        raise RuntimeValidationError(f"Redis endpoint {endpoint.address} is unreachable or rejected the connection") from None


def _get(sock: Any, key: str) -> str:
    try:
        answer = _command(sock, "CONFIG", "GET", key)
    except RuntimeValidationError:
        raise RuntimeValidationError(f"Redis CONFIG GET {key} failed") from None
    if not isinstance(answer, list) or len(answer) != 2 or answer[0] != key:
        raise RuntimeValidationError(f"Redis CONFIG GET {key} returned an unexpected response")
    return "" if answer[1] is None else str(answer[1])


def _redis_binary_version(runner: Callable[..., Any], expected: str) -> None:
    try:
        result = runner(["redis-server", "--version"], capture_output=True, text=True, check=False)
    except FileNotFoundError:
        raise RuntimeValidationError("Required Redis runtime is missing: redis-server") from None
    except OSError:
        raise RuntimeValidationError("Could not execute redis-server --version") from None
    match = re.search(r"\bv=(\d+\.\d+\.\d+)\b", result.stdout or "") if result.returncode == 0 else None
    if not match or match.group(1) != expected:
        actual = match.group(1) if match else "unrecognized"
        raise RuntimeValidationError(f"Redis version mismatch: expected {expected}, found {actual}")


def validate_redis(bench_path: str | Path, expected_version: str, *,
                   environ: Mapping[str, str] | None = None,
                   command_runner: Callable[..., Any] | None = None,
                   connector: Callable[..., Any] | None = None,
                   site: str | None = None) -> None:
    """Check the Bench's effective endpoints, live instances, and persistence read-only."""
    bench = Path(bench_path).resolve()
    env = os.environ if environ is None else environ
    runner = command_runner or subprocess.run
    connect = connector or socket.create_connection
    _redis_binary_version(runner, expected_version)

    common_path = bench / "sites" / "common_site_config.json"
    try:
        common = json.loads(common_path.read_text(encoding="utf-8"))
        if not isinstance(common, dict):
            raise ValueError
        if site:
            site_path = bench / "sites" / site / "site_config.json"
            override = json.loads(site_path.read_text(encoding="utf-8"))
            if not isinstance(override, dict):
                raise ValueError
            common.update(override)
    except (OSError, UnicodeError, ValueError, json.JSONDecodeError):
        raise RuntimeValidationError("Bench Redis common or Agency Site configuration is missing or invalid") from None

    required = ("redis_cache", "redis_queue", "redis_socketio")
    missing = [key for key in required if not isinstance(common.get(key), str) or not common[key].strip()]
    if missing:
        raise RuntimeValidationError(f"Bench Redis configuration is missing: {', '.join(missing)}")
    configured = {
        "redis_cache": env.get("FRAPPE_REDIS_CACHE", common["redis_cache"]),
        "redis_queue": env.get("FRAPPE_REDIS_QUEUE", common["redis_queue"]),
        "redis_socketio": common["redis_socketio"],
    }
    endpoints = {name: _endpoint(url, name) for name, url in configured.items()}
    if endpoints["redis_socketio"].identity != endpoints["redis_cache"].identity:
        raise RuntimeValidationError("Redis topology mismatch: redis_socketio must use the redis_cache endpoint")
    if endpoints["redis_queue"].address == endpoints["redis_cache"].address:
        raise RuntimeValidationError("Redis topology mismatch: redis_queue must be a separate Redis process")

    config_dir = bench / "config"
    cache = _read_config(config_dir / "redis_cache.conf", "redis_cache")
    queue = _read_config(config_dir / "redis_queue.conf", "redis_queue")
    _expect(cache, "bind", "127.0.0.1", "cache bind")
    _expect(cache, "port", str(endpoints["redis_cache"].port), "cache port")
    _expect(cache, "appendonly", "no", "cache AOF")
    _expect(cache, "save", "", "cache RDB")
    _expect(cache, "maxmemory-policy", "allkeys-lru", "cache eviction policy")
    _expect(queue, "bind", "127.0.0.1", "queue bind")
    _expect(queue, "port", str(endpoints["redis_queue"].port), "queue port")
    _expect(queue, "dbfilename", "redis_queue.rdb", "queue RDB filename")
    _expect(queue, "dir", str((config_dir / "pids").resolve()), "queue RDB directory")
    if any(not item.strip() for item in queue.get("save", [])):
        raise RuntimeValidationError("Bench Redis queue config disables RDB snapshots")
    if queue.get("appendonly", ["no"]) != ["no"]:
        raise RuntimeValidationError("Bench Redis queue config must use RDB persistence, not AOF")
    if not (config_dir / "pids").is_dir():
        raise RuntimeValidationError("Bench Redis persistence directory is missing: config/pids")

    try:
        procfile = (bench / "Procfile").read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        raise RuntimeValidationError("Bench Procfile is missing or unreadable") from None
    entries = [line.strip() for line in procfile]
    for name, command in (
        ("redis_cache", "redis_cache: redis-server config/redis_cache.conf"),
        ("redis_queue", "redis_queue: redis-server config/redis_queue.conf"),
    ):
        if command not in entries:
            raise RuntimeValidationError(f"Bench Procfile is missing the {name} process")
    if any(line.startswith("redis_socketio:") for line in entries):
        raise RuntimeValidationError("Bench Procfile must not define a third redis_socketio process")

    sockets: dict[str, Any] = {}
    try:
        for name in required:
            current = _connect(endpoints[name], connect)
            sockets[name] = current
            if _command(current, "PING") != "PONG":
                raise RuntimeValidationError(f"Redis health check failed for {name} at {endpoints[name].address}")

        for name in ("redis_cache", "redis_queue"):
            info = _command(sockets[name], "INFO", "SERVER")
            match = re.search(r"(?m)^redis_version:(\d+\.\d+\.\d+)\s*$", str(info))
            if not match or match.group(1) != expected_version:
                actual = match.group(1) if match else "unrecognized"
                raise RuntimeValidationError(f"Redis {name} runtime version mismatch: expected {expected_version}, found {actual}")

        live_cache = sockets["redis_cache"]
        if _get(live_cache, "appendonly").lower() != "no":
            raise RuntimeValidationError("Redis cache runtime must have AOF disabled")
        if _get(live_cache, "save").strip():
            raise RuntimeValidationError("Redis cache runtime must have RDB snapshots disabled")
        if _get(live_cache, "maxmemory-policy") != "allkeys-lru":
            raise RuntimeValidationError("Redis cache runtime eviction policy must be allkeys-lru")

        live_queue = sockets["redis_queue"]
        if _get(live_queue, "appendonly").lower() != "no":
            raise RuntimeValidationError("Redis queue runtime must use RDB persistence with AOF disabled")
        save = _get(live_queue, "save").split()
        if not save or len(save) % 2 or any(not p.isdigit() or int(p) <= 0 for p in save):
            raise RuntimeValidationError("Redis queue runtime has no valid RDB snapshot policy")
        if str(Path(_get(live_queue, "dir")).resolve()) != str((config_dir / "pids").resolve()):
            raise RuntimeValidationError("Redis queue runtime RDB directory does not match Bench config/pids")
        if _get(live_queue, "dbfilename") != "redis_queue.rdb":
            raise RuntimeValidationError("Redis queue runtime RDB filename must be redis_queue.rdb")
    finally:
        for sock in sockets.values():
            try:
                sock.close()
            except OSError:
                pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    platform = sub.add_parser("platform")
    platform.add_argument("--os-release", default="/etc/os-release", help=argparse.SUPPRESS)
    redis = sub.add_parser("redis")
    redis.add_argument("--bench-path", required=True)
    redis.add_argument("--expected-version", required=True)
    redis.add_argument("--site")
    args = parser.parse_args(argv)
    try:
        if args.command == "platform":
            check_host_platform(args.os_release)
            print("PASS host platform: Debian 13 (trixie), Linux x86_64 / dpkg amd64")
        else:
            validate_redis(args.bench_path, args.expected_version, site=args.site)
            print("PASS Redis runtime: cache, queue and Socket.IO endpoints are healthy; queue RDB persistence verified")
    except RuntimeValidationError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
