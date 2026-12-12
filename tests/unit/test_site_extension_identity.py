"""The Site app's own logic, without a Frappe bench.

A fake ``frappe`` module stands in for the framework so the app's rules - key derivation, tuple
verification, the reservation protocol, authorization, payload validation, the backfill's refusal -
can be tested here. What that cannot show is the property the app exists for: two independent
transactions committing two invoices with the same identity. That needs a real database, and those
tests are gated in `tests/integration/test_purchase_invoice_identity_concurrency.py`.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

APP_ROOT = Path(__file__).resolve().parents[2] / "site_extension"
PACKAGE = APP_ROOT / "finance_platform_erpnext"


# -- a small stand-in for the framework --------------------------------
class ValidationError(Exception):
    pass


class PermissionError_(Exception):
    pass


class FakeDB:
    db_type = "mariadb"

    def __init__(self) -> None:
        self.tables: dict[str, dict[str, dict]] = {}
        self.savepoints: list[str] = []
        self.rollbacks: list[str | None] = []
        self.released: list[str] = []
        self.hide_once: set[str] = set()
        self.hide_always: set[str] = set()
        self.fail_insert: str | None = None
        self.events: list[tuple[str, Any]] = []
        self.get_value_calls: list[dict[str, Any]] = []
        self.exists_calls: list[tuple[str, Any]] = []
        self.sql_queries: list[str] = []
        self.database_version = "10.11.8-MariaDB"
        self.transaction_isolation = "REPEATABLE-READ"
        self.snapshot_isolation = "OFF"
        self.snapshot_inspection_error = False

    def table(self, doctype: str) -> dict[str, dict]:
        return self.tables.setdefault(doctype, {})

    def savepoint(self, name: str) -> None:
        self.savepoints.append(name)
        self.events.append(("savepoint", name))

    def rollback(self, *, save_point: str | None = None) -> None:
        self.rollbacks.append(save_point)
        self.events.append(("rollback", save_point))

    def release_savepoint(self, name: str) -> None:
        self.released.append(name)

    def get_value(self, doctype, name, fields=None, as_dict=False, **kwargs):
        self.get_value_calls.append(
            {"doctype": doctype, "name": name, "for_update": kwargs.get("for_update", False)}
        )
        self.events.append(("get_value", kwargs.get("for_update", False)))
        if isinstance(name, dict):
            row = next(
                (candidate for candidate in self.table(doctype).values()
                 if all(candidate.get(key) == value for key, value in name.items())),
                None,
            )
        else:
            row = self.table(doctype).get(name)
        if row is None or (isinstance(name, str) and (
            name in self.hide_once or name in self.hide_always
        )):
            if isinstance(name, str):
                self.hide_once.discard(name)
            return None
        if as_dict:
            return {field: row.get(field) for field in (fields or row)}
        if isinstance(fields, str):
            return row.get(fields)
        return [row.get(field) for field in (fields or row)]

    def exists(self, doctype, name=None, *args, **kwargs) -> bool:
        self.exists_calls.append((doctype, name))
        if isinstance(name, dict):
            return any(
                all(row.get(key) == value for key, value in name.items())
                for row in self.table(doctype).values()
            )
        return name in self.table(doctype)

    def get_table_columns(self, doctype: str) -> list[str]:
        if doctype == "Finance Platform Purchase Invoice Identity":
            return [
                "name", "reservation_key", "identity_tuple", "company",
                "bill_no", "supplier", "purchase_invoice",
            ]
        if doctype == "Patch Log":
            return ["name", "patch", "skipped"]
        return list(self.table(doctype).keys())

    def sql(self, query, values=None, as_dict=False, **kwargs):
        normalized = " ".join(str(query).upper().split())
        self.sql_queries.append(normalized)
        if "KEY_COLUMN_USAGE" in normalized:
            return [{"column_name": "name"}]
        if "SELECT VERSION()" in normalized:
            return [{"database_version": self.database_version}]
        if "@@TX_ISOLATION" in normalized or "@@TRANSACTION_ISOLATION" in normalized:
            return [{"transaction_isolation": self.transaction_isolation}]
        if "@@SESSION.INNODB_SNAPSHOT_ISOLATION" in normalized:
            if self.snapshot_inspection_error:
                raise RuntimeError("snapshot isolation inspection denied")
            if self.snapshot_isolation is None:
                return []
            return [{"innodb_snapshot_isolation": self.snapshot_isolation}]
        if "CURRENT_SETTING('SERVER_VERSION')" in normalized:
            return [{"database_version": "15.6", "transaction_isolation": "read committed"}]
        raise AssertionError(f"unexpected capability SQL: {query}")

    def get_all(self, doctype, filters=None, fields=None, **kwargs):
        rows = list(self.table(doctype).values())
        for key, value in (filters or {}).items():
            if isinstance(value, list) and len(value) == 2 and value[0] == "is" and value[1] == "set":
                rows = [row for row in rows if row.get(key)]
            else:
                rows = [row for row in rows if row.get(key) == value]
        # Paging is honoured: the backfill pages until a short page, so a fake that ignored the
        # window would loop forever.
        start = int(kwargs.get("limit_start") or 0)
        length = int(kwargs.get("limit_page_length") or 20)
        rows = rows[start : start + length]
        return [{field: row.get(field) for field in (fields or row)} for row in rows]


class FakeDocument:
    def __init__(self, frappe_module, data):
        self._frappe = frappe_module
        self._data = dict(data)
        self.doctype = self._data.get("doctype")
        self.name = self._data.get("name")
        self.docstatus = self._data.get("docstatus", 0)

    def get(self, key, default=None):
        return self._data.get(key, default)

    def __getattr__(self, item):
        try:
            return self._data[item]
        except KeyError as exc:  # pragma: no cover - attribute errors are not the point
            raise AttributeError(item) from exc

    def insert(self, ignore_permissions: bool = False):
        db = self._frappe.db
        if self.doctype == "Purchase Invoice":
            if not self.name:
                self.name = f"PI-{len(db.table('Purchase Invoice')) + 1:04d}"
                self._data["name"] = self.name
            self._frappe.modules["identity"].reserve_on_validate(self)
            db.table("Purchase Invoice")[self.name] = {**self._data, "docstatus": 0}
            return self
        if self.doctype == self._frappe.modules["identity"].DOCTYPE:
            name = self._data.get("reservation_key")
            if name in db.table(self.doctype):
                raise self._frappe.DuplicateEntryError(self.doctype, name, "duplicate primary key")
            self.name = name
            self._data["name"] = name
            db.table(self.doctype)[name] = dict(self._data)
            return self
        db.table(self.doctype)[self.name or "row"] = dict(self._data)
        return self


def build_frappe() -> types.ModuleType:
    frappe = types.ModuleType("frappe")
    frappe.db = FakeDB()
    frappe.__version__ = "15.130.1"
    frappe.conf = {}
    frappe.session = SimpleNamespace(user="")
    frappe.ValidationError = ValidationError
    frappe.PermissionError = PermissionError_
    frappe.DuplicateEntryError = type("DuplicateEntryError", (NameError,), {})
    frappe.whitelist = lambda *args, **kwargs: (lambda fn: fn)
    frappe.modules = {}
    frappe.get_hooks = lambda hook, default=None: (
        {"Purchase Invoice": {"validate": ["finance_platform_erpnext.identity.reserve_on_validate"]}}
        if hook == "doc_events" else default
    )
    frappe.get_attr = lambda path: (
        frappe.modules["identity"].reserve_on_validate
        if path == "finance_platform_erpnext.identity.reserve_on_validate" and "identity" in frappe.modules
        else None
    )
    frappe.log_error = lambda **kwargs: None

    def throw(message, **kwargs):
        raise ValidationError(message)

    frappe.throw = throw

    def get_doc(arg, *args, **kwargs):
        if isinstance(arg, dict):
            return FakeDocument(frappe, arg)
        doctype, name = arg, args[0] if args else kwargs.get("name")
        row = frappe.db.table(doctype).get(name)
        if row is None:
            raise ValidationError(f"{doctype} {name} does not exist")
        document = FakeDocument(frappe, row)
        if doctype == "User":
            document.roles = [SimpleNamespace(role=role) for role in row.get("roles", [])]
        return document

    frappe.get_doc = get_doc
    frappe.get_all = lambda doctype, **kwargs: frappe.db.get_all(doctype, **kwargs)
    reservation_fields = [
        SimpleNamespace(fieldname="reservation_key", fieldtype="Data", unique=1, reqd=1, length=64),
        *[
            SimpleNamespace(fieldname=name, fieldtype="Data", unique=0, reqd=1, length=140)
            for name in ("identity_tuple", "company", "bill_no", "supplier", "purchase_invoice")
        ],
    ]
    frappe.get_meta = lambda doctype: SimpleNamespace(
        autoname="field:reservation_key", fields=reservation_fields
    )
    frappe.db.table("DocType")["Finance Platform Purchase Invoice Identity"] = {
        "name": "Finance Platform Purchase Invoice Identity"
    }
    frappe.db.table("DocType")["Patch Log"] = {"name": "Patch Log"}
    patch_name = "finance_platform_erpnext.patches.v1_0.backfill_purchase_invoice_identities"
    frappe.db.table("Patch Log")[patch_name] = {
        "name": patch_name, "patch": patch_name, "skipped": 0
    }
    frappe.parse_json = json.loads
    return frappe


@pytest.fixture()
def app(monkeypatch):
    """Import the app's modules against a fresh fake framework."""
    frappe = build_frappe()
    monkeypatch.setitem(sys.modules, "frappe", frappe)
    for name in [key for key in sys.modules if key.startswith("finance_platform_erpnext")]:
        monkeypatch.delitem(sys.modules, name)
    spec = importlib.util.spec_from_file_location(
        "finance_platform_erpnext",
        PACKAGE / "__init__.py",
        submodule_search_locations=[str(PACKAGE)],
    )
    package = importlib.util.module_from_spec(spec)
    sys.modules["finance_platform_erpnext"] = package
    spec.loader.exec_module(package)

    import finance_platform_erpnext.api as api
    import finance_platform_erpnext.guard as guard
    import finance_platform_erpnext.identity as identity

    frappe.modules = {"identity": identity}
    configure(frappe)
    return SimpleNamespace(frappe=frappe, api=api, guard=guard, identity=identity)


