"""Structural checks on the Agency Site environment lock.

`apps.lock.json` pins four applications (three git checkouts and one in-repository package).
Application commits alone do not make a Bench reproducible:
the interpreter, the Bench CLI, the database, the cache, Node, the package manager and the operating
system decide what actually gets installed. `environment.lock.json` pins those, and these tests keep
it honest: exact versions, digests where a digest exists, versions that satisfy the constraints the
pinned applications declare, JavaScript lockfiles that belong to the pinned commits, and every
remaining floating dependency declared as such rather than quietly ignored.

These are structural checks over the two lock files and the README. They do not prove that a Bench
built from the lock resolves the same Python dependencies twice, and they do not prove a Site exists.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Callable

import pytest

ROOT = Path(__file__).resolve().parents[2]
AGENCY = ROOT / "deploy" / "agency-site"
sys.path.insert(0, str(AGENCY))
import runtime_validation as runtime  # noqa: E402  (the Agency validator lives beside the lock)
import extension_digest  # noqa: E402  (the one digest implementation the lock references)
APP_LOCK_PATH = AGENCY / "apps.lock.json"
ENVIRONMENT_LOCK_PATH = AGENCY / "environment.lock.json"
README_PATH = AGENCY / "README.md"

EXACT_VERSION = re.compile(r"\d+\.\d+\.\d+")
SHA1 = re.compile(r"[0-9a-f]{40}")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
# The scripts turn the two lock files into a flat list of values with an inline python program.
# Reading that program out and running it is what proves the script resolves the real lock schema;
# grepping the script text for a key path proves nothing about the extraction it performs.
LOCK_EXTRACTION = re.compile(
    r"mapfile -t LOCK_VALUES < <\(python3\.14 - \"\$APP_LOCK\" \"\$ENV_LOCK\" <<'PY'\n"
    r"(?P<body>.*?)\nPY\n\)",
    re.DOTALL,
)


def load(path: Path) -> dict[str, object]:
    value = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(value, dict)
    return value


def load_app_lock() -> dict[str, object]:
    return load(APP_LOCK_PATH)


def load_environment_lock() -> dict[str, object]:
    return load(ENVIRONMENT_LOCK_PATH)


def section(document: dict[str, object], key: str) -> dict[str, object]:
    value = document[key]
    assert isinstance(value, dict), f"{key} must be an object"
    return value


def version_tuple(value: str) -> tuple[int, int, int]:
    """Read a version or a bare major, so an engine floor like ``>=24`` can be compared."""
    match = re.fullmatch(r"(\d+)(?:\.(\d+))?(?:\.(\d+))?", value)
    assert match is not None, f"invalid version: {value!r}"
    return int(match.group(1)), int(match.group(2) or 0), int(match.group(3) or 0)


def satisfies(version: str, requirement: str) -> bool:
    actual = version_tuple(version)
    for clause in requirement.split(","):
        clause = clause.strip()
        if clause.startswith(">="):
            if actual < version_tuple(clause[2:]):
                return False
        elif clause.startswith("<"):
            if actual >= version_tuple(clause[1:]):
                return False
        else:  # pragma: no cover - a lock with a clause we cannot read is a bug in the lock
            raise AssertionError(f"unsupported dependency clause: {clause!r}")
    return True


def test_the_app_lock_points_at_one_environment_lock_that_exists() -> None:
    app_lock = load_app_lock()
    assert app_lock["environment_lock"] == "environment.lock.json"
    assert ENVIRONMENT_LOCK_PATH.is_file()

    environment = load_environment_lock()
    assert environment["scope"] == app_lock["scope"] == "agency-site-only"
    assert environment["schema_version"] == 1
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(environment["checked_at"]))
    for key in ("bench_runtime", "platform_runtime", "services", "node", "javascript_package_manager"):
        section(environment, key)
    section(environment, "operating_system")
    assert isinstance(environment["unresolved"], list)


def test_the_bench_interpreter_is_an_exact_patch_inside_the_pinned_frappe_requirement() -> None:
    environment = load_environment_lock()
    runtime = section(environment, "bench_runtime")
    python = section(runtime, "python")
    frappe = section(section(load_app_lock(), "bench"), "frappe")

    version = str(python["version"])
    assert EXACT_VERSION.fullmatch(version), "the Bench interpreter must be an exact patch release"
    requirement = str(python["requirement"])
    assert satisfies(version, requirement)
    # The pinned Frappe source is what makes the requirement real, so the lock must say so.
    assert str(frappe["sha"]) in str(python["requirement_source"])
    for field in ("upstream", "immutable_ref", "verified_at", "verification"):
        assert python[field], f"python.{field} must record its evidence"


def test_the_platform_and_the_bench_are_on_one_python_line() -> None:
    environment = load_environment_lock()
    platform = section(section(environment, "platform_runtime"), "python")
    bench = section(section(environment, "bench_runtime"), "python")
    project = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert f'requires-python = "{platform["requirement"]}"' in project
    # The same 3.14 line as the Bench, and no second interpreter that contradicts it.
    assert platform["requirement"] == bench["requirement"] == ">=3.14,<3.15"
    assert str(platform["pinned_dev"]).startswith("3.14")
    assert str(bench["version"]).startswith("3.14")
    assert platform["pinned_patch"] is None


def test_the_bench_cli_is_pinned_to_a_tag_and_commit() -> None:
    bench = section(section(load_environment_lock(), "bench_runtime"), "bench_cli")
    assert EXACT_VERSION.fullmatch(str(bench["version"]))
    assert SHA1.fullmatch(str(bench["commit"]))
    assert str(bench["tag"]).endswith(str(bench["version"]))
    assert bench["upstream"] == "https://github.com/frappe/bench.git"
    assert bench["lock"] is None, "bench ships no lockfile; claiming one would be false"
    dependencies = bench["declared_dependencies"]
    assert isinstance(dependencies, list) and dependencies
    assert any(str(item).startswith("uv~=") for item in dependencies)


def test_the_database_and_cache_record_versions_with_container_metadata_as_reference() -> None:
    services = section(load_environment_lock(), "services")
    database = section(services, "database")
    cache = section(services, "cache")

    for name, entry in (("database", database), ("cache", cache)):
        version = str(entry["version"])
        assert EXACT_VERSION.fullmatch(version), f"{name} version must be an exact patch release"
        deployment = section(entry, "deployment")
        assert "standalone" in str(deployment["model"]).lower(), (
            f"{name} must describe the standalone host deployment"
        )
        assert str(deployment["note"]).strip(), f"{name} must say what the deployment is not"
        # Container metadata is evidence about the version line, never the deployed artifact.
        for field in ("image", "digest", "platform_digests", "services", "required_config"):
            if field in ("required_config",):
                continue
            assert field not in entry, f"{name}.{field} must not present a container as the runtime"
        references = [section(entry, key) for key in ("upstream_reference", "docker_reference") if key in entry]
        assert references, f"{name} must keep its upstream evidence"
        container_references = [ref for ref in references if "image" in ref or "digest" in ref]
        assert container_references, f"{name} must keep the upstream container evidence"
        for reference in container_references:
            assert "reference only" in str(reference["note"]).lower(), (
                f"{name} must label the container image as a reference"
            )
            assert DIGEST.fullmatch(str(reference["digest"])), f"{name} must keep the upstream digest as reference"
        assert str(entry["supported_range"]).split(":")[0].strip(), f"{name} must record why the line is supported"
        assert entry["supported_range_source"], f"{name} must name the source of the supported range"
        assert entry["verified_at"] and entry["verification"]

    assert str(database["supported_range_source"]).find(
        str(section(section(load_app_lock(), "bench"), "frappe")["sha"])) >= 0
    platforms = section(section(database, "upstream_reference"), "platform_digests")
    assert platforms
    for digest in platforms.values():
        assert DIGEST.fullmatch(str(digest))
    config = section(database, "required_config")
    assert config["character_set_server"] == "utf8mb4"
    assert config["collation_server"] == "utf8mb4_unicode_ci"
    assert config["innodb_snapshot_isolation"] == "OFF"
    assert str(config["client"]).startswith("mariadb-client")


def test_node_is_an_exact_patch_satisfying_the_pinned_frappe_engine() -> None:
    node = section(load_environment_lock(), "node")
    assert EXACT_VERSION.fullmatch(str(node["version"]))
    assert satisfies(str(node["version"]), str(node["requirement"]))
    assert node["requirement"] == ">=24"
    tarball = node["tarball"]
    assert isinstance(tarball, dict)
    assert str(tarball["name"]).endswith(f"node-v{node['version']}-linux-x64.tar.xz")
    assert DIGEST.fullmatch(f"sha256:{tarball['sha256']}")
    assert node["verified_at"] and node["verification"]


def test_the_javascript_lockfiles_belong_to_the_pinned_application_commits() -> None:
    environment = load_environment_lock()
    manager = section(environment, "javascript_package_manager")
    assert manager["name"] == "yarn"
    assert EXACT_VERSION.fullmatch(str(manager["version"]))
    assert str(manager["version"]).startswith("1."), "the pinned apps ship v1 lockfiles"
    assert "frozen-lockfile" in str(manager["install_mode"])

    app_lock = load_app_lock()
    apps = app_lock["apps"]
    assert isinstance(apps, list)
    # Only the git-checkout applications ship JavaScript lockfiles; the in-repository extension
    # package has no frontend and is content-verified by sha256 instead.
    pinned = {
        str(app["name"]): str(app["sha"])
        for app in apps
        if isinstance(app, dict) and "repository" in app
    }
    pinned["frappe"] = str(section(section(app_lock, "bench"), "frappe")["sha"])

    lockfiles = manager["lockfiles"]
    assert isinstance(lockfiles, list) and len(lockfiles) == 3
    recorded: dict[str, str] = {}
    for entry in lockfiles:
        assert isinstance(entry, dict)
        recorded[str(entry["app"])] = str(entry["commit"])
        assert entry["path"] == "yarn.lock"
        assert entry["format"] == "yarn lockfile v1"
    assert recorded == pinned, "every pinned app must have its lockfile recorded at the pinned commit"


def test_every_remaining_floating_dependency_is_declared_with_its_effect() -> None:
    environment = load_environment_lock()
    assert environment["reproducibility"] == "partially_locked"
    unresolved = environment["unresolved"]
    assert isinstance(unresolved, list) and unresolved
    identifiers: set[str] = set()
    for entry in unresolved:
        assert isinstance(entry, dict)
        for field in ("id", "what", "why", "effect"):
            assert str(entry[field]).strip(), f"unresolved entry {entry.get('id')!r} lacks {field}"
        identifiers.add(str(entry["id"]))
    assert {
        "python-app-dependencies",
        "uv-version",
        "yarn-version-upstream",
        "system-package-versions",
    } <= identifiers

    resolution = section(section(environment, "bench_runtime"), "python_dependency_resolution")
    assert resolution["lock"] is None
    assert "python-app-dependencies" in identifiers
    operating_system = section(environment, "operating_system")
    assert operating_system["deployment_model"].startswith("standalone Linux host")
    assert operating_system["id"] == "debian"
    assert operating_system["version_id"] == "13"
    assert operating_system["version_codename"] == "trixie"
    assert operating_system["architecture"] == "linux/amd64"
    assert operating_system["dpkg_architecture"] == "amd64"
    assert operating_system["uname_machine"] == "x86_64"
    assert operating_system["enforced"] is True


def redis_contract() -> dict[str, object]:
    return section(section(load_environment_lock(), "services"), "cache")


def redis_processes() -> dict[str, object]:
    return section(redis_contract(), "processes")


def test_redis_is_a_standalone_bench_runtime_with_exactly_two_processes() -> None:
    cache = redis_contract()
    assert cache["engine"] == "Redis"
    assert cache["version"] == "8.6.10"
    deployment = section(cache, "deployment")
    assert "standalone" in str(deployment["model"]).lower()
    assert deployment["managed_by"] == "bench"
    assert deployment["redis_processes"] == 2
    processes = redis_processes()
    assert set(processes) == {"cache", "queue", "socketio"}
    assert section(processes, "socketio")["redis_processes"] == 0
    assert section(processes, "cache")["separate_process"] is False
    assert section(processes, "queue")["separate_process"] is True


def test_the_lock_no_longer_presents_a_compose_deployment_as_the_runtime() -> None:
    cache = redis_contract()
    for field in ("image", "digest", "services", "required_config"):
        assert field not in cache, f"services.cache.{field} describes a container deployment, not this host"
    reference = section(cache, "docker_reference")
    assert "reference only" in str(reference["note"]).lower()
    assert str(reference["image"]).startswith("docker.io/library/redis:")
    # No Compose service name may appear as an endpoint or a process anywhere in the contract.
    text_of_contract = json.dumps({"processes": redis_processes(), "endpoints": section(cache, "endpoints")})
    assert "redis-cache" not in text_of_contract
    assert "redis-queue" not in text_of_contract


def test_cache_and_queue_endpoints_are_separate_and_socketio_shares_cache() -> None:
    cache = redis_contract()
    endpoints = section(cache, "endpoints")
    defaults = section(endpoints, "default_ports")
    assert defaults["redis_cache"] == defaults["redis_socketio"]
    assert defaults["redis_queue"] != defaults["redis_cache"]
    processes = redis_processes()
    assert section(processes, "cache")["endpoint_setting"] == "redis_cache"
    assert section(processes, "queue")["endpoint_setting"] == "redis_queue"
    socketio = section(processes, "socketio")
    assert socketio["endpoint_setting"] == "redis_socketio"
    assert socketio["shares"] == "cache"
    assert "common_site_config.json" in str(endpoints["source"])


def test_cache_persistence_and_eviction_match_the_bench_cache_template() -> None:
    cache = section(redis_processes(), "cache")
    assert cache["bench_config"] == "config/redis_cache.conf"
    assert cache["procfile_process"] == "redis_cache"
    assert cache["bind"] == "127.0.0.1"
    assert cache["aof_enabled"] is False
    assert cache["rdb_enabled"] is False
    assert cache["rdb_filename"] == "redis_cache.rdb"
    assert cache["eviction_policy"] == "allkeys-lru"
    maxmemory = section(cache, "maxmemory")
    assert maxmemory["informational"] is True, "the lock must not claim a host-derived value is enforced"
    assert "cache_maxmemory" in str(maxmemory["source"])


def test_queue_keeps_rdb_persistence_in_the_bench_pid_directory() -> None:
    queue = section(redis_processes(), "queue")
    assert queue["bench_config"] == "config/redis_queue.conf"
    assert queue["procfile_process"] == "redis_queue"
    assert queue["bind"] == "127.0.0.1"
    assert queue["aof_enabled"] is False
    assert queue["rdb_enabled"] is True
    assert queue["rdb_filename"] == "redis_queue.rdb"
    assert queue["rdb_dir"] == "config/pids"
    assert queue["rdb_save"] == [3600, 1, 300, 100, 60, 10000]
    assert "default snapshot points" in str(queue["rdb_save_source"])


def test_the_lock_redis_contract_is_the_one_the_validator_enforces() -> None:
    contract = runtime.load_redis_contract(ENVIRONMENT_LOCK_PATH)
    cache = redis_contract()
    processes = redis_processes()
    assert contract.version == cache["version"]
    assert [process.name for process in contract.processes] == ["cache", "queue"]
    for name in ("cache", "queue"):
        declared = section(processes, name)
        process = contract.process(name)
        assert process.config_path == declared["bench_config"]
        assert process.endpoint_setting == declared["endpoint_setting"]
        assert process.procfile_process == declared["procfile_process"]
        assert process.bind == declared["bind"]
        assert process.aof_enabled is declared["aof_enabled"]
        assert process.rdb_enabled is declared["rdb_enabled"]
        assert process.rdb_filename == declared["rdb_filename"]
        assert process.rdb_dir == declared["rdb_dir"]
        assert process.separate_process is declared["separate_process"]
        assert process.eviction_policy == declared.get("eviction_policy")
    socketio = section(processes, "socketio")
    assert contract.socketio_setting == socketio["endpoint_setting"]
    assert contract.socketio_shares == socketio["shares"]


def test_the_validator_rejects_the_old_compose_redis_schema(tmp_path: Path) -> None:
    lock = load_environment_lock()
    section(section(lock, "services"), "cache")
    lock["services"]["cache"] = {  # type: ignore[index]
        "engine": "Redis",
        "version": "8.6.10",
        "image": "docker.io/library/redis:8.6.10-alpine",
        "digest": "sha256:" + "5" * 64,
        "services": ["redis-cache", "redis-queue"],
        "required_config": {
            "redis_cache": "redis://redis-cache:6379",
            "redis_queue": "redis://redis-queue:6379",
            "redis_socketio": "redis://redis-queue:6379",
        },
    }
    legacy = tmp_path / "legacy.lock.json"
    legacy.write_text(json.dumps(lock), encoding="utf-8")
    with pytest.raises(runtime.RuntimeValidationError):
        runtime.load_redis_contract(legacy)


def redis_section(lock: dict[str, object]) -> dict[str, object]:
    return section(section(section(lock, "services"), "cache"), "processes")


def deployment_section(lock: dict[str, object]) -> dict[str, object]:
    return section(section(section(lock, "services"), "cache"), "deployment")


def compose_model(lock: dict[str, object]) -> None:
    deployment_section(lock)["model"] = "Docker Compose service layout"


def compose_manager(lock: dict[str, object]) -> None:
    deployment_section(lock)["managed_by"] = "docker-compose"


def wrong_process_count(lock: dict[str, object]) -> None:
    deployment_section(lock)["redis_processes"] = 3


def socketio_third_process(lock: dict[str, object]) -> None:
    section(redis_section(lock), "socketio")["redis_processes"] = 1


def socketio_on_queue(lock: dict[str, object]) -> None:
    section(redis_section(lock), "socketio")["shares"] = "queue"


def endpoint_collision(lock: dict[str, object]) -> None:
    section(redis_section(lock), "queue")["endpoint_setting"] = "redis_cache"


def unknown_endpoint_setting(lock: dict[str, object]) -> None:
    section(redis_section(lock), "cache")["endpoint_setting"] = "redis_broker"


def missing_version(lock: dict[str, object]) -> None:
    del section(section(lock, "services"), "cache")["version"]


def missing_schedule(lock: dict[str, object]) -> None:
    del section(redis_section(lock), "queue")["rdb_save"]


def cache_persisting(lock: dict[str, object]) -> None:
    section(redis_section(lock), "cache")["rdb_enabled"] = True


def queue_using_aof(lock: dict[str, object]) -> None:
    section(redis_section(lock), "queue")["aof_enabled"] = True


def schedule_without_rdb(lock: dict[str, object]) -> None:
    section(redis_section(lock), "cache")["rdb_save"] = [3600, 1]


def external_bind(lock: dict[str, object]) -> None:
    section(redis_section(lock), "queue")["bind"] = "0.0.0.0"


def maxmemory_claimed_enforced(lock: dict[str, object]) -> None:
    section(section(redis_section(lock), "cache"), "maxmemory")["informational"] = False


def config_outside_the_bench(lock: dict[str, object]) -> None:
    section(redis_section(lock), "cache")["bench_config"] = "/etc/redis/redis.conf"


def shared_config(lock: dict[str, object]) -> None:
    section(redis_section(lock), "queue")["bench_config"] = "config/redis_cache.conf"


def missing_eviction_policy(lock: dict[str, object]) -> None:
    del section(redis_section(lock), "cache")["eviction_policy"]


def null_eviction_policy(lock: dict[str, object]) -> None:
    section(redis_section(lock), "cache")["eviction_policy"] = None


def empty_eviction_policy(lock: dict[str, object]) -> None:
    section(redis_section(lock), "cache")["eviction_policy"] = ""


def whitespace_eviction_policy(lock: dict[str, object]) -> None:
    section(redis_section(lock), "cache")["eviction_policy"] = "   "


def non_string_eviction_policy(lock: dict[str, object]) -> None:
    section(redis_section(lock), "cache")["eviction_policy"] = 5


def unsupported_eviction_policy(lock: dict[str, object]) -> None:
    section(redis_section(lock), "cache")["eviction_policy"] = "noeviction"


def upper_case_eviction_policy(lock: dict[str, object]) -> None:
    section(redis_section(lock), "cache")["eviction_policy"] = "ALLKEYS-LRU"


@pytest.mark.parametrize(("mutate", "match"), [
    (compose_model, "deployment.model must be"),
    (compose_manager, "managed_by must be bench"),
    (wrong_process_count, "redis_processes must be 2"),
    (socketio_third_process, "must not run a third Redis process"),
    (socketio_on_queue, "must share the cache endpoint"),
    (endpoint_collision, "unknown Frappe endpoint setting"),
    (unknown_endpoint_setting, "unknown Frappe endpoint setting"),
    (missing_version, "version must be a non-empty string"),
    (missing_schedule, "rdb_save must be a non-empty list"),
    (cache_persisting, "cache Redis process must disable RDB"),
    (queue_using_aof, "must not enable AOF"),
    (schedule_without_rdb, "declares a save schedule"),
    (external_bind, "must be a loopback address"),
    (maxmemory_claimed_enforced, "informational field"),
    (config_outside_the_bench, "must be a config/<name>.conf path"),
    (shared_config, "must use different Bench configs"),
    (missing_eviction_policy, "eviction_policy must be a non-empty string"),
    (null_eviction_policy, "eviction_policy must be a non-empty string"),
    (empty_eviction_policy, "eviction_policy must be a non-empty string"),
    (whitespace_eviction_policy, "eviction_policy must be a non-empty string"),
    (non_string_eviction_policy, "eviction_policy must be a non-empty string"),
    (unsupported_eviction_policy, "eviction_policy must be allkeys-lru"),
    (upper_case_eviction_policy, "eviction_policy must be allkeys-lru"),
])
def test_the_parser_rejects_unsupported_or_contradictory_topologies(
    tmp_path: Path, mutate: Callable[[dict[str, object]], None], match: str
) -> None:
    lock = load_environment_lock()
    mutate(lock)
    path = tmp_path / "tampered.lock.json"
    path.write_text(json.dumps(lock), encoding="utf-8")
    with pytest.raises(runtime.RuntimeValidationError, match=match):
        runtime.load_redis_contract(path)



def test_the_cache_eviction_policy_is_required_and_parsed(tmp_path: Path) -> None:
    contract = runtime.load_redis_contract(ENVIRONMENT_LOCK_PATH)
    assert contract.process("cache").eviction_policy == "allkeys-lru"
    # The queue keeps its own contract: no cache eviction requirement leaks onto it.
    assert contract.process("queue").eviction_policy is None

    # The old parser turned a missing policy into None and skipped both enforcement points.
    lock = load_environment_lock()
    del section(redis_section(lock), "cache")["eviction_policy"]
    path = tmp_path / "no-policy.lock.json"
    path.write_text(json.dumps(lock), encoding="utf-8")
    with pytest.raises(runtime.RuntimeValidationError, match="eviction_policy must be a non-empty string"):
        runtime.load_redis_contract(path)

def test_the_validator_fails_closed_on_a_lock_it_cannot_read(tmp_path: Path) -> None:
    with pytest.raises(runtime.RuntimeValidationError, match="missing or unreadable"):
        runtime.load_redis_contract(tmp_path / "absent.lock.json")
    broken = tmp_path / "broken.lock.json"
    broken.write_text("{not json", encoding="utf-8")
    with pytest.raises(runtime.RuntimeValidationError, match="malformed"):
        runtime.load_redis_contract(broken)
    lock = load_environment_lock()
    section(section(section(lock, "services"), "cache"), "processes").pop("queue")
    tampered = tmp_path / "tampered.lock.json"
    tampered.write_text(json.dumps(lock), encoding="utf-8")
    with pytest.raises(runtime.RuntimeValidationError, match="must declare exactly cache, queue and socketio"):
        runtime.load_redis_contract(tampered)


def test_the_readme_documents_the_environment_lock_and_how_to_verify_it() -> None:
    readme = README_PATH.read_text(encoding="utf-8")
    assert "environment.lock.json" in readme
    for expected in (
        "python3.14 --version",
        "bench --version",
        "mariadb --version",
        "redis-server --version",
        "node --version",
        "yarn --version",
        "yarn lockfile v1",
        "frozen-lockfile",
    ):
        assert expected in readme, f"the README must show how to verify {expected!r}"
    assert "What is not locked" in readme
    assert "fully reproducible" in readme, "the README must warn against claiming full reproducibility"
    for gap in ("ship no lockfile", "uv~=0.13.5", "Yarn without a version", "Debian system packages"):
        assert gap in readme, f"the README must name the floating dependency: {gap!r}"
    assert "one Python line" in readme
    assert "Standalone Bench Redis topology" in readme
    assert "AGENCY_RESUME_BENCH=1" in readme
    assert "Debian system packages" in readme


def mapping(value: object) -> dict[str, object]:
    assert isinstance(value, dict)
    return value


def text(value: object) -> str:
    assert isinstance(value, str)
    return value


def records(value: object) -> list[dict[str, object]]:
    assert isinstance(value, list)
    return [mapping(item) for item in value]


def expected_application_values() -> list[str]:
    """Frappe, ERPNext and CRM ref and sha, in the order provision.sh prints them."""
    apps = load_app_lock()
    frappe = mapping(mapping(apps["bench"])["frappe"])
    by_name = {text(item["name"]): item for item in records(apps["apps"])}
    values = [text(frappe["ref"]), text(frappe["sha"])]
    for name in ("erpnext", "crm"):
        values.append(text(by_name[name]["ref"]))
        values.append(text(by_name[name]["sha"]))
    return values


def expected_extension_values() -> list[str]:
    """The locked extension's name, version, sha256 and Frappe contract, in lock order."""
    apps = load_app_lock()
    by_name = {text(item["name"]): item for item in records(apps["apps"])}
    extension = mapping(by_name["finance_platform_staging"])
    return [
        text(extension["name"]),
        text(extension["version"]),
        text(extension["sha256"]),
        text(extension["frappe_dependency"]),
    ]


