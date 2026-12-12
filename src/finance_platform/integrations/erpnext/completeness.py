"""Prove that a list read returned every matching row, or refuse it.

A validated list is not a complete list. A Site that returns four rows for a filter that matches six
has answered the question it was asked, and a caller that treats those four as the set decides on
half the facts. This module is the count-and-probe walk that makes the difference observable:

* the count is read first, with the same filters every page will use;
* pages are walked in a stable order, from the offset the rows read so far say;
* every row must carry the identity field and the fields the caller needs;
* a row that appears twice is a refusal, because the paging is then not stable;
* a short page before the count is reached, or an empty one, is a refusal;
* one row is probed past the counted range, which is the only check that catches an under-reported
  count;
* the count is read again afterwards, and a change means the set moved while it was being read;
* a documented maximum is applied, and a set larger than it is refused rather than truncated;
* a malformed answer is a refusal, never an empty result.

The caller gets either every row or an error. There is no partial list.
"""

from __future__ import annotations

from typing import Any, Mapping, Protocol, Sequence

from finance_platform.integrations.base import MalformedResponse, VerificationError

#: Rows asked for per page. A Site may return fewer than it was asked for, which is why the walk
#: counts what it received rather than assuming each page is full.
DEFAULT_PAGE_SIZE = 100

#: The largest set this walk will read in full. Beyond it the answer is refused: a contract that
#: promises completeness cannot quietly read part of a set and call it the whole.
DEFAULT_MAX_ROWS = 1000

#: The order every page is read in. `name` is unique per DocType on a Frappe Site, so this order is
#: deterministic and does not depend on the Site's default ordering.
DEFAULT_ORDER_BY = "name asc"


class ResultIncomplete(VerificationError):
    """A list read could not be proven complete, so it is not returned to the caller.

    Raised instead of returning part of a set, because a caller cannot tell a short list from a
    complete one once it has the list in hand.
    """


class ListReader(Protocol):
    """What the walk needs: a count and a page, both over the same filters."""

    def find_documents(self, doctype: str, filters: Sequence[Sequence[Any]], **kw: Any) -> list[Any]:
        ...

    def count_documents(self, doctype: str, filters: Sequence[Sequence[Any]]) -> int:
        ...


def _refuse(operation: str, message: str) -> ResultIncomplete:
    return ResultIncomplete(f"{operation}: {message}")


def _count(reader: ListReader, doctype: str, filters: Sequence[Sequence[Any]], operation: str) -> int:
    try:
        count = reader.count_documents(doctype, filters)
    except MalformedResponse as exc:
        raise _refuse(operation, f"the {doctype} count response was malformed: {exc}") from exc
    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
        raise _refuse(
            operation, f"the {doctype} count came back as {count!r}, which is not a row count"
        )
    return count


def _page(
    reader: ListReader,
    doctype: str,
    filters: Sequence[Sequence[Any]],
    *,
    fields: Sequence[str],
    limit: int,
    start: int,
    order_by: str,
    operation: str,
) -> list[Mapping[str, Any]]:
    try:
        rows = reader.find_documents(
            doctype,
            filters,
            fields=list(fields),
            limit=limit,
            limit_start=start,
            order_by=order_by,
        )
    except MalformedResponse as exc:
        raise _refuse(operation, f"the {doctype} list response was malformed: {exc}") from exc
    if rows is None or not isinstance(rows, list):
        raise _refuse(
            operation,
            f"the {doctype} list response was {type(rows).__name__}, not a list of rows",
        )
    for index, row in enumerate(rows):
        if not isinstance(row, Mapping):
            raise _refuse(operation, f"{doctype} row {index} is not an object")
    return rows


