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


# The Redis runtime the Agency host runs is declared once, in the environment lock, and this
# validator enforces that declaration. Keeping a second copy of the topology here is what let the
# lock and the checks drift apart, so every expectation below is read from the lock and a lock that
# is missing, malformed or unsupported fails closed.
DEFAULT_ENVIRONMENT_LOCK = Path(__file__).resolve().with_name("environment.lock.json")


@dataclass(frozen=True)
class RedisProcess:
    """One Redis process the lock expects Bench to run."""

    name: str
    config_path: str
    endpoint_setting: str
    procfile_process: str
    bind: str
    aof_enabled: bool
    rdb_enabled: bool
    rdb_filename: str
    rdb_dir: str
    eviction_policy: str | None
    separate_process: bool


@dataclass(frozen=True)
class RedisContract:
    """The standalone Bench Redis contract recorded in the environment lock."""

    version: str
    processes: tuple[RedisProcess, ...]
    socketio_setting: str
    socketio_shares: str

    def process(self, name: str) -> RedisProcess:
        for process in self.processes:
            if process.name == name:
                return process
        raise RuntimeValidationError(f"Agency environment lock has no {name} Redis process")


def _lock_text(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise RuntimeValidationError(f"Agency environment lock is malformed: {label} must be a non-empty string")
    return value


def _lock_flag(value: object, label: str) -> bool:
    if not isinstance(value, bool):
        raise RuntimeValidationError(f"Agency environment lock is malformed: {label} must be true or false")
    return value


def _lock_object(value: object, label: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise RuntimeValidationError(f"Agency environment lock is malformed: {label} must be an object")
    return value


def load_redis_contract(path: str | Path | None = None) -> RedisContract:
    """Read and check the standalone Bench Redis contract from the Agency environment lock."""
    lock_path = Path(path) if path is not None else DEFAULT_ENVIRONMENT_LOCK
    try:
        document = json.loads(lock_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError):
        raise RuntimeValidationError(
            f"Agency environment lock is missing or unreadable: {lock_path.name}") from None
    except json.JSONDecodeError:
        raise RuntimeValidationError(f"Agency environment lock is malformed: {lock_path.name}") from None
    if not isinstance(document, dict):
        raise RuntimeValidationError(f"Agency environment lock is malformed: {lock_path.name}")
    cache = _lock_object(_lock_object(document.get("services"), "services").get("cache"), "services.cache")
    if _lock_text(cache.get("engine"), "services.cache.engine").lower() != "redis":
        raise RuntimeValidationError("Agency environment lock does not describe a Redis cache runtime")
    version = _lock_text(cache.get("version"), "services.cache.version")
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise RuntimeValidationError(f"Agency environment lock pins an unsupported Redis version: {version}")
    deployment = _lock_object(cache.get("deployment"), "services.cache.deployment")
    processes_document = _lock_object(cache.get("processes"), "services.cache.processes")
    declared = deployment.get("redis_processes")
    if declared != 2 or len([name for name in processes_document if name != "socketio"]) != 2:
        raise RuntimeValidationError("Agency environment lock must declare exactly two Redis processes")

    processes: list[RedisProcess] = []
    for name in ("cache", "queue"):
        entry = _lock_object(processes_document.get(name), f"services.cache.processes.{name}")
        eviction = entry.get("eviction_policy")
        if eviction is not None and not isinstance(eviction, str):
            raise RuntimeValidationError(
                f"Agency environment lock is malformed: services.cache.processes.{name}.eviction_policy")
        processes.append(RedisProcess(
            name=name,
            config_path=_lock_text(entry.get("bench_config"), f"services.cache.processes.{name}.bench_config"),
            endpoint_setting=_lock_text(entry.get("endpoint_setting"),
                                        f"services.cache.processes.{name}.endpoint_setting"),
            procfile_process=_lock_text(entry.get("procfile_process"),
                                        f"services.cache.processes.{name}.procfile_process"),
            bind=_lock_text(entry.get("bind"), f"services.cache.processes.{name}.bind"),
            aof_enabled=_lock_flag(entry.get("aof_enabled"), f"services.cache.processes.{name}.aof_enabled"),
            rdb_enabled=_lock_flag(entry.get("rdb_enabled"), f"services.cache.processes.{name}.rdb_enabled"),
            rdb_filename=_lock_text(entry.get("rdb_filename"), f"services.cache.processes.{name}.rdb_filename"),
            rdb_dir=_lock_text(entry.get("rdb_dir"), f"services.cache.processes.{name}.rdb_dir"),
            eviction_policy=eviction,
            separate_process=_lock_flag(entry.get("separate_process"),
                                        f"services.cache.processes.{name}.separate_process"),
        ))

    socketio = _lock_object(processes_document.get("socketio"), "services.cache.processes.socketio")
    shares = _lock_text(socketio.get("shares"), "services.cache.processes.socketio.shares")
    if shares != "cache":
        raise RuntimeValidationError("Agency environment lock does not put Socket.IO on the Redis cache endpoint")
    return RedisContract(
        version=version,
        processes=tuple(processes),
        socketio_setting=_lock_text(socketio.get("endpoint_setting"),
                                    "services.cache.processes.socketio.endpoint_setting"),
        socketio_shares=shares,
    )


def validate_redis(bench_path: str | Path, expected_version: str, *,
                   contract: RedisContract | None = None,
                   environ: Mapping[str, str] | None = None,
                   command_runner: Callable[..., Any] | None = None,
                   connector: Callable[..., Any] | None = None,
                   site: str | None = None) -> None:
    """Check the Bench's effective endpoints, live instances, and persistence read-only."""
    bench = Path(bench_path).resolve()
    env = os.environ if environ is None else environ
    runner = command_runner or subprocess.run
    connect = connector or socket.create_connection
    resolved = contract if contract is not None else load_redis_contract()
    if expected_version != resolved.version:
        raise RuntimeValidationError(
            f"Redis version disagreement: the environment lock pins {resolved.version}, "
            f"validation was asked for {expected_version}")
    cache_process = resolved.process("cache")
    queue_process = resolved.process("queue")
    if not queue_process.separate_process:
        raise RuntimeValidationError("Agency environment lock must declare redis_queue as a separate Redis process")
    _redis_binary_version(runner, resolved.version)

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

    required = [process.endpoint_setting for process in resolved.processes] + [resolved.socketio_setting]
    missing = [key for key in required if not isinstance(common.get(key), str) or not common[key].strip()]
    if missing:
        raise RuntimeValidationError(f"Bench Redis configuration is missing: {', '.join(missing)}")
    configured = {
        process.endpoint_setting: env.get(f"FRAPPE_{process.endpoint_setting.upper()}", common[process.endpoint_setting])
        for process in resolved.processes
    }
    configured[resolved.socketio_setting] = common[resolved.socketio_setting]
    endpoints = {name: _endpoint(url, name) for name, url in configured.items()}
    if endpoints[resolved.socketio_setting].identity != endpoints[cache_process.endpoint_setting].identity:
        raise RuntimeValidationError("Redis topology mismatch: redis_socketio must use the redis_cache endpoint")
    if endpoints[queue_process.endpoint_setting].address == endpoints[cache_process.endpoint_setting].address:
        raise RuntimeValidationError("Redis topology mismatch: redis_queue must be a separate Redis process")

    configs = {process.name: _read_config(bench / process.config_path, process.name)
               for process in resolved.processes}
    for process in resolved.processes:
        config = configs[process.name]
        _expect(config, "bind", process.bind, f"{process.name} bind")
        _expect(config, "port", str(endpoints[process.endpoint_setting].port), f"{process.name} port")
        if process.aof_enabled:
            _expect(config, "appendonly", "yes", f"{process.name} AOF")
        elif config.get("appendonly", ["no"]) != ["no"]:
            raise RuntimeValidationError(f"Bench Redis {process.name} config must not enable AOF")
        _expect(config, "dbfilename", process.rdb_filename, f"{process.name} RDB filename")
        if process.rdb_enabled:
            if any(not item.strip() for item in config.get("save", [])):
                raise RuntimeValidationError(f"Bench Redis {process.name} config disables RDB snapshots")
            _expect(config, "dir", str((bench / process.rdb_dir).resolve()), f"{process.name} RDB directory")
        else:
            _expect(config, "save", "", f"{process.name} RDB")
        if process.eviction_policy is not None:
            _expect(config, "maxmemory-policy", process.eviction_policy, f"{process.name} eviction policy")
    if not (bench / queue_process.rdb_dir).is_dir():
        raise RuntimeValidationError(f"Bench Redis persistence directory is missing: {queue_process.rdb_dir}")

    try:
        procfile = (bench / "Procfile").read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        raise RuntimeValidationError("Bench Procfile is missing or unreadable") from None
    entries = [line.strip() for line in procfile]
    for process in resolved.processes:
        command = f"{process.procfile_process}: redis-server {process.config_path}"
        if command not in entries:
            raise RuntimeValidationError(f"Bench Procfile is missing the {process.procfile_process} process")
    if any(line.startswith(f"{resolved.socketio_setting}:") for line in entries):
        raise RuntimeValidationError("Bench Procfile must not define a third redis_socketio process")

    sockets: dict[str, Any] = {}
    try:
        for name in required:
            current = _connect(endpoints[name], connect)
            sockets[name] = current
            if _command(current, "PING") != "PONG":
                raise RuntimeValidationError(f"Redis health check failed for {name} at {endpoints[name].address}")

        for process in resolved.processes:
            live = sockets[process.endpoint_setting]
            info = _command(live, "INFO", "SERVER")
            match = re.search(r"(?m)^redis_version:(\d+\.\d+\.\d+)\s*$", str(info))
            if not match or match.group(1) != resolved.version:
                actual = match.group(1) if match else "unrecognized"
                raise RuntimeValidationError(
                    f"Redis {process.name} runtime version mismatch: expected {resolved.version}, found {actual}")
            if _get(live, "appendonly").lower() != ("yes" if process.aof_enabled else "no"):
                raise RuntimeValidationError(f"Redis {process.name} runtime must have AOF "
                                             f"{'enabled' if process.aof_enabled else 'disabled'}")
            save = _get(live, "save").split()
            if process.rdb_enabled:
                if not save or len(save) % 2 or any(not part.isdigit() or int(part) <= 0 for part in save):
                    raise RuntimeValidationError(
                        f"Redis {process.name} runtime has no valid RDB snapshot policy")
                if str(Path(_get(live, "dir")).resolve()) != str((bench / process.rdb_dir).resolve()):
                    raise RuntimeValidationError(
                        f"Redis {process.name} runtime RDB directory does not match Bench {process.rdb_dir}")
                if _get(live, "dbfilename") != process.rdb_filename:
                    raise RuntimeValidationError(
                        f"Redis {process.name} runtime RDB filename must be {process.rdb_filename}")
            elif save:
                raise RuntimeValidationError(f"Redis {process.name} runtime must have RDB snapshots disabled")
            if process.eviction_policy is not None and _get(live, "maxmemory-policy") != process.eviction_policy:
                raise RuntimeValidationError(
                    f"Redis {process.name} runtime eviction policy must be {process.eviction_policy}")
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
    redis.add_argument("--environment-lock", default=None,
                       help="Agency environment lock; defaults to the one beside this validator")
    redis.add_argument("--site")
    args = parser.parse_args(argv)
    try:
        if args.command == "platform":
            check_host_platform(args.os_release)
            print("PASS host platform: Debian 13 (trixie), Linux x86_64 / dpkg amd64")
        else:
            validate_redis(args.bench_path, args.expected_version,
                           contract=load_redis_contract(args.environment_lock), site=args.site)
            print("PASS Redis runtime: cache, queue and Socket.IO endpoints are healthy; queue RDB persistence verified")
    except RuntimeValidationError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