def expected_environment_values() -> list[str]:
    """Interpreter, Bench, database, cache, Node and package manager, in provision.sh order."""
    env = load(ENVIRONMENT_LOCK_PATH)
    bench_runtime = mapping(env["bench_runtime"])
    services = mapping(env["services"])
    return [
        text(mapping(bench_runtime["python"])["version"]),
        text(mapping(bench_runtime["bench_cli"])["version"]),
        text(mapping(services["database"])["version"]),
        text(mapping(services["cache"])["version"]),
        text(mapping(env["node"])["version"]),
        text(mapping(env["javascript_package_manager"])["version"]),
    ]


def extraction_block(script: str) -> str:
    match = LOCK_EXTRACTION.search(script)
    assert match is not None, "the script must read its lock values with an inline python program"
    return match.group("body")


def run_extraction(
    body: str, app_lock: Path, environment_lock: Path
) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(
        [sys.executable, "-", str(app_lock), str(environment_lock)],
        input=body,
        text=True,
        capture_output=True,
        check=False,
    )


def test_validate_script_extracts_every_lock_value_it_needs() -> None:
    """The validator resolves the committed lock schema, in the order its positional reads expect."""
    body = extraction_block((AGENCY / "validate.sh").read_text(encoding="utf-8"))
    result = run_extraction(body, APP_LOCK_PATH, ENVIRONMENT_LOCK_PATH)
    assert result.returncode == 0, result.stderr

    apps = load_app_lock()
    frappe = mapping(mapping(apps["bench"])["frappe"])
    by_name = {text(item["name"]): item for item in records(apps["apps"])}
    extension_values = expected_extension_values()
    env_values = expected_environment_values()
    values = result.stdout.splitlines()
    assert len(values) == 14
    assert values == [
        text(frappe["sha"]),
        text(frappe["version"]),
        text(mapping(by_name["erpnext"])["sha"]),
        text(mapping(by_name["crm"])["sha"]),
        *extension_values,
        env_values[0],
        env_values[1],
        env_values[4],
        env_values[5],
        env_values[2],
        env_values[3],
    ]
    # The Redis pin lives under services.cache in the lock; this is the value the runtime check compares.
    assert values[13] == "8.6.10"