def configure(frappe, **overrides):
    frappe.conf["finance_platform_purchase_invoice"] = {
        "integration_user": "finplat-integration@example.test",
        "match_role": "Finance Purchase Invoice Matcher",
        "ensure_role": "Finance Purchase Invoice Creator",
        "companies": ["Acme Trading LLC"],
        **overrides,
    }
    frappe.session.user = "finplat-integration@example.test"
    frappe.db.table("User")["finplat-integration@example.test"] = {
        "name": "finplat-integration@example.test",
        "roles": ["Finance Purchase Invoice Matcher", "Finance Purchase Invoice Creator"],
    }


# -- the identity key --------------------------------------------------
def test_the_key_is_a_deterministic_sha256(app):
    key = app.identity.identity_key("Acme Trading LLC", "INV-1", "SUP-1")
    assert len(key) == 64 and all(ch in "0123456789abcdef" for ch in key)
    assert key == app.identity.identity_key("Acme Trading LLC", "INV-1", "SUP-1")


def test_the_serialisation_cannot_confuse_two_different_tuples(app):
    # Length prefixes: ("ab", "c") and ("a", "bc") are different identities, not one string.
    assert app.identity.canonical_identity("ab", "c", "S") != app.identity.canonical_identity("a", "bc", "S")
    assert app.identity.identity_key("ab", "c", "S") != app.identity.identity_key("a", "bc", "S")


