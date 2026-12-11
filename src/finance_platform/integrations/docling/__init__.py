"""Docling adapter: document parsing, as a service in production and a library locally."""

from finance_platform.integrations.docling.client import (
    DoclingAdapter,
    DoclingLibraryAdapter,
    DoclingServiceAdapter,
)

__all__ = ["DoclingAdapter", "DoclingLibraryAdapter", "DoclingServiceAdapter"]