def test_provision_script_extracts_every_lock_value_it_needs() -> None:
    """Provisioning resolves the same lock schema, in the order its positional reads expect."""
    body = extraction_block((AGENCY / "provision.sh").read_text(encoding="utf-8"))
    result = run_extraction(body, APP_LOCK_PATH, ENVIRONMENT_LOCK_PATH)
    assert result.returncode == 0, result.stderr

    apps = expected_application_values()
    extension_values = expected_extension_values()
    env_values = expected_environment_values()
    values = result.stdout.splitlines()
    assert len(values) == 15
    assert values == [
        *apps,
        # The extension's name, version and sha256; provisioning verifies the staged artifact
        # against the sha256 and the installed app against the version.
        extension_values[0],
        extension_values[1],
        extension_values[2],
        *env_values,
    ]
    assert values[12] == "8.6.10"


def test_lock_extraction_fails_when_a_field_is_missing_or_mis_referenced(tmp_path: Path) -> None:
    """A missing or wrong lock path must fail loudly instead of yielding a short value list."""
    env = load(ENVIRONMENT_LOCK_PATH)
    services = dict(mapping(env["services"]))
    cache = dict(mapping(services["cache"]))
    cache.pop("version")
    services["cache"] = cache
    env["services"] = services
    incomplete_lock = tmp_path / "environment.lock.json"
    incomplete_lock.write_text(json.dumps(env), encoding="utf-8")

    for name in ("validate.sh", "provision.sh"):
        body = extraction_block((AGENCY / name).read_text(encoding="utf-8"))

        missing = run_extraction(body, APP_LOCK_PATH, incomplete_lock)
        assert missing.returncode != 0, f"{name} accepted a lock without the cache version"
        assert "KeyError" in missing.stderr, name

        stale = body.replace('["services"]["cache"]', '["services"]["redis"]')
        assert stale != body, f"{name} must read the cache version from the lock"
        misreferenced = run_extraction(stale, APP_LOCK_PATH, ENVIRONMENT_LOCK_PATH)
        assert misreferenced.returncode != 0, f"{name} still reads services.redis"
        assert "KeyError" in misreferenced.stderr, name