def test_the_identity_is_never_normalised(app):
    base = app.identity.identity_key("Acme Trading LLC", "INV-1", "SUP-1")
    assert app.identity.identity_key("Acme Trading LLC ", "INV-1", "SUP-1") != base
    assert app.identity.identity_key("Acme Trading LLC", "inv-1", "SUP-1") != base
    assert app.identity.identity_key("Acme Trading LLC", "INV-1", "sup-1") != base


@pytest.mark.parametrize("values", [("", "INV-1", "SUP-1"), ("Acme", None, "SUP-1"), ("Acme", "INV-1", 17)])
def test_an_incomplete_identity_has_no_key(app, values):
    with pytest.raises(app.identity.IdentityIncomplete):
        app.identity.identity_key(*values)


# -- the reservation protocol -----------------------------------------
def test_the_first_claim_creates_the_reservation(app):
    owner, created = app.identity.claim(
        company="Acme Trading LLC", bill_no="INV-1", supplier="SUP-1", purchase_invoice="PI-0001"
    )
    assert (owner, created) == ("PI-0001", True)
    key = app.identity.identity_key("Acme Trading LLC", "INV-1", "SUP-1")
    row = app.frappe.db.table(app.identity.DOCTYPE)[key]
    assert row["purchase_invoice"] == "PI-0001"
    assert row["identity_tuple"] == app.identity.canonical_identity("Acme Trading LLC", "INV-1", "SUP-1")


def test_the_owning_invoice_may_claim_again_without_a_second_row(app):
    for _ in range(2):
        owner, created = app.identity.claim(
            company="Acme Trading LLC", bill_no="INV-1", supplier="SUP-1", purchase_invoice="PI-0001"
        )
    assert (owner, created) == ("PI-0001", False)
    assert len(app.frappe.db.table(app.identity.DOCTYPE)) == 1


def test_another_invoice_cannot_claim_a_reserved_identity(app):
    app.identity.claim(
        company="Acme Trading LLC", bill_no="INV-1", supplier="SUP-1", purchase_invoice="PI-0001"
    )
    with pytest.raises(app.identity.IdentityConflict) as raised:
        app.identity.claim(
            company="Acme Trading LLC", bill_no="INV-1", supplier="SUP-1", purchase_invoice="PI-0002"
        )
    assert raised.value.owner == "PI-0001"
    assert len(app.frappe.db.table(app.identity.DOCTYPE)) == 1


def test_a_lost_race_is_rolled_back_to_its_savepoint_and_read_again(app):
    """The database rejects the second insert; the loser recovers and reports the winner."""
    key = app.identity.identity_key("Acme Trading LLC", "INV-1", "SUP-1")
    app.frappe.db.hide_once.add(key)  # this transaction's read did not see the committed row
    app.frappe.db.table(app.identity.DOCTYPE)[key] = {
        "name": key,
        "reservation_key": key,
        "identity_tuple": app.identity.canonical_identity("Acme Trading LLC", "INV-1", "SUP-1"),
        "company": "Acme Trading LLC",
        "bill_no": "INV-1",
        "supplier": "SUP-1",
        "purchase_invoice": "PI-0001",
    }
    with pytest.raises(app.identity.IdentityConflict) as raised:
        app.identity.claim(
            company="Acme Trading LLC", bill_no="INV-1", supplier="SUP-1", purchase_invoice="PI-0002"
        )
    assert raised.value.owner == "PI-0001"
    assert app.frappe.db.rollbacks == [app.frappe.db.savepoints[0]]
    assert app.frappe.db.get_value_calls[-1]["for_update"] is True
    assert app.frappe.db.events[-2:] == [
        ("rollback", app.frappe.db.savepoints[0]),
        ("get_value", True),
    ]
    assert len(app.frappe.db.table(app.identity.DOCTYPE)) == 1


