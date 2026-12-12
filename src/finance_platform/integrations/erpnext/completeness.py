"""Validate complete agency results returned by the Site-side snapshot operation.

The platform no longer builds a complete set by counting and paging across independent HTTP requests.
Completeness is established inside one named Site-side POST transaction; this module validates the
response envelope and refuses malformed or partial data. The transport has no count/page fallback.
"""

from __future__ import annotations

from typing import Any, Mapping, Protocol, Sequence

from finance_platform.integrations.base import MalformedResponse, VerificationError

DEFAULT_PAGE_SIZE = 100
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
        max_rows: int,
        page_size: int,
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
    page_size: int = DEFAULT_PAGE_SIZE,
    max_rows: int = DEFAULT_MAX_ROWS,
) -> list[dict[str, Any]]:
    """Ask the Site for one complete snapshot, or refuse. Never issue separate count/page reads."""
    if not isinstance(doctype, str) or not doctype.strip():
        raise _refuse(operation, "no DocType was named")
    if identity != "name" or identity not in fields:
        raise _refuse(operation, "the name identity field must be requested")
    if order_by != "name asc":
        raise _refuse(operation, "complete agency reads use deterministic name asc ordering")
    if isinstance(page_size, bool) or not isinstance(page_size, int) or not 1 <= page_size <= 100:
        raise _refuse(operation, "page_size must be between 1 and 100")
    if isinstance(max_rows, bool) or not isinstance(max_rows, int) or max_rows != DEFAULT_MAX_ROWS:
        raise _refuse(operation, f"the completeness maximum is fixed at {DEFAULT_MAX_ROWS} rows")
    if not isinstance(fields, (list, tuple)) or not fields or not all(
        isinstance(field, str) and field.strip() for field in fields
    ):
        raise _refuse(operation, "requested fields are malformed")
    if len(set(fields)) != len(fields):
        raise _refuse(operation, "requested fields contain duplicates")
    try:
        result = reader.complete_documents(
            doctype,
            filters,
            fields=list(fields),
            max_rows=max_rows,
            page_size=page_size,
            operation=operation,
        )
    except MalformedResponse as exc:
        raise _refuse(operation, f"the Site-side complete-read response was malformed: {exc}") from exc
    except ResultIncomplete:
        raise
    if not isinstance(result, list):
        raise _refuse(operation, f"the Site-side result was {type(result).__name__}, not a row list")
    if len(result) > max_rows:
        raise _refuse(operation, f"the Site returned more than the {max_rows}-row maximum")

    collected: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, row in enumerate(result):
        if not isinstance(row, Mapping):
            raise _refuse(operation, f"row {index} is not an object")
        missing = [field for field in fields if field not in row]
        if missing:
            raise _refuse(operation, f"row {index} is missing requested fields: {', '.join(missing)}")
        name = row.get(identity)
        if not isinstance(name, str) or not name.strip():
            raise _refuse(operation, f"row {index} has no usable document identity")
        if name in seen:
            raise _refuse(operation, f"duplicate document identity {name!r} was returned")
        seen.add(name)
        collected.append(dict(row))
    return collected


__all__ = [
    "DEFAULT_MAX_ROWS",
    "DEFAULT_PAGE_SIZE",
    "CompleteReader",
    "ResultIncomplete",
    "read_complete",
]