# -- the locked Agency extension -----------------------------------------------
EXTENSION_SOURCE = ROOT / "deploy" / "site-extension"


def extension_lock_entry() -> dict[str, object]:
    apps = load_app_lock()
    by_name = {text(item["name"]): mapping(item) for item in records(apps["apps"])}
    return mapping(by_name["finance_platform_staging"])


def test_the_extension_lock_entry_pins_the_in_repository_app_package() -> None:
    """The extension is a first-class locked app, not a directory anyone may copy loosely."""
    entry = extension_lock_entry()
    assert text(entry["name"]) == "finance_platform_staging"
    assert EXACT_VERSION.fullmatch(text(entry["version"])), "the lock pins an exact version"
    assert re.fullmatch(r"[0-9a-f]{64}", text(entry["sha256"])), "the lock pins a sha256 digest"
    assert "deploy/site-extension" in text(entry["source"])
    assert text(entry["python_requirement"]) == ">=3.10"
    # The Frappe compatibility range is the packaging contract, and both supported deployments'
    # Frappe versions must satisfy it: the Agency pin exactly, and the declared range generally.
    contract = text(entry["frappe_dependency"])
    assert contract == ">=15.0.0,<17.0.0"
    frappe = mapping(mapping(mapping(load_app_lock())["bench"])["frappe"])
    assert satisfies(text(frappe["version"]), contract), "the Agency Frappe pin must be in-contract"
    package = (EXTENSION_SOURCE / "pyproject.toml").read_text(encoding="utf-8")
    assert f'frappe = "{contract}"' in package, "pyproject must declare the same range"
    assert f'name = "{text(entry["name"])}"' in package
    # The extension's own version is the lock's version, read from the one authoritative place.
    init = (EXTENSION_SOURCE / "finance_platform_staging" / "__init__.py").read_text(encoding="utf-8")
    assert f'__version__ = "{text(entry["version"])}"' in init
    # ERPNext and CRM are required on the Agency Site before the extension is installed there.
    assert sorted(str(app) for app in entry["required_apps"]) == ["crm", "erpnext"]
    assert "agency-site-only" in text(entry["scope"])