def test_duplicate_recovery_fails_closed_when_the_winner_row_is_missing(app):
    key = app.identity.identity_key("Acme Trading LLC", "INV-1", "SUP-1")
    app.frappe.db.table(app.identity.DOCTYPE)[key] = {
        "name": key,
        "reservation_key": key,
        "identity_tuple": app.identity.canonical_identity("Acme Trading LLC", "INV-1", "SUP-1"),
        "company": "Acme Trading LLC",
        "bill_no": "INV-1",
        "supplier": "SUP-1",
        "purchase_invoice": "PI-0001",
    }
    app.frappe.db.hide_once.add(key)
    app.frappe.db.hide_always.add(key)
    with pytest.raises(app.identity.ReservationCorrupt, match="disappeared"):
        app.identity.claim(
            company="Acme Trading LLC", bill_no="INV-1", supplier="SUP-1", purchase_invoice="PI-0002"
        )
    assert app.frappe.db.get_value_calls[-1]["for_update"] is True


def test_a_reservation_whose_stored_tuple_does_not_match_its_key_fails_closed(app):
    key = app.identity.identity_key("Acme Trading LLC", "INV-1", "SUP-1")
    app.frappe.db.table(app.identity.DOCTYPE)[key] = {
        "name": key,
        "reservation_key": key,
        "identity_tuple": app.identity.canonical_identity("Acme Trading LLC", "INV-9", "SUP-1"),
        "company": "Acme Trading LLC",
        "bill_no": "INV-1",
        "supplier": "SUP-1",
        "purchase_invoice": "PI-0001",
    }
    with pytest.raises(app.identity.ReservationCorrupt):
        app.identity.claim(
            company="Acme Trading LLC", bill_no="INV-1", supplier="SUP-1", purchase_invoice="PI-0002"
        )


def test_a_reservation_without_an_owner_fails_closed(app):
    key = app.identity.identity_key("Acme Trading LLC", "INV-1", "SUP-1")
    app.frappe.db.table(app.identity.DOCTYPE)[key] = {
        "name": key,
        "reservation_key": key,
        "identity_tuple": app.identity.canonical_identity("Acme Trading LLC", "INV-1", "SUP-1"),
        "company": "Acme Trading LLC",
        "bill_no": "INV-1",
        "supplier": "SUP-1",
        "purchase_invoice": None,
    }
    with pytest.raises(app.identity.ReservationCorrupt):
        app.identity.claim(
            company="Acme Trading LLC", bill_no="INV-1", supplier="SUP-1", purchase_invoice="PI-0002"
        )


# -- the lifecycle hook ------------------------------------------------
def test_the_hook_reserves_a_complete_identity(app):
    document = app.frappe.get_doc(
        {
            "doctype": "Purchase Invoice",
            "name": "PI-0001",
            "company": "Acme Trading LLC",
            "bill_no": "INV-1",
            "supplier": "SUP-1",
        }
    )
    app.identity.reserve_on_validate(document)
    assert len(app.frappe.db.table(app.identity.DOCTYPE)) == 1


@pytest.mark.parametrize(
    "missing",
    [{"bill_no": ""}, {"bill_no": None}, {"supplier": ""}, {"company": ""}],
)
def test_the_hook_skips_an_incomplete_identity(app, missing):
    document = app.frappe.get_doc(
        {
            "doctype": "Purchase Invoice",
            "name": "PI-0001",
            "company": "Acme Trading LLC",
            "bill_no": "INV-1",
            "supplier": "SUP-1",
            **missing,
        }
    )
    app.identity.reserve_on_validate(document)
    assert app.frappe.db.table(app.identity.DOCTYPE) == {}


def test_the_hook_refuses_a_second_invoice_with_the_same_identity(app):
    first = app.frappe.get_doc(
        {
            "doctype": "Purchase Invoice",
            "name": "PI-0001",
            "company": "Acme Trading LLC",
            "bill_no": "INV-1",
            "supplier": "SUP-1",
        }
    )
    app.identity.reserve_on_validate(first)
    second = app.frappe.get_doc(
        {
            "doctype": "Purchase Invoice",
            "name": "PI-0002",
            "company": "Acme Trading LLC",
            "bill_no": "INV-1",
            "supplier": "SUP-1",
        }
    )
    with pytest.raises(ValidationError):
        app.identity.reserve_on_validate(second)


def test_the_hook_keeps_the_previous_identity_when_an_invoice_changes_its_own(app):
    first = app.frappe.get_doc(
        {
            "doctype": "Purchase Invoice",
            "name": "PI-0001",
            "company": "Acme Trading LLC",
            "bill_no": "INV-1",
            "supplier": "SUP-1",
        }
    )
    app.identity.reserve_on_validate(first)
    changed = app.frappe.get_doc(
        {
            "doctype": "Purchase Invoice",
            "name": "PI-0001",
            "company": "Acme Trading LLC",
            "bill_no": "INV-2",
            "supplier": "SUP-1",
        }
    )
    app.identity.reserve_on_validate(changed)
    assert len(app.frappe.db.table(app.identity.DOCTYPE)) == 2
    # The old identity stays reserved by the same invoice and is not free for anyone else.
    with pytest.raises(app.identity.IdentityConflict):
        app.identity.claim(
            company="Acme Trading LLC", bill_no="INV-1", supplier="SUP-1", purchase_invoice="PI-0002"
        )


