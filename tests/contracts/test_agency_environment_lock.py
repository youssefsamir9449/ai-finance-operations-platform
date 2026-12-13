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

ROOT = Path(__file__).resolve().parents[2]
AGENCY = ROOT / "deploy" / "agency-site"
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


def test_the_database_and_cache_are_exact_images_with_digests() -> None:
    services = section(load_environment_lock(), "services")
    database = section(services, "database")
    cache = section(services, "cache")

    for name, entry in (("database", database), ("cache", cache)):
        version = str(entry["version"])
        assert EXACT_VERSION.fullmatch(version), f"{name} version must be an exact patch release"
        assert DIGEST.fullmatch(str(entry["digest"])), f"{name} must record an image digest"
        image = str(entry["image"])
        assert image.endswith(version) or image.endswith(f"{version}-alpine"), (
            f"{name} image tag must carry the pinned version"
        )
        assert str(entry["supported_range"]).split(":")[0].strip(), f"{name} must record why the line is supported"
        assert entry["supported_range_source"], f"{name} must name the source of the supported range"
        assert entry["verified_at"] and entry["verification"]

    assert str(database["supported_range_source"]).find(str(section(section(load_app_lock(), "bench"), "frappe")["sha"])) >= 0
    platforms = database["platform_digests"]
    assert isinstance(platforms, dict) and platforms
    for digest in platforms.values():
        assert DIGEST.fullmatch(str(digest))
    config = database["required_config"]
    assert isinstance(config, dict)
    assert config["character_set_server"] == "utf8mb4"
    assert config["collation_server"] == "utf8mb4_unicode_ci"
    assert config["innodb_snapshot_isolation"] == "OFF"
    cache_services = cache["services"]
    assert isinstance(cache_services, list)
    assert "redis-cache" in cache_services and "redis-queue" in cache_services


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
        "create_customer_on_status_change",
        "is_erpnext_in_different_site",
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
