"""Validate the bounded result returned by the Site-side complete-read operation.

The Site performs exactly one permission-aware frappe.get_list() call with a fixed 501-row limit.
This module validates the returned envelope and rows; it never paginates, counts separately, or
falls back to ordinary list requests.
"""

from __future__ import annotations

from typing import Any, Mapping, Protocol, Sequence, cast

from finance_platform.integrations.base import MalformedResponse, VerificationError

DEFAULT_MAX_ROWS = 500


class ResultIncomplete(VerificationError):
    """A Site-side complete read could not be validated, so it is not returned."""


class CompleteReader(Protocol):
    def complete_documents(
        self,
        doctype: str,
        filters: Sequence[Sequence[Any]],
        *,
        fields: Sequence[str],
        operation: str,
    ) -> Any:
        ...


def _refuse(operation: str, message: str) -> ResultIncomplete:
    return ResultIncomplete(f"{operation}: {message}")


def read_complete(
    reader: CompleteReader,
    *,
    doctype: str,
    filters: Sequence[Sequence[Any]],
    fields: Sequence[str],
    operation: str,
    identity: str = "name",
    order_by: str = "name asc",
) -> list[dict[str, Any]]:
    """Ask the Site for one bounded complete set, or refuse."""
    # The annotation is the contract; this checks the value a caller actually passed.
    if not isinstance(cast("object", doctype), str) or not doctype.strip():
        raise _refuse(operation, "no DocType was named")
    if not isinstance(cast("object", fields), (list, tuple)) or not fields or not all(
        isinstance(field, str) and field.strip()
        for field in cast("Sequence[object]", fields)
    ):
        raise _refuse(operation, "requested fields are malformed")
    if identity != "name" or identity not in fields:
        raise _refuse(operation, "the name identity field must be requested")
    if order_by != "name asc":
        raise _refuse(operation, "complete agency reads use deterministic name asc ordering")
    if len(set(fields)) != len(fields):
        raise _refuse(operation, "requested fields contain duplicates")

    try:
        result = reader.complete_documents(
            doctype,
            filters,
            fields=list(fields),
            operation=operation,
        )
    except MalformedResponse as exc:
        raise _refuse(operation, f"the Site-side complete-read response was malformed: {exc}") from exc
    except ResultIncomplete:
        raise
    if not isinstance(result, list):
        raise _refuse(operation, f"the Site-side result was {type(result).__name__}, not a row list")
    rows = cast("list[object]", result)
    if len(rows) > DEFAULT_MAX_ROWS:
        raise _refuse(operation, f"the Site returned more than the {DEFAULT_MAX_ROWS}-row maximum")

    collected: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, row in enumerate(rows):
        if not isinstance(row, Mapping):
            raise _refuse(operation, f"row {index} is not an object")
        row_object = cast("Mapping[str, Any]", row)
        name = row_object.get(identity)
        if not isinstance(name, str) or not name.strip():
            raise _refuse(operation, f"row {index} has no usable document identity")
        missing = [field for field in fields if field not in row_object]
        if missing:
            raise _refuse(operation, f"row {index} is missing requested fields: {', '.join(missing)}")
        if name in seen:
            raise _refuse(operation, f"duplicate document identity {name!r} was returned")
        seen.add(name)
        collected.append(dict(row_object))
    return collected


__all__ = [
    "DEFAULT_MAX_ROWS",
    "CompleteReader",
    "ResultIncomplete",
    "read_complete",
]