# -- the app's structure ----------------------------------------------
def test_the_doctype_is_named_by_the_reservation_key_and_is_read_only():
    payload = json.loads(
        (PACKAGE / "finance_platform" / "doctype" / "finance_platform_purchase_invoice_identity"
         / "finance_platform_purchase_invoice_identity.json").read_text()
    )
    assert payload["name"] == "Finance Platform Purchase Invoice Identity"
    assert payload["autoname"] == "field:reservation_key"
    assert payload["module"] == "Finance Platform"
    key = next(field for field in payload["fields"] if field["fieldname"] == "reservation_key")
    assert key["unique"] == 1 and key["reqd"] == 1
    for permission in payload["permissions"]:
        assert not permission.get("create"), permission
        assert not permission.get("write"), permission
        assert not permission.get("delete"), permission


def test_the_app_declares_one_document_hook_and_no_override():
    hooks = (PACKAGE / "hooks.py").read_text()
    namespace: dict = {}
    exec(compile(hooks, "hooks.py", "exec"), namespace)  # noqa: S102 - the file is ours
    assert set(namespace["doc_events"]) == {"Purchase Invoice"}
    assert set(namespace["doc_events"]["Purchase Invoice"]) == {"validate"}
    assert namespace["doc_events"]["Purchase Invoice"]["validate"].endswith("identity.reserve_on_validate")


def test_the_patch_is_declared_and_its_module_exists():
    declared = [
        line.strip()
        for line in (PACKAGE / "patches.txt").read_text().splitlines()
        if line.strip() and not line.startswith("[")
    ]
    assert declared == ["finance_platform_erpnext.patches.v1_0.backfill_purchase_invoice_identities"]
    module = PACKAGE / "patches" / "v1_0" / "backfill_purchase_invoice_identities.py"
    assert module.is_file()


def test_the_extension_does_not_claim_to_install_itself():
    api_source = (PACKAGE / "api.py").read_text()
    assert "def install" not in api_source
    assert "def remove" not in api_source
    assert "ignore_permissions" not in api_source.split("def ensure_purchase_invoice_draft")[0].split("def find_purchase_invoice_matches")[0]


# -- authorization -----------------------------------------------------
def test_the_configured_principal_and_roles_are_required(app):
    app.guard.require_principal(roles=["Finance Purchase Invoice Matcher"])
    app.frappe.session.user = "someone@example.test"
    with pytest.raises(PermissionError_):
        app.guard.require_principal(roles=["Finance Purchase Invoice Matcher"])


def test_administrator_is_never_an_integration_principal(app):
    app.frappe.session.user = "Administrator"
    with pytest.raises(PermissionError_):
        app.guard.require_principal(roles=["Finance Purchase Invoice Matcher"])


def test_a_missing_role_is_refused(app):
    app.frappe.db.table("User")["finplat-integration@example.test"]["roles"] = [
        "Finance Purchase Invoice Matcher"
    ]
    with pytest.raises(PermissionError_):
        app.guard.require_principal(roles=["Finance Purchase Invoice Creator"])


def test_the_company_allowlist_is_the_only_company_authority(app):
    app.guard.require_company("Acme Trading LLC")
    for company in ("Other Company", "acme trading llc", "", None):
        with pytest.raises(PermissionError_):
            app.guard.require_company(company)


@pytest.mark.parametrize(
    "config",
    [
        {},
        {"integration_user": "", "match_role": "M", "ensure_role": "E", "companies": ["A"]},
        {"integration_user": "u", "match_role": "M", "ensure_role": "E", "companies": []},
        {"integration_user": "u", "match_role": "", "ensure_role": "E", "companies": ["A"]},
    ],
)
def test_a_missing_or_malformed_configuration_authorises_nobody(app, config):
    app.frappe.conf["finance_platform_purchase_invoice"] = config
    with pytest.raises(PermissionError_):
        app.guard.authorized_roles()


# -- the endpoint's payload rules --------------------------------------
def _payload(**overrides):
    document = {
        "company": "Acme Trading LLC",
        "bill_no": "INV-1",
        "supplier": "SUP-1",
        "items": [{"item_code": "WIDGET", "qty": 1, "rate": 100}],
    }
    document.update(overrides)
    return document


def test_the_endpoint_creates_a_draft_and_says_so(app):
    response = app.api.ensure_purchase_invoice_draft(
        company="Acme Trading LLC", bill_no="INV-1", supplier="SUP-1", document=_payload()
    )
    assert response["contract"] == "finance-platform.purchase-invoice-ensure.v1"
    assert response["outcome"] == "created"
    assert response["docstatus"] == 0
    assert response["authorized"] is True
    assert response["identity"] == {"bill_no": "INV-1", "supplier": "SUP-1"}
    assert len(app.frappe.db.table("Purchase Invoice")) == 1


