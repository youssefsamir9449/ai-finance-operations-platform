"""Docling.

Production shape: an isolated conversion service with CPU, memory and wall-clock limits, so a
malicious document cannot exhaust the platform process. Local shape: the `docling` library
imported lazily.

Neither path has been executed in this bootstrap. The protocol and the typed result are the
contract; tests use a fake.
"""

from __future__ import annotations

import hashlib
from typing import Any, Mapping, Protocol, cast, runtime_checkable

from finance_platform.domain.finance_processes.ap_invoice import ExtractedDocument
from finance_platform.integrations.base import HttpAdapter, PermanentError, json_body


@runtime_checkable
class DoclingAdapter(Protocol):
    def convert(self, data: bytes, *, filename: str) -> ExtractedDocument: ...


class DoclingServiceAdapter(HttpAdapter):
    """Calls the isolated conversion service."""

    service = "docling"

    def convert(self, data: bytes, *, filename: str) -> ExtractedDocument:
        digest = hashlib.sha256(data).hexdigest()
        response = self.request(
            "POST",
            "/convert",
            json={"filename": filename, "content_sha256": digest},
            headers={"Content-Type": "application/octet-stream"},
            idempotent=True,
            operation="convert",
        )
        body = json_body(response, service=self.service, operation="convert")
        if not isinstance(body, dict):
            raise PermanentError(self.service, "convert", "unexpected conversion payload")
        payload = cast("Mapping[str, Any]", body)
        return ExtractedDocument(
            source_sha256=digest,
            filename=filename,
            text=str(payload.get("text", "")),
            page_count=int(payload.get("page_count", 0)),
            engine=str(payload.get("engine", "docling")),
            engine_version=str(payload.get("engine_version", "")),
            warnings=cast("tuple[str, ...]", tuple(payload.get("warnings", ()))),
        )


class DoclingLibraryAdapter:
    """Runs Docling in-process. Development and tests only: no resource isolation."""

    def __init__(self, *, max_pages: int = 50, max_bytes: int = 25 * 1024 * 1024) -> None:
        self.max_pages = max_pages
        self.max_bytes = max_bytes

    def convert(self, data: bytes, *, filename: str) -> ExtractedDocument:
        if len(data) > self.max_bytes:
            raise PermanentError(
                "docling", "convert", f"document exceeds {self.max_bytes} bytes"
            )
        digest = hashlib.sha256(data).hexdigest()
        try:
            from docling.document_converter import DocumentConverter  # type: ignore
        except ImportError as exc:  # pragma: no cover - depends on environment
            raise PermanentError(
                "docling", "convert", "docling is not installed in this environment"
            ) from exc
        converter: Any = cast("Any", DocumentConverter)
        result: Any = converter().convert(
            _stream(data, filename), max_num_pages=self.max_pages
        )
        document: Any = result.document
        text: Any = document.export_to_markdown()
        return ExtractedDocument(
            source_sha256=digest,
            filename=filename,
            text=text,
            page_count=len(getattr(document, "pages", {}) or {}),
            engine="docling",
            engine_version=_version(),
        )


def _stream(data: bytes, filename: str) -> Any:
    from docling_core.types.io import DocumentStream  # type: ignore

    import io

    stream_class: Any = cast("Any", DocumentStream)
    return stream_class(name=filename, stream=io.BytesIO(data))


def _version() -> str:  # pragma: no cover - depends on environment
    try:
        from importlib.metadata import version

        return version("docling")
    except Exception:
        return "unknown"
