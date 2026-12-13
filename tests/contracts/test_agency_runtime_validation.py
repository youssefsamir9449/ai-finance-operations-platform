from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "deploy" / "agency-site"))
import runtime_validation as runtime  # noqa: E402

OS_OK = "ID=debian\nVERSION_ID=13\nVERSION_CODENAME=trixie\n"


def arch_runner(arch: str = "amd64", machine: str = "x86_64"):
    def run(command: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        output = {"uname -s": "Linux", "dpkg --print-architecture": arch,
                  "uname -m": machine}[" ".join(command)]
        return subprocess.CompletedProcess(command, 0, output, "")
    return run


def test_debian_13_amd64_is_supported(tmp_path: Path) -> None:
    file = tmp_path / "os-release"
    file.write_text(OS_OK)
    runtime.check_host_platform(file, arch_runner())


@pytest.mark.parametrize("metadata,arch,machine,reason", [
    (OS_OK.replace("VERSION_ID=13", "VERSION_ID=12").replace("trixie", "bookworm"),
     "amd64", "x86_64", "VERSION_ID"),
    (OS_OK.replace("ID=debian", "ID=ubuntu").replace("trixie", "noble"),
     "amd64", "x86_64", "ID must be debian"),
    (OS_OK, "arm64", "aarch64", "dpkg architecture"),
    (OS_OK, "amd64", "aarch64", "machine architecture"),
    (OS_OK.replace("VERSION_CODENAME=trixie", "VERSION_CODENAME=bookworm"),
     "amd64", "x86_64", "codename"),
])
def test_rejects_wrong_os_or_architecture(tmp_path: Path, metadata: str,
                                           arch: str, machine: str, reason: str) -> None:
    file = tmp_path / "os-release"
    file.write_text(metadata)
    with pytest.raises(runtime.RuntimeValidationError, match=reason):
        runtime.check_host_platform(file, arch_runner(arch, machine))


def test_missing_and_malformed_os_metadata_fail_closed(tmp_path: Path) -> None:
    with pytest.raises(runtime.RuntimeValidationError, match="missing or unreadable"):
        runtime.check_host_platform(tmp_path / "missing", arch_runner())
    file = tmp_path / "os-release"
    file.write_text('ID="debian\nVERSION_ID=13\n')
    with pytest.raises(runtime.RuntimeValidationError, match="Malformed"):
        runtime.check_host_platform(file, arch_runner())
    file.write_text("ID=debian\nVERSION_ID=13\n")
    with pytest.raises(runtime.RuntimeValidationError, match="codename"):
        runtime.check_host_platform(file, arch_runner())


@pytest.mark.parametrize("missing", ["uname", "dpkg"])
def test_missing_platform_tools_are_rejected(tmp_path: Path, missing: str) -> None:
    file = tmp_path / "os-release"
    file.write_text(OS_OK)
    def run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if command[0] == missing:
            raise FileNotFoundError
        return arch_runner()(command, **kwargs)
    with pytest.raises(runtime.RuntimeValidationError, match=f"tool is missing: {missing}"):
        runtime.check_host_platform(file, run)


class FakeRedis:
    def __init__(self, port: int, overrides: dict[str, str] | None = None):
        self.port, self.overrides, self.buffer = port, overrides or {}, b""
    def sendall(self, data: bytes) -> None:
        fields = data.split(b"\r\n")
        count = int(fields[0][1:])
        args = [fields[i * 2 + 2].decode() for i in range(count)]
        if args[0] == "PING":
            self.buffer = b"+PONG\r\n"
        elif args[0] == "AUTH":
            self.buffer = b"+OK\r\n"
        elif args[:2] == ["INFO", "SERVER"]:
            info = f"# Server\r\nredis_version:{self.overrides.get('__version__', '8.6.10')}\r\n".encode()
            self.buffer = b"$" + str(len(info)).encode() + b"\r\n" + info + b"\r\n"
        elif args[:2] == ["CONFIG", "GET"]:
            if self.overrides.get("__deny__"):
                self.buffer = b"-NOPERM this user has no permissions to run the 'config' command\r\n"
                return
            key = args[2]
            config = ({"appendonly": "no", "save": "", "maxmemory-policy": "allkeys-lru",
                       "bind": "127.0.0.1", "port": "13000"} if self.port != 11000 else
                      {"appendonly": "no", "save": "3600 1 300 100 60 10000",
                       "dir": self.overrides.get("__dir__", "/srv/bench/config/pids"),
                       "dbfilename": "redis_queue.rdb", "bind": "127.0.0.1", "port": "11000"})
            value = self.overrides.get(key, config.get(key, ""))
            pair = [key.encode(), value.encode()]
            self.buffer = b"*2\r\n" + b"".join(
                b"$" + str(len(x)).encode() + b"\r\n" + x + b"\r\n" for x in pair)
        else:
            self.buffer = b"-ERR unsupported\r\n"
    def recv(self, length: int) -> bytes:
        value, self.buffer = self.buffer[:length], self.buffer[length:]
        return value
    def close(self) -> None:
        pass


def bench_fixture(tmp_path: Path, values: dict[str, str] | None = None) -> Path:
    bench = tmp_path / "bench"
    pids = bench / "config" / "pids"
    pids.mkdir(parents=True)
    (bench / "sites").mkdir()
    (bench / "config" / "redis_cache.conf").write_text(
        f'dbfilename redis_cache.rdb\ndir {pids.resolve()}\nbind 127.0.0.1\nport 13000\n'
        'maxmemory-policy allkeys-lru\nappendonly no\nsave ""\n')
    (bench / "config" / "redis_queue.conf").write_text(
        f'dbfilename redis_queue.rdb\ndir {pids.resolve()}\nbind 127.0.0.1\nport 11000\n')
    (bench / "Procfile").write_text(
        "redis_cache: redis-server config/redis_cache.conf\n"
        "redis_queue: redis-server config/redis_queue.conf\nsocketio: bench socketio\n")
    config = values or {"redis_cache": "redis://127.0.0.1:13000",
                        "redis_queue": "redis://127.0.0.1:11000",
                        "redis_socketio": "redis://127.0.0.1:13000"}
    (bench / "sites" / "common_site_config.json").write_text(json.dumps(config))
    return bench


def check_redis(bench: Path, *, version: str = "8.6.10",
                unreachable: set[int] | None = None,
                changes: dict[int, dict[str, str]] | None = None,
                environ: dict[str, str] | None = None,
                site: str | None = None) -> None:
    def command(command: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(command, 0, f"Redis server v={version} sha=abc", "")
    def connect(address: tuple[str, int], timeout: float) -> FakeRedis:
        host, port = address
        assert host == "127.0.0.1" and timeout == 3
        if port in (unreachable or set()):
            raise ConnectionRefusedError
        override = dict((changes or {}).get(port, {}))
        if port == 11000 and "__dir__" not in override:
            override["__dir__"] = str((bench / "config" / "pids").resolve())
        return FakeRedis(port, override)
    runtime.validate_redis(bench, "8.6.10", environ=environ or {},
                           command_runner=command, connector=connect, site=site)


def test_all_bench_redis_endpoints_are_healthy(tmp_path: Path) -> None:
    check_redis(bench_fixture(tmp_path))


def test_running_process_not_reachable_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(runtime.RuntimeValidationError, match="127.0.0.1:11000 is unreachable"):
        check_redis(bench_fixture(tmp_path), unreachable={11000})


@pytest.mark.parametrize("missing", ["redis_cache", "redis_queue", "redis_socketio"])
def test_missing_endpoints_fail_closed(tmp_path: Path, missing: str) -> None:
    values = {"redis_cache": "redis://127.0.0.1:13000",
              "redis_queue": "redis://127.0.0.1:11000",
              "redis_socketio": "redis://127.0.0.1:13000"}
    del values[missing]
    with pytest.raises(runtime.RuntimeValidationError, match=missing):
        check_redis(bench_fixture(tmp_path, values))


def test_socketio_and_queue_endpoint_assignment_is_enforced(tmp_path: Path) -> None:
    wrong_socket = {"redis_cache": "redis://127.0.0.1:13000",
                    "redis_queue": "redis://127.0.0.1:11000",
                    "redis_socketio": "redis://127.0.0.1:12000"}
    with pytest.raises(runtime.RuntimeValidationError, match="redis_socketio must use"):
        check_redis(bench_fixture(tmp_path, wrong_socket))
    wrong_queue = {"redis_cache": "redis://127.0.0.1:13000",
                   "redis_queue": "redis://127.0.0.1:13000",
                   "redis_socketio": "redis://127.0.0.1:13000"}
    with pytest.raises(runtime.RuntimeValidationError, match="redis_queue must be a separate"):
        check_redis(bench_fixture(tmp_path / "wrong-queue", wrong_queue))


@pytest.mark.parametrize("bad", ["redis://redis-queue:6379", "bad-url"])
def test_malformed_or_nonlocal_endpoint_is_rejected(tmp_path: Path, bad: str) -> None:
    values = {"redis_cache": "redis://127.0.0.1:13000", "redis_queue": bad,
              "redis_socketio": "redis://127.0.0.1:13000"}
    with pytest.raises(runtime.RuntimeValidationError):
        check_redis(bench_fixture(tmp_path, values))


def test_wrong_redis_binary_and_server_versions_fail(tmp_path: Path) -> None:
    with pytest.raises(runtime.RuntimeValidationError, match="version mismatch"):
        check_redis(bench_fixture(tmp_path), version="8.6.9")
    bench = bench_fixture(tmp_path / "other")
    def connect(address: tuple[str, int], timeout: float) -> FakeRedis:
        return FakeRedis(address[1], {"__version__": "8.6.9"} if address[1] == 11000 else {
            "__dir__": str((bench / "config" / "pids").resolve() if address[1] == 11000 else "")
        })
    with pytest.raises(runtime.RuntimeValidationError, match="queue runtime version mismatch"):
        runtime.validate_redis(bench, "8.6.10",
            command_runner=lambda command, **_: subprocess.CompletedProcess(
                command, 0, "Redis server v=8.6.10", ""),
            connector=connect)


@pytest.mark.parametrize("change,reason", [
    ({"save": ""}, "no valid RDB snapshot policy"),
    ({"appendonly": "yes"}, "AOF disabled"),
    ({"dir": "/tmp/other"}, "RDB directory does not match"),
    ({"dbfilename": "dump.rdb"}, "RDB filename must be"),
])
def test_queue_persistence_is_checked_against_live_configuration(
    tmp_path: Path, change: dict[str, str], reason: str
) -> None:
    with pytest.raises(runtime.RuntimeValidationError, match=reason):
        check_redis(bench_fixture(tmp_path), changes={11000: change})


def test_queue_configuration_must_not_disable_rdb(tmp_path: Path) -> None:
    bench = bench_fixture(tmp_path)
    file = bench / "config" / "redis_queue.conf"
    file.write_text(file.read_text() + 'save ""\n')
    with pytest.raises(runtime.RuntimeValidationError, match="disables RDB snapshots"):
        check_redis(bench)


def test_procfile_and_generated_ports_are_checked(tmp_path: Path) -> None:
    bench = bench_fixture(tmp_path)
    (bench / "Procfile").write_text("socketio: bench socketio\n")
    with pytest.raises(runtime.RuntimeValidationError, match="redis_cache process"):
        check_redis(bench)


def test_site_and_environment_endpoint_overrides_are_validated(tmp_path: Path) -> None:
    bench = bench_fixture(tmp_path)
    site = bench / "sites" / "agency.example"
    site.mkdir()
    (site / "site_config.json").write_text(json.dumps({"redis_queue": "redis://127.0.0.1:13000"}))
    with pytest.raises(runtime.RuntimeValidationError, match="redis_queue must be a separate"):
        check_redis(bench, site="agency.example")
    with pytest.raises(runtime.RuntimeValidationError, match="redis_socketio must use"):
        check_redis(bench, environ={"FRAPPE_REDIS_CACHE": "redis://127.0.0.1:12000"})


def test_credential_values_never_appear_in_diagnostics(tmp_path: Path) -> None:
    values = {"redis_cache": "redis://cache-user:cache-secret@127.0.0.1:13000",
              "redis_queue": "redis://queue-user:queue-secret@127.0.0.1:11000",
              "redis_socketio": "redis://cache-user:cache-secret@127.0.0.1:13000"}
    with pytest.raises(runtime.RuntimeValidationError) as error:
        check_redis(bench_fixture(tmp_path, values), unreachable={13000})
    for secret in ("cache-user", "cache-secret", "queue-user", "queue-secret"):
        assert secret not in str(error.value)


def test_configured_port_must_match_bench_redis_conf(tmp_path: Path) -> None:
    values = {"redis_cache": "redis://127.0.0.1:13300",
              "redis_queue": "redis://127.0.0.1:11000",
              "redis_socketio": "redis://127.0.0.1:13300"}
    with pytest.raises(runtime.RuntimeValidationError, match="cache port"):
        check_redis(bench_fixture(tmp_path, values))

def test_rediss_enforces_tls_1_2_or_newer(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeTLSContext:
        minimum_version = runtime.ssl.TLSVersion.MINIMUM_SUPPORTED

        def wrap_socket(self, sock: object, *, server_hostname: str) -> object:
            assert server_hostname == "127.0.0.1"
            assert self.minimum_version == runtime.ssl.TLSVersion.TLSv1_2
            return sock

    context = FakeTLSContext()
    monkeypatch.setattr(runtime.ssl, "create_default_context", lambda: context)
    connection = object()

    result = runtime._connect(
        runtime._endpoint("rediss://127.0.0.1:16379", "redis_cache"),
        lambda address, timeout: connection,
    )

    assert result is connection
    assert context.minimum_version == runtime.ssl.TLSVersion.TLSv1_2


def test_live_bind_on_an_unexpected_interface_is_rejected(tmp_path: Path) -> None:
    # A reachable endpoint is not proof that the process is bound where the contract says.
    with pytest.raises(runtime.RuntimeValidationError, match="cache runtime bind is 10.0.0.5"):
        check_redis(bench_fixture(tmp_path), changes={13000: {"bind": "10.0.0.5"}})
    with pytest.raises(runtime.RuntimeValidationError, match="queue runtime bind is 192.168.1.5"):
        check_redis(bench_fixture(tmp_path / "q"), changes={11000: {"bind": "192.168.1.5"}})


@pytest.mark.parametrize("wildcard", ["* -::*", "*", "-::*", "", "0.0.0.0", "127.0.0.1 10.0.0.5"])
def test_live_wildcard_or_unset_bind_is_rejected(tmp_path: Path, wildcard: str) -> None:
    with pytest.raises(runtime.RuntimeValidationError, match="Redis cache runtime bind"):
        check_redis(bench_fixture(tmp_path), changes={13000: {"bind": wildcard}})


def test_live_port_differing_from_the_endpoint_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(runtime.RuntimeValidationError, match="runtime port is 13001"):
        check_redis(bench_fixture(tmp_path), changes={13000: {"port": "13001"}})


def test_introspection_denied_fails_closed(tmp_path: Path) -> None:
    with pytest.raises(runtime.RuntimeValidationError, match="introspection was refused for CONFIG GET bind"):
        check_redis(bench_fixture(tmp_path), changes={13000: {"__deny__": "1"}})


def test_a_healthy_ping_does_not_hide_a_contract_violation(tmp_path: Path) -> None:
    # PING succeeds on every instance here; the cache is still persisting to disk, which the contract forbids.
    with pytest.raises(runtime.RuntimeValidationError, match="RDB snapshots disabled"):
        check_redis(bench_fixture(tmp_path), changes={13000: {"save": "3600 1"}})


def test_the_declared_queue_save_schedule_is_enforced_exactly(tmp_path: Path) -> None:
    with pytest.raises(runtime.RuntimeValidationError, match="does not match the environment lock"):
        check_redis(bench_fixture(tmp_path), changes={11000: {"save": "900 1 300 10"}})


@pytest.mark.parametrize("schedule", ["3600", "3600 1 300", "abc", "0 1"])
def test_malformed_queue_save_schedule_is_rejected(tmp_path: Path, schedule: str) -> None:
    with pytest.raises(runtime.RuntimeValidationError, match="no valid RDB snapshot policy"):
        check_redis(bench_fixture(tmp_path), changes={11000: {"save": schedule}})


def test_a_queue_config_schedule_must_match_the_lock(tmp_path: Path) -> None:
    bench = bench_fixture(tmp_path)
    file = bench / "config" / "redis_queue.conf"
    file.write_text(file.read_text() + "save 900 1\n")
    with pytest.raises(runtime.RuntimeValidationError, match="RDB schedule that does not match"):
        check_redis(bench)


def test_maxmemory_is_informational_and_not_enforced(tmp_path: Path) -> None:
    # bench derives maxmemory from host memory, so the lock declares it informational; a live value that
    # differs from the prose must not fail validation, and that is exactly what this asserts.
    check_redis(bench_fixture(tmp_path), changes={13000: {"maxmemory": "4096mb"}})
    check_redis(bench_fixture(tmp_path / "zero"), changes={13000: {"maxmemory": "0"}})


def test_the_generated_cache_config_must_carry_the_eviction_policy(tmp_path: Path) -> None:
    bench = bench_fixture(tmp_path)
    file = bench / "config" / "redis_cache.conf"
    file.write_text(file.read_text().replace("maxmemory-policy allkeys-lru\n", ""))
    with pytest.raises(runtime.RuntimeValidationError, match="cache eviction policy configuration is incorrect"):
        check_redis(bench)
    other = bench_fixture(tmp_path / "other")
    policy = other / "config" / "redis_cache.conf"
    policy.write_text(policy.read_text().replace("allkeys-lru", "volatile-lru"))
    with pytest.raises(runtime.RuntimeValidationError, match="cache eviction policy configuration is incorrect"):
        check_redis(other)


@pytest.mark.parametrize("policy", ["noeviction", "volatile-ttl", ""])
def test_live_cache_eviction_policy_must_match_the_contract(tmp_path: Path, policy: str) -> None:
    # PING succeeds on every instance in these doubles; the eviction policy alone is wrong.
    with pytest.raises(runtime.RuntimeValidationError, match="runtime eviction policy must be allkeys-lru"):
        check_redis(bench_fixture(tmp_path), changes={13000: {"maxmemory-policy": policy}})


def test_queue_is_not_required_to_declare_a_cache_eviction_policy(tmp_path: Path) -> None:
    check_redis(bench_fixture(tmp_path), changes={11000: {"maxmemory-policy": "noeviction"}})
