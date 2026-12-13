"""Structural checks on the Agency Site environment lock.

`apps.lock.json` pins three applications. Application commits alone do not make a Bench reproducible:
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
import subprocess
import sys
from pathlib import Path
from typing import Callable

import pytest

ROOT = Path(__file__).resolve().parents[2]
AGENCY = ROOT / "deploy" / "agency-site"
sys.path.insert(0, str(AGENCY))
import runtime_validation as runtime  # noqa: E402  (the Agency validator lives beside the lock)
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
    pinned = {str(app["name"]): str(app["sha"]) for app in apps if isinstance(app, dict)}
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

    apps = expected_application_values()
    env_values = expected_environment_values()
    values = result.stdout.splitlines()
    assert len(values) == 9
    assert values == [
        apps[1],
        apps[3],
        apps[5],
        env_values[0],
        env_values[1],
        env_values[4],
        env_values[5],
        env_values[2],
        env_values[3],
    ]
    # The Redis pin lives under services.cache in the lock; this is the value the runtime check compares.
    assert values[8] == "8.6.10"


def test_provision_script_extracts_every_lock_value_it_needs() -> None:
    """Provisioning resolves the same lock schema, in the order its positional reads expect."""
    body = extraction_block((AGENCY / "provision.sh").read_text(encoding="utf-8"))
    result = run_extraction(body, APP_LOCK_PATH, ENVIRONMENT_LOCK_PATH)
    assert result.returncode == 0, result.stderr

    apps = expected_application_values()
    env_values = expected_environment_values()
    values = result.stdout.splitlines()
    assert len(values) == 12
    assert values == [*apps, *env_values]
    assert values[9] == "8.6.10"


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
    ):
        assert required in script, f"provisioning must include {required!r}"

    # Existing Sites are validated, never silently migrated or overwritten on a rerun.
    existing_site_branch = script.split('if [[ -e "$SITE_CONFIG" ]]; then', 1)[1].split(
        "if [[ -e \"$BENCH_PATH/sites/$AGENCY_SITE\" ]]; then", 1
    )[0]
    assert "list-apps" in existing_site_branch
    assert "migrate" not in existing_site_branch
    assert "install-app" not in existing_site_branch
    assert "drop-database" not in script
    assert "rm -rf" not in script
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


def test_new_site_crm_settings_remain_pending_without_explicit_opt_in() -> None:
    script = (AGENCY / "provision.sh").read_text(encoding="utf-8")
    new_site = script.split("# ERPNext's setup wizard must create the real Agency Company", 1)[1]
    opt_in = 'if [[ "${AGENCY_APPLY_CRM_SETTINGS:-0}" == "1" ]]; then'
    assert opt_in in new_site
    assert new_site.index(opt_in) < new_site.index("configure_crm_settings")
    assert "CRM integration settings remain pending" in new_site