def test_the_endpoint_returns_the_existing_draft_as_an_existing_outcome(app):
    first = app.api.ensure_purchase_invoice_draft(
        company="Acme Trading LLC", bill_no="INV-1", supplier="SUP-1", document=_payload()
    )
    second = app.api.ensure_purchase_invoice_draft(
        company="Acme Trading LLC", bill_no="INV-1", supplier="SUP-1", document=_payload()
    )
    assert second["outcome"] == "existing"
    assert second["name"] == first["name"]
    assert len(app.frappe.db.table("Purchase Invoice")) == 1


@pytest.mark.parametrize(
    "field", ["doctype", "name", "docstatus", "status", "owner", "creation", "amended_from", "parent"]
)
def test_the_endpoint_refuses_a_caller_controlled_lifecycle_field(app, field):
    with pytest.raises(ValidationError):
        app.api.ensure_purchase_invoice_draft(
            company="Acme Trading LLC",
            bill_no="INV-1",
            supplier="SUP-1",
            document=_payload(**{field: "1"}),
        )
    assert app.frappe.db.table("Purchase Invoice") == {}


@pytest.mark.parametrize(
    "overrides",
    [
        {"company": "Other Company"},
        {"bill_no": "INV-2"},
        {"supplier": "SUP-2"},
        {"items": []},
    ],
)
def test_the_endpoint_refuses_a_document_that_contradicts_the_identity(app, overrides):
    with pytest.raises(ValidationError):
        app.api.ensure_purchase_invoice_draft(
            company="Acme Trading LLC", bill_no="INV-1", supplier="SUP-1", document=_payload(**overrides)
        )
    assert app.frappe.db.table("Purchase Invoice") == {}


def test_the_endpoint_refuses_an_unallowlisted_company_before_anything_is_written(app):
    with pytest.raises(PermissionError_):
        app.api.ensure_purchase_invoice_draft(
            company="Other Company", bill_no="INV-1", supplier="SUP-1", document=_payload()
        )
    assert app.frappe.db.table("Purchase Invoice") == {}


def test_the_endpoint_refuses_a_submitted_owner(app):
    app.api.ensure_purchase_invoice_draft(
        company="Acme Trading LLC", bill_no="INV-1", supplier="SUP-1", document=_payload()
    )
    name = next(iter(app.frappe.db.table("Purchase Invoice")))
    app.frappe.db.table("Purchase Invoice")[name]["docstatus"] = 1
    with pytest.raises(ValidationError):
        app.api.ensure_purchase_invoice_draft(
            company="Acme Trading LLC", bill_no="INV-1", supplier="SUP-1", document=_payload()
        )
    assert len(app.frappe.db.table("Purchase Invoice")) == 1


def test_the_endpoint_fails_closed_when_the_owner_no_longer_matches(app):
    app.api.ensure_purchase_invoice_draft(
        company="Acme Trading LLC", bill_no="INV-1", supplier="SUP-1", document=_payload()
    )
    name = next(iter(app.frappe.db.table("Purchase Invoice")))
    app.frappe.db.table("Purchase Invoice")[name]["supplier"] = "SUP-OTHER"
    with pytest.raises(ValidationError):
        app.api.ensure_purchase_invoice_draft(
            company="Acme Trading LLC", bill_no="INV-1", supplier="SUP-1", document=_payload()
        )


def test_the_capability_answer_proves_the_installed_schema_and_backfill(app):
    answer = app.api.purchase_invoice_identity_capability()
    assert answer["contract"] == "finance-platform.purchase-invoice-identity-capability.v3"
    assert answer["ensure_contract"] == "finance-platform.purchase-invoice-ensure.v1"
    assert answer["match_contract"] == "finance-platform.purchase-invoice-match.v2"
    assert answer["identity_doctype"] == "Finance Platform Purchase Invoice Identity"
    assert answer["uniqueness"] == "database primary key of the identity DocType"
    assert answer["frappe_version"] == "15.130.1"
    assert answer["database_version"] == "10.11.8-MariaDB"
    assert answer["innodb_snapshot_isolation"] == "OFF"
    assert answer["runtime_hook_registered"] is True
    assert answer["runtime_hook_handlers"] == ["finance_platform_erpnext.identity.reserve_on_validate"]
    assert answer["identity_primary_key"] == ["name"]
    assert answer["schema_verified"] is True
    assert answer["backfill_completed"] is True
    assert answer["backfill_coverage_verified"] is True
    assert answer["backfill_invoice_count"] == 0
    assert answer["backfill_reservation_count"] == 0
    assert answer["ready"] is True


def test_capability_accepts_the_documented_frappe_16_mariadb_minimum(app):
    app.frappe.__version__ = "16.63.0"

    def version_16_sql(query, *args, **kwargs):
        normalized = " ".join(str(query).upper().split())
        if "KEY_COLUMN_USAGE" in normalized:
            return [{"column_name": "name"}]
        if "SELECT VERSION()" in normalized:
            return [{"database_version": "11.8.2-MariaDB"}]
        if "@@TRANSACTION_ISOLATION" in normalized:
            return [{"transaction_isolation": "REPEATABLE-READ"}]
        if "@@SESSION.INNODB_SNAPSHOT_ISOLATION" in normalized:
            return [{"innodb_snapshot_isolation": "OFF"}]
        raise AssertionError(f"unexpected capability SQL: {query}")

    app.frappe.db.sql = version_16_sql
    answer = app.api.purchase_invoice_identity_capability()
    assert answer["frappe_version"] == "16.63.0"
    assert answer["database_version"] == "11.8.2-MariaDB"
    assert answer["innodb_snapshot_isolation"] == "OFF"
    assert answer["ready"] is True