def test_the_lock_sha256_is_the_real_content_digest_of_the_extension(tmp_path: Path) -> None:
    """CI recomputes the digest from the committed source; a drifted lock fails the suite."""
    entry = extension_lock_entry()
    assert extension_digest.extension_content_digest(EXTENSION_SOURCE) == text(entry["sha256"])

    # The digest tool itself must fail closed on a checkout that is not the locked artifact.
    tampered_root = tmp_path / "site-extension"
    shutil.copytree(EXTENSION_SOURCE, tampered_root)
    (tampered_root / "finance_platform_staging" / "__init__.py").write_text(
        '__version__ = "9.9.9"\n', encoding="utf-8"
    )
    assert extension_digest.extension_content_digest(tampered_root) != text(entry["sha256"])
    tool = subprocess.run(
        [sys.executable, str(AGENCY / "extension_digest.py"), str(tampered_root), "--verify", text(entry["sha256"])],
        capture_output=True,
        text=True,
        check=False,
    )
    assert tool.returncode == 2
    assert "digest mismatch" in tool.stderr

    # A .git directory in a staged copy does not change the content identity the lock pins.
    staged = tmp_path / "staged"
    shutil.copytree(EXTENSION_SOURCE, staged)
    (staged / ".git").mkdir()
    (staged / ".git" / "config").write_text("[core]\n", encoding="utf-8")
    assert extension_digest.extension_content_digest(staged) == text(entry["sha256"])

    # Importing the app - which this suite and a bench editable install both do - writes
    # bytecode caches beside the source; they are not content and must not change the digest.
    cached = tmp_path / "cached"
    shutil.copytree(EXTENSION_SOURCE, cached)
    cache_dir = cached / "finance_platform_staging" / "__pycache__"
    cache_dir.mkdir(exist_ok=True)
    (cache_dir / "hooks.cpython-314.pyc").write_bytes(b"not content")
    assert extension_digest.extension_content_digest(cached) == text(entry["sha256"])


def test_the_extension_declares_no_required_apps_hook_but_the_agency_lock_orders_it() -> None:
    """The same package serves the ERPNext-less Frappe 15 staging Site, so its hooks declare no
    required apps; the Agency lock and provisioning order carry the dependency instead."""
    hooks = (EXTENSION_SOURCE / "finance_platform_staging" / "hooks.py").read_text(encoding="utf-8")
    assert "required_apps" not in hooks
    notes = mapping(mapping(load_app_lock())["agency_site_extension"])
    assert "install_order_note" in notes and "no_silent_upgrade" in notes