def read_complete(
    reader: ListReader,
    *,
    doctype: str,
    filters: Sequence[Sequence[Any]],
    fields: Sequence[str],
    operation: str,
    identity: str = "name",
    order_by: str = DEFAULT_ORDER_BY,
    page_size: int = DEFAULT_PAGE_SIZE,
    max_rows: int = DEFAULT_MAX_ROWS,
) -> list[dict[str, Any]]:
    """Every row matching `filters`, or a refusal. Never part of the set.

    `fields` must contain `identity`: the walk de-duplicates on it, so a response that omits it
    cannot be proven complete. The filters are the caller's, unchanged, for the count and for every
    page - a boundary that scopes them (the agency Company) does so once, in one place, for all of
    them.
    """
    if not doctype:
        raise _refuse(operation, "no DocType was named, so no list can be read")
    if identity not in fields:
        raise _refuse(
            operation,
            f"the identity field {identity!r} was not requested, so completeness cannot be proven",
        )
    if page_size < 1:
        raise _refuse(operation, "the page size must be at least one row")
    if max_rows < 1:
        raise _refuse(operation, "the maximum result size must be at least one row")

    initial = _count(reader, doctype, filters, operation)
    if initial > max_rows:
        raise _refuse(
            operation,
            f"the Site reports {initial} {doctype} rows, beyond the {max_rows} this contract reads "
            "in full; a set it will not read completely is one it cannot prove",
        )

    collected: list[dict[str, Any]] = []
    seen: set[str] = set()
    while len(collected) < initial:
        rows = _page(
            reader,
            doctype,
            filters,
            fields=fields,
            limit=min(page_size, initial - len(collected)),
            start=len(collected),
            order_by=order_by,
            operation=operation,
        )
        if not rows:
            raise _refuse(
                operation,
                f"the Site reported {initial} {doctype} rows but returned {len(collected)}; the "
                "result is incomplete",
            )
        for row in rows:
            key = str(row.get(identity) or "")
            if not key:
                raise _refuse(
                    operation,
                    f"a {doctype} row came back without its {identity}, so the set cannot be "
                    "de-duplicated or proven complete",
                )
            if key in seen:
                raise _refuse(
                    operation,
                    f"{doctype} {key} came back on more than one page, so the paging is not stable "
                    "and completeness cannot be established",
                )
            missing = [field for field in fields if field not in row]
            if missing:
                raise _refuse(
                    operation,
                    f"the Site returned {doctype} {key} without fields this contract requested: "
                    + ", ".join(missing),
                )
            seen.add(key)
            collected.append(dict(row))

    if len(collected) != initial:
        raise _refuse(
            operation,
            f"the Site reported {initial} {doctype} rows and {len(collected)} were read; the result "
            "is incomplete",
        )

    # A count that is too low would stop the walk early, so look past the counted range before
    # trusting the set. The probe asks for exactly one row: an empty list means the count was
    # complete, and anything else means it was not.
    beyond = _page(
        reader,
        doctype,
        filters,
        fields=[identity],
        limit=1,
        start=initial,
        order_by=order_by,
        operation=operation,
    )
    if len(beyond) > 1:
        raise _refuse(
            operation,
            f"the one-row probe returned {len(beyond)} {doctype} rows, so the Site does not honour "
            "the requested limit and completeness cannot be established",
        )
    if beyond:
        key = str(beyond[0].get(identity) or "")
        if not key:
            raise _refuse(
                operation,
                "the probe returned a row without a usable identity, so the answer cannot be "
                "interpreted",
            )
        raise _refuse(
            operation,
            f"the Site reported {initial} {doctype} rows but a further row exists beyond that "
            f"range ({key}); the count cannot be trusted",
        )

    final = _count(reader, doctype, filters, operation)
    if final != initial:
        raise _refuse(
            operation,
            f"the {doctype} row count changed from {initial} to {final} while it was being read; "
            "the set is not stable",
        )
    return collected


__all__ = [
    "DEFAULT_MAX_ROWS",
    "DEFAULT_ORDER_BY",
    "DEFAULT_PAGE_SIZE",
    "ListReader",
    "ResultIncomplete",
    "read_complete",
]