def test_capability_refuses_a_current_invoice_missing_its_reservation(app):
    _invoice(app, "PI-0001")
    with pytest.raises(ValidationError, match="missing its verified identity reservation"):
        app.api.purchase_invoice_identity_capability()


def test_capability_rechecks_coverage_even_when_the_patch_log_is_stale_after_uninstall(app):
    _invoice(app, "PI-0001")
    _patch(app).execute()
    app.frappe.db.table(app.identity.DOCTYPE).clear()
    # Patch Log is still present, but the app's DocType table was removed and recreated empty.
    with pytest.raises(ValidationError, match="missing its verified identity reservation"):
        app.api.purchase_invoice_identity_capability()


def test_capability_counts_backfilled_identities_and_allows_historical_reservations(app):
    _invoice(app, "PI-0001")
    _patch(app).execute()
    app.identity.claim(
        company="Acme Trading LLC",
        bill_no="INV-2",
        supplier="SUP-1",
        purchase_invoice="PI-0001",
    )
    app.frappe.db.table("Purchase Invoice")["PI-0001"]["bill_no"] = "INV-2"
    answer = app.api.purchase_invoice_identity_capability()
    assert answer["backfill_invoice_count"] == 1
    assert answer["backfill_reservation_count"] == 2


def test_capability_refuses_postgres_for_supported_erpnext_versions(app):
    app.frappe.db.db_type = "postgres"
    with pytest.raises(ValidationError, match="ERPNext on Frappe v15/v16 requires the supported MariaDB"):
        app.api.purchase_invoice_identity_capability()


# -- the backfill ------------------------------------------------------
def _invoice(app, name, company="Acme Trading LLC", bill_no="INV-1", supplier="SUP-1"):
    app.frappe.db.table("Purchase Invoice")[name] = {
        "name": name,
        "company": company,
        "bill_no": bill_no,
        "supplier": supplier,
        "docstatus": 1,
    }


def test_the_backfill_reserves_every_complete_identity(app):
    _invoice(app, "PI-0001")
    _invoice(app, "PI-0002", bill_no="INV-2")
    patch = _patch(app)
    patch.execute()
    assert len(app.frappe.db.table(app.identity.DOCTYPE)) == 2


def test_the_backfill_is_idempotent(app):
    _invoice(app, "PI-0001")
    patch = _patch(app)
    patch.execute()
    patch.execute()
    assert len(app.frappe.db.table(app.identity.DOCTYPE)) == 1


def test_the_backfill_refuses_to_pick_a_winner_among_existing_duplicates(app):
    _invoice(app, "PI-0001")
    _invoice(app, "PI-0002")
    patch = _patch(app)
    conflicts = patch._conflicts()
    assert len(conflicts) == 1
    assert conflicts[0]["documents"] == ["PI-0001", "PI-0002"]
    with pytest.raises(ValidationError):
        patch.execute()
    # Nothing was reserved: a half-applied guarantee looks enforced and is not.
    assert app.frappe.db.table(app.identity.DOCTYPE) == {}


def test_the_backfill_leaves_an_incomplete_identity_unreserved(app):
    _invoice(app, "PI-0001", bill_no="")
    patch = _patch(app)
    patch.execute()
    assert app.frappe.db.table(app.identity.DOCTYPE) == {}


def test_the_backfill_fails_closed_on_a_reservation_that_names_another_invoice(app):
    _invoice(app, "PI-0001")
    key = app.identity.identity_key("Acme Trading LLC", "INV-1", "SUP-1")
    app.frappe.db.table(app.identity.DOCTYPE)[key] = {
        "name": key,
        "reservation_key": key,
        "identity_tuple": app.identity.canonical_identity("Acme Trading LLC", "INV-1", "SUP-1"),
        "company": "Acme Trading LLC",
        "bill_no": "INV-1",
        "supplier": "SUP-1",
        "purchase_invoice": "PI-OTHER",
    }
    with pytest.raises(app.identity.ReservationCorrupt):
        _patch(app).execute()


def _patch(app):
    path = PACKAGE / "patches" / "v1_0" / "backfill_purchase_invoice_identities.py"
    spec = importlib.util.spec_from_file_location("fp_backfill", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    ("database_version", "expected_variable", "snapshot_state"),
    [
        ("10.6.6-MariaDB", "TX_ISOLATION", "not_available"),
        ("10.11.8-MariaDB", "TX_ISOLATION", "OFF"),
        ("11.0.6-MariaDB", "TX_ISOLATION", "OFF"),
        ("11.1.5-MariaDB", "TRANSACTION_ISOLATION", "OFF"),
        ("11.8.1-MariaDB", "TRANSACTION_ISOLATION", "OFF"),
    ],
)
def test_mariadb_version_selects_the_supported_isolation_variable_and_returns_its_value(
    app, database_version, expected_variable, snapshot_state
):
    app.frappe.db.database_version = database_version
    app.frappe.db.sql_queries.clear()
    answer = app.api.purchase_invoice_identity_capability()
    isolation_queries = [
        query for query in app.frappe.db.sql_queries
        if "@@TX_ISOLATION" in query or "@@TRANSACTION_ISOLATION" in query
    ]
    assert len(isolation_queries) == 1
    assert f"@@{expected_variable}" in isolation_queries[0]
    assert answer["transaction_isolation"] == "REPEATABLE-READ"
    assert answer["innodb_snapshot_isolation"] == snapshot_state