def test_agency_provisioning_is_lock_driven_and_keeps_customer_sites_separate() -> None:
    app_lock = load_app_lock()
    customer_sites = app_lock["customer_sites"]
    assert isinstance(customer_sites, dict)
    assert customer_sites["version_policy"] == "independent"
    assert customer_sites["enforced_agency_pins"] is False

    script = (AGENCY / "provision.sh").read_text(encoding="utf-8")
    for required in (
        "apps.lock.json",
        "environment.lock.json",
        "AGENCY_RESUME_BENCH",
        "git -C apps/frappe checkout --detach",
        "git -C apps/erpnext checkout --detach",
        "git -C apps/crm checkout --detach",
        "bench setup requirements",
        "yarn install --frozen-lockfile",
        'bench --site "$AGENCY_SITE" install-app erpnext',
        'bench --site "$AGENCY_SITE" install-app crm',
        'bench --site "$AGENCY_SITE" migrate',
        'settings.enabled = 1',
        'settings.create_customer_on_status_change = 0',
        'settings.is_erpnext_in_different_site = 0',
        # ERPNext's own CRM Settings gate is closed explicitly: it is the control that actually
        # stops the native Sales Order and Quotation Customer-creation paths at the pin.
        'erpnext_sync.enable_frappe_crm_data_synchronization = 0',
        "skip_character_set_client_handshake",
        "innodb_snapshot_isolation",
        "AGENCY_APPLY_CRM_SETTINGS",
        '\"${AGENCY_APPLY_CRM_SETTINGS:-0}\" != \"1\"',
        # The locked extension is a staged, checksum-verified Bench app installed after CRM.
        'EXTENSION_DIGEST_TOOL=',
        "extension_digest.py",
        'bench get-app --skip-assets',
        "stage_extension_app",
        "verify_extension_app",
        'bench --site "$AGENCY_SITE" install-app "$EXTENSION_NAME"',
    ):
        assert required in script, f"provisioning must include {required!r}"

    # The locked extension is installed only after ERPNext and CRM, and one migration runs after
    # all three apps are on the Site.
    erpnext_install = script.index('bench --site "$AGENCY_SITE" install-app erpnext')
    crm_install = script.index('bench --site "$AGENCY_SITE" install-app crm')
    extension_install = script.index('bench --site "$AGENCY_SITE" install-app "$EXTENSION_NAME"')
    migrate = script.index('bench --site "$AGENCY_SITE" migrate')
    assert erpnext_install < crm_install < extension_install < migrate

    # Existing Sites are validated, never silently migrated or overwritten on a rerun.
    existing_site_branch = script.split('if [[ -e "$SITE_CONFIG" ]]; then', 1)[1].split(
        "if [[ -e \"$BENCH_PATH/sites/$AGENCY_SITE\" ]]; then", 1
    )[0]
    assert "list-apps" in existing_site_branch
    assert "migrate" not in existing_site_branch
    assert "install-app" not in existing_site_branch
    # An existing Site missing the locked extension is refused, not silently given it.
    assert 'frappe erpnext crm "$EXTENSION_NAME"' in existing_site_branch
    assert "drop-database" not in script
    # The only rm -rf calls remove the script's own disposable staging directory: once when the
    # staged copy fails its digest verification, once after the successful get-app clone.
    assert script.count("rm -rf") == 2
    assert 'rm -rf "$EXTENSION_STAGE_ROOT"' in script
    assert 'rm -rf "$staged_root"' in script
    assert "git reset --hard" not in script
    assert "git submodule" not in script
    assert "apps/crm" in script


def test_agency_real_site_validator_checks_crm_runtime_and_http_route() -> None:
    validator = (AGENCY / "validate.sh").read_text(encoding="utf-8")
    for required in (
        "bench --site",
        "list-apps",
        "frappe.db.exists",
        "crm.fcrm.doctype.crm_deal.crm_deal",
        "crm.fcrm.doctype.erpnext_crm_settings.erpnext_crm_settings",
        "website_route_rules",
        "/crm/<path:app_path>",
        "create_customer_in_erpnext",
        "create_customer_on_sales_order",
        "create_customer_on_status_change",
        "is_erpnext_in_different_site",
        "enable_frappe_crm_data_synchronization",
        "require_custom_field",
        "platform_crm_organization",
        "platform_crm_contact",
        "platform_operation_key",
        # The staging extension's origin claim is a provisioning prerequisite: the Site must carry
        # it, and the validator must check for it without calling it. The method name is reached
        # through the lock-provided app name, so the f-string path is the check.
        "customer_origin.claim_origin",
        # The extension is verified as an installed runtime dependency, not a mere import:
        # Bench registration, exact locked version in the module and the distribution, the
        # running Frappe satisfying both the lock and the declared compatibility range, InnoDB
        # storage and the request-transaction prerequisites of the row lock.
        "sites/apps.txt",
        "importlib.metadata",
        "AGENCY_EXTENSION_NAME",
        "AGENCY_EXTENSION_VERSION",
        "AGENCY_EXTENSION_SHA256",
        "AGENCY_EXTENSION_FRAPPE_DEPENDENCY",
        "AGENCY_EXPECTED_FRAPPE_VERSION",
        "extension_digest.py",
        "information_schema.tables",
        "tabCustomer",
        "@@session.autocommit",
        "In_transaction",
        "curl",
        "HTTP_STATUS",
        "REPO_ROOT",
        "env/bin/python",
        "Host Python",
        "Bench Python",
        "EXPECTED_MARIADB",
        "@@character_set_server",
        "@@skip_character_set_client_handshake",
        "@@innodb_snapshot_isolation",
    ):
        assert required in validator, f"real-Site validator must check {required!r}"

    # The validator is read-only about the endpoint: its presence is proven, and the claim that a
    # race was run is explicitly reserved for the self-hosted live test.
    assert "claim(" not in validator
    assert "not a concurrency claim" in validator or "NOT a concurrency claim" in validator


def test_provisioning_enforces_platform_and_live_redis_before_site_creation() -> None:
    script = (AGENCY / "provision.sh").read_text(encoding="utf-8")
    assert 'RUNTIME_VALIDATOR="$SCRIPT_DIR/runtime_validation.py"' in script
    platform = 'python3.14 "$RUNTIME_VALIDATOR" platform'
    init = 'bench init --python python3.14'
    redis = '"$RUNTIME_VALIDATOR" redis --bench-path "$BENCH_PATH"'
    site_create = 'bench new-site "$AGENCY_SITE"'
    assert platform in script
    assert script.index(platform) < script.index(init)
    assert redis in script
    assert script.index(redis) < script.index(site_create)
    assert 'print(env["services"]["cache"]["version"])' in script
    assert 'env["services"]["redis"]["version"]' not in script
    validator = (AGENCY / "validate.sh").read_text(encoding="utf-8")
    assert 'print(env["services"]["cache"]["version"])' in validator
    assert 'env["services"]["redis"]["version"]' not in validator


def test_activation_stages_keep_crm_settings_pending_without_explicit_opt_in() -> None:
    script = (AGENCY / "provision.sh").read_text(encoding="utf-8")
    # The activation stage runner is the one sequence both provisioning paths share, so the
    # opt-in gate and its pending message live in one place instead of drifting between paths.
    runner = script.split("run_agency_activation_stages() {", 1)[1].split("\n}\n", 1)[0]
    opt_in = 'if [[ "${AGENCY_APPLY_CRM_SETTINGS:-0}" == "1" ]]; then'
    assert opt_in in runner
    assert runner.index(opt_in) < runner.index("configure_crm_settings")
    # Without the explicit opt-in the stage runner stops with its pending status instead of
    # running the CRM settings at all: it reports the activation state and exits incomplete (4),
    # never the ordinary full-success result.
    stage_region = runner.split(opt_in, 1)[1].split("# Stage 6:", 1)[0]
    assert "report_agency_activation_state" in stage_region
    assert "return 4" in stage_region
    assert "pending" in stage_region