def test_snapshot_isolation_on_is_reported_but_capability_is_not_ready(app):
    app.frappe.db.snapshot_isolation = "ON"
    answer = app.api.purchase_invoice_identity_capability()
    assert answer["innodb_snapshot_isolation"] == "ON"
    assert answer["ready"] is False
    assert any("innodb_snapshot_isolation=ON" in item for item in answer["readiness_errors"])


def test_capability_refuses_when_snapshot_isolation_cannot_be_inspected(app):
    app.frappe.db.snapshot_inspection_error = True
    with pytest.raises(RuntimeError, match="snapshot isolation inspection denied"):
        app.api.purchase_invoice_identity_capability()


@pytest.mark.parametrize(
    "runtime_hooks",
    [
        {},
        {"Sales Invoice": {"validate": ["finance_platform_erpnext.identity.reserve_on_validate"]}},
        {"Purchase Invoice": {"before_save": ["finance_platform_erpnext.identity.reserve_on_validate"]}},
        {"Purchase Invoice": {"validate": ["unexpected.handler"]}},
    ],
)
def test_capability_fails_closed_when_runtime_validate_hook_is_missing_or_wrong(app, runtime_hooks):
    app.frappe.get_hooks = lambda hook, default=None: runtime_hooks if hook == "doc_events" else default
    answer = app.api.purchase_invoice_identity_capability()
    assert answer["runtime_hook_registered"] is False
    assert answer["ready"] is False
    assert answer["readiness_errors"]


def test_capability_fails_closed_when_runtime_hook_does_not_resolve_to_the_installed_function(app):
    app.frappe.get_attr = lambda _path: lambda *_args, **_kwargs: None
    answer = app.api.purchase_invoice_identity_capability()
    assert answer["runtime_hook_registered"] is False
    assert answer["ready"] is False


def test_winner_recovery_reads_reservation_and_owner_as_current_locking_reads(app):
    key = app.identity.identity_key("Acme Trading LLC", "INV-1", "SUP-1")
    owner = "PI-WINNER"
    app.frappe.db.table("Purchase Invoice")[owner] = {
        "name": owner, "company": "Acme Trading LLC", "bill_no": "INV-1",
        "supplier": "SUP-1", "docstatus": 0,
    }
    app.frappe.db.table(app.identity.DOCTYPE)[key] = {
        "name": key, "reservation_key": key,
        "identity_tuple": app.identity.canonical_identity("Acme Trading LLC", "INV-1", "SUP-1"),
        "company": "Acme Trading LLC", "bill_no": "INV-1", "supplier": "SUP-1",
        "purchase_invoice": owner,
    }
    conflict = app.identity.IdentityConflict(
        key, owner, company="Acme Trading LLC", bill_no="INV-1", supplier="SUP-1"
    )
    recovered_name, recovered = app.api._recover("Acme Trading LLC", "INV-1", "SUP-1", conflict)
    assert recovered_name == owner
    assert recovered["name"] == owner
    reservation_reads = [call for call in app.frappe.db.get_value_calls if call["doctype"] == app.identity.DOCTYPE]
    owner_reads = [call for call in app.frappe.db.get_value_calls if call["doctype"] == "Purchase Invoice"]
    assert reservation_reads and reservation_reads[-1]["for_update"] is True
    assert owner_reads and owner_reads[-1]["for_update"] is True
    assert ("Purchase Invoice", owner) not in app.frappe.db.exists_calls


def test_winner_recovery_refuses_a_missing_or_non_draft_owner(app):
    key = app.identity.identity_key("Acme Trading LLC", "INV-1", "SUP-1")
    app.frappe.db.table(app.identity.DOCTYPE)[key] = {
        "name": key, "reservation_key": key,
        "identity_tuple": app.identity.canonical_identity("Acme Trading LLC", "INV-1", "SUP-1"),
        "company": "Acme Trading LLC", "bill_no": "INV-1", "supplier": "SUP-1",
        "purchase_invoice": "PI-WINNER",
    }
    conflict = app.identity.IdentityConflict(
        key, "PI-WINNER", company="Acme Trading LLC", bill_no="INV-1", supplier="SUP-1"
    )
    with pytest.raises(ValidationError, match="no longer exists"):
        app.api._recover("Acme Trading LLC", "INV-1", "SUP-1", conflict)
    app.frappe.db.table("Purchase Invoice")["PI-WINNER"] = {
        "name": "PI-WINNER", "company": "Acme Trading LLC", "bill_no": "INV-1",
        "supplier": "SUP-1", "docstatus": 1,
    }
    with pytest.raises(ValidationError, match="not a Draft"):
        app.api._recover("Acme Trading LLC", "INV-1", "SUP-1", conflict)