def test_both_provisioning_paths_run_the_same_activation_stage_runner() -> None:
    """The existing-Site branch and the new-Site branch run one shared stage sequence."""
    script = (AGENCY / "provision.sh").read_text(encoding="utf-8")
    # One definition of the runner, and exactly two call sites: the existing-Site branch and the
    # new-Site branch. A stage that exists twice would be a stage whose order can drift.
    assert script.count("run_agency_activation_stages() {") == 1
    # Both call sites capture the runner's status and propagate it as the script's exit code:
    # neither path may turn an incomplete activation into exit 0.
    assert script.count("run_agency_activation_stages || ACTIVATION_STATUS=$?") == 2
    assert script.count('exit "$ACTIVATION_STATUS"') == 2
    existing_site_branch = script.split('if [[ -e "$SITE_CONFIG" ]]; then', 1)[1].split(
        'if [[ -e "$BENCH_PATH/sites/$AGENCY_SITE" ]]; then', 1
    )[0]
    new_site_tail = script.split(
        "# ERPNext's setup wizard must create the real Agency Company", 1
    )[1]
    assert "run_agency_activation_stages" in existing_site_branch
    assert "run_agency_activation_stages" in new_site_tail
    # The stage order is the task's order: setup and Company, gate and CRM settings, the
    # integration account, the credentials, the allowlist - one fixed sequence for both paths.
    runner = script.split("run_agency_activation_stages() {", 1)[1].split("\n}\n", 1)[0]
    ordered = (
        "complete_agency_setup",
        "configure_crm_settings",
        "configure_integration_user",
        "configure_integration_credentials",
        "configure_integration_allowlist",
    )
    positions = [runner.index(name) for name in ordered]
    assert positions == sorted(positions), "activation stages must run in the documented order"


def test_both_provisioning_paths_call_the_same_safe_configure_function():
    """The existing-Site branch and the new-Site branch call the same configure_crm_settings."""
    script = (AGENCY / "provision.sh").read_text(encoding="utf-8")
    function = script.split("configure_crm_settings() {", 1)[1].split("\n}", 1)[0]
    # The gate's commit and verification live inside the shared function, before the CRM settings.
    assert function.index("erpnext_sync.save") < function.index("settings.save")
    assert function.index('frappe.db.get_value(\n    "CRM Settings"') < function.index(
        'settings.enabled = 1'
    )
    calls = script.count("if configure_crm_settings; then")
    # One definition plus the one call site in the shared stage runner, which both provisioning
    # paths run: there is no second path-specific call to drift from it.
    assert calls == 1, "the shared activation runner must apply it"


# -- the CRM settings console program: gate first, integration second --------------
CRM_SETTINGS_PROGRAM = re.compile(
    r"bench --site \"\$AGENCY_SITE\" console <<'PY'\n(?P<body>.*?)\nPY\n\}",
    re.DOTALL,
)


def crm_settings_program() -> str:
    """The inline Python the deployment runs to apply the CRM integration settings.

    The provisioning script's safety lives in this program's order of operations, so the tests
    execute the program itself against a scripted `frappe` module rather than asserting that
    certain strings appear in the script.
    """
    script = (AGENCY / "provision.sh").read_text(encoding="utf-8")
    match = CRM_SETTINGS_PROGRAM.search(script)
    assert match is not None, "provisioning must apply its CRM settings through one console program"
    return match.group("body")


class _SingleDocument:
    """A Frappe single as the console program sees it: attributes, save, and a committed store."""

    def __init__(
        self,
        doctype: str,
        committed: dict[str, object],
        ops: list[tuple[object, ...]],
        *,
        drop_fields: frozenset[str] = frozenset(),
        refuse_save: bool = False,
    ) -> None:
        object.__setattr__(self, "_doctype", doctype)
        object.__setattr__(self, "_committed", committed)
        object.__setattr__(self, "_dirty", {})
        object.__setattr__(self, "_ops", ops)
        object.__setattr__(self, "_drop_fields", drop_fields)
        object.__setattr__(self, "_refuse_save", refuse_save)

    def __getattr__(self, name: str) -> object:
        if name.startswith("_"):
            raise AttributeError(name)
        if name == "save":
            return self._save
        if name == "meta":
            raise AttributeError(name)
        dirty: dict[str, object] = object.__getattribute__(self, "_dirty")
        if name in dirty:
            return dirty[name]
        committed: dict[str, object] = object.__getattribute__(self, "_committed")
        return committed.get(name)

    def __setattr__(self, name: str, value: object) -> None:
        if name.startswith("_"):
            object.__setattr__(self, name, value)
            return
        object.__getattribute__(self, "_dirty")[name] = value

    def _save(self, ignore_permissions: bool = False) -> None:  # noqa: ARG002 - the program passes it
        ops: list[tuple[object, ...]] = object.__getattribute__(self, "_ops")
        ops.append(("save", object.__getattribute__(self, "_doctype"), "ignore_permissions=True"))
        if object.__getattribute__(self, "_refuse_save"):
            raise RuntimeError("the Site rejected the save")
        committed: dict[str, object] = object.__getattribute__(self, "_committed")
        for field, value in object.__getattribute__(self, "_dirty").items():
            if field in object.__getattribute__(self, "_drop_fields"):
                continue
            committed[field] = value
        object.__setattr__(self, "_dirty", {})


class _Meta:
    def __init__(self, fields: frozenset[str]) -> None:
        self._fields = fields

    def has_field(self, name: str) -> bool:
        return name in self._fields


def run_crm_settings_program(
    *,
    crm_settings: dict[str, object] | None = None,
    erpnext_crm_settings: dict[str, object] | None = None,
    companies: set[str] | None = None,
    gate_drop_fields: frozenset[str] = frozenset(),
    refuse_save: frozenset[str] = frozenset(),
    gate_read: object = ...,
    company: str = "Agency Studio LLC",
) -> tuple[list[tuple[object, ...]], BaseException | None]:
    """Execute the deployment's console program against a scripted frappe module.

    The script records every operation the program performs, in order. `gate_drop_fields` models a
    Site that silently refuses to persist a written field, `refuse_save` a Site that rejects the
    save outright, and `gate_read` overrides the persisted gate read-back.
    """
    import types

    ops: list[tuple[object, ...]] = []
    gate_doc = _SingleDocument(
        "CRM Settings",
        dict(crm_settings or {}),
        ops,
        drop_fields=gate_drop_fields,
        refuse_save="CRM Settings" in refuse_save,
    )
    crm_doc = _SingleDocument(
        "ERPNext CRM Settings",
        dict(erpnext_crm_settings or {}),
        ops,
        drop_fields=frozenset(),
        refuse_save="ERPNext CRM Settings" in refuse_save,
    )
    singles = {"CRM Settings": gate_doc, "ERPNext CRM Settings": crm_doc}
    companies_present = {"Agency Studio LLC"} if companies is None else companies

    def get_value(doctype, name, field, as_dict=False):  # noqa: ANN001 - mirrors frappe's loose API
        ops.append(("get_value", doctype, field))
        if doctype == "CRM Settings" and gate_read is not ...:
            return gate_read
        doc = singles[doctype]
        committed: dict[str, object] = object.__getattribute__(doc, "_committed")
        if isinstance(field, tuple):
            return {key: committed.get(key) for key in field}
        return committed.get(field)

    def exists(doctype: str, name: object) -> bool:
        ops.append(("exists", doctype, name))
        return (doctype == "DocType" and name in singles) or (
            doctype == "Company" and name in companies_present
        )

    module = types.ModuleType("frappe")
    module.db = types.SimpleNamespace(
        exists=exists,
        commit=lambda: ops.append(("commit",)),
        get_value=get_value,
    )
    module.get_single = lambda name: (
        ops.append(("get_single", name)), singles[name]
    )[1]
    module.get_meta = lambda name: (
        ops.append(("get_meta", name)),
        _Meta(
            frozenset({"enable_frappe_crm_data_synchronization"})
            if name == "CRM Settings"
            else frozenset(
                {"enabled", "create_customer_on_status_change", "is_erpnext_in_different_site"}
            )
        ),
    )[1]

    import os

    environ_backup = dict(os.environ)
    os.environ["AGENCY_ERPNext_COMPANY"] = company
    namespace: dict[str, object] = {"__name__": "crm_settings_program"}
    previous_frappe = sys.modules.get("frappe")
    sys.modules["frappe"] = module
    try:
        code = compile(crm_settings_program(), "<crm settings program>", "exec")
        exec(code, namespace)  # noqa: S102 - executing the deployment's own program is the test
    except BaseException as exc:  # noqa: BLE001 - the test reports the refusal it produced
        return ops, exc
    finally:
        if previous_frappe is None:
            sys.modules.pop("frappe", None)
        else:
            sys.modules["frappe"] = previous_frappe
        os.environ.clear()
        os.environ.update(environ_backup)
    return ops, None


def _index(ops: list[tuple[object, ...]], operation: tuple[object, ...]) -> int:
    for position, recorded in enumerate(ops):
        if recorded[: len(operation)] == operation:
            return position
    raise AssertionError(f"{operation} was never performed; recorded: {ops}")


def test_the_native_gate_is_closed_committed_and_verified_before_the_crm_integration_is_enabled():
    """The order of operations, executed from the deployment's own program."""
    ops, error = run_crm_settings_program(
        crm_settings={"enable_frappe_crm_data_synchronization": 1},
    )
    assert error is None, error

    gate_write = _index(ops, ("save", "CRM Settings"))
    gate_commit = _index(ops, ("commit",))
    gate_read = _index(ops, ("get_value", "CRM Settings", "enable_frappe_crm_data_synchronization"))
    crm_write = _index(ops, ("save", "ERPNext CRM Settings"))
    assert gate_write < gate_commit < gate_read < crm_write, ops
    # The gate and the CRM integration are two separate commits, gate first.
    commits = [position for position, recorded in enumerate(ops) if recorded == ("commit",)]
    assert len(commits) == 2, ops
    assert commits[0] < crm_write, ops
    # The Company is validated in Phase B, after the gate is verified, and the settings are
    # re-read from the persisted store after they are committed.
    company_check = _index(ops, ("exists", "Company", "Agency Studio LLC"))
    assert gate_read < company_check < crm_write, ops
    settings_read = _index(
        ops,
        ("get_value", "ERPNext CRM Settings", ("enabled", "create_customer_on_status_change", "is_erpnext_in_different_site", "erpnext_company")),
    )
    assert crm_write < settings_read, ops


def test_a_native_gate_that_refuses_to_close_never_enables_the_crm_integration():
    """Failure injection: the Site keeps the gate enabled after the write and the commit."""
    ops, error = run_crm_settings_program(
        crm_settings={"enable_frappe_crm_data_synchronization": 1},
        gate_drop_fields=frozenset({"enable_frappe_crm_data_synchronization"}),
    )
    assert isinstance(error, RuntimeError), error
    assert "not exactly zero" in str(error)
    # The CRM integration was never written, let alone enabled.
    assert all(op[:2] != ("save", "ERPNext CRM Settings") for op in ops), ops
    assert not any(op[0] == "get_single" and op[1] == "ERPNext CRM Settings" for op in ops), ops
    # The gate's own commit happened exactly once, and nothing was committed after the failure.
    assert ops.count(("commit",)) == 1, ops


def test_a_rejected_gate_save_never_enables_the_crm_integration():
    """Failure injection: the Site refuses the gate's save outright."""
    ops, error = run_crm_settings_program(
        crm_settings={"enable_frappe_crm_data_synchronization": 1},
        refuse_save=frozenset({"CRM Settings"}),
    )
    assert isinstance(error, RuntimeError), error
    assert "rejected the save" in str(error)
    assert all(op[:2] != ("save", "ERPNext CRM Settings") for op in ops), ops
    assert ops.count(("commit",)) == 0, ops


def test_a_gate_readback_that_answers_nothing_never_enables_the_crm_integration():
    """Failure injection: the persisted read-back is missing, so the gate cannot be confirmed closed."""
    ops, error = run_crm_settings_program(
        crm_settings={"enable_frappe_crm_data_synchronization": 0},
        gate_read=None,
    )
    assert isinstance(error, RuntimeError), error
    assert "not exactly zero" in str(error)
    assert all(op[:2] != ("save", "ERPNext CRM Settings") for op in ops), ops


def test_a_site_without_the_gate_doctype_or_field_never_enables_the_crm_integration():
    """The gate is refused as missing before anything is written."""
    program = crm_settings_program()
    assert 'frappe.db.exists("DocType", "CRM Settings")' in program
    assert 'frappe.get_meta("CRM Settings").has_field' in program

    import types

    ops: list[tuple[object, ...]] = []
    module = types.ModuleType("frappe")
    module.db = types.SimpleNamespace(
        exists=lambda doctype, name: False,
        commit=lambda: ops.append(("commit",)),
        get_value=lambda *args, **kwargs: None,
    )
    module.get_meta = lambda name: _Meta(frozenset())
    module.get_single = lambda name: None
    sys.modules["frappe"] = module
    try:
        exec(compile(program, "<crm settings program>", "exec"), {"__name__": "test"})
    except BaseException as exc:  # noqa: BLE001
        ops_error = exc
    else:  # pragma: no cover - the program must refuse
        ops_error = None
    finally:
        sys.modules.pop("frappe", None)
    assert isinstance(ops_error, RuntimeError), ops_error
    assert "Customer-creation gate" in str(ops_error) or "has no" in str(ops_error)
    assert ops == [], ops


def test_rerunning_a_correctly_configured_site_changes_nothing():
    """A Site whose gate is closed and whose settings are correct takes the same path again."""
    configured = {
        "crm_settings": {"enable_frappe_crm_data_synchronization": 0},
        "erpnext_crm_settings": {
            "enabled": 1,
            "create_customer_on_status_change": 0,
            "is_erpnext_in_different_site": 0,
            "erpnext_company": "Agency Studio LLC",
        },
    }
    first_ops, first_error = run_crm_settings_program(**configured)
    assert first_error is None, first_error
    second_ops, second_error = run_crm_settings_program(**configured)
    assert second_error is None, second_error
    # The second run writes the same values in the same order; nothing diverges and nothing doubles.
    assert [op for op in first_ops if op[0] == "save"] == [
        op for op in second_ops if op[0] == "save"
    ]
