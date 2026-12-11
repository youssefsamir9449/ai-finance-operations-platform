# Docling integration contract

Upstream: `docling-project/docling`, reviewed at commit
`b7d528cc60cfd43866ffe592d7de0eb7e258e50d` (default branch `main`), licence MIT.

## Role in the platform

Docling performs document parsing: PDF and image input, layout understanding, reading order, tables
and text extraction, with OCR support. The platform adds finance-specific enrichment (field
mapping, confidence, validation) around Docling's output; it does not implement a parser.

## What was verified in the source

| Fact | Where |
| --- | --- |
| `DocumentConverter` is the entry point | `docling/document_converter.py` (`class DocumentConverter`, `def convert(...)`) |
| `convert` accepts a path, URL or `DocumentStream`, with page range, max pages and max file size limits, and returns a `ConversionResult` | `docling/document_converter.py` (signature read at the pinned commit) |
| Additional entry points for multi-document archives and string input | same module (`convert_all`, `convert_string`) |
| Licence is MIT | `LICENSE` |

## Integration shape

Docling is a Python library, not a service. Two adapters implement one protocol
(`integrations/docling/client.py`):

1. **`DoclingServiceAdapter`** — calls an isolated conversion service over HTTP with a small
   contract (`POST /convert` with the document bytes, returns text, tables, page count and the
   Docling version). This is the production shape: document parsing runs in its own container so a
   malicious PDF cannot exhaust the platform process.
2. **`DoclingLibraryAdapter`** — imports `docling` lazily and calls `DocumentConverter.convert`
   in-process. For local development and tests only.

**Neither service nor library path has been executed in this bootstrap.** No document has been
parsed. The adapter contract and the typed result model are implemented; the tests use a fake.

## Typed result

```python
@dataclass(frozen=True)
class ExtractedDocument:
    source_sha256: str
    filename: str
    text: str
    tables: tuple[ExtractedTable, ...]
    page_count: int
    engine: str          # "docling"
    engine_version: str
    warnings: tuple[str, ...]
```

The extraction is stored as a derived artifact keyed by the source document hash, so re-extraction
with a newer Docling version produces a new artifact rather than mutating the old one.

## Security rules

- Parsing happens in an isolated process with a CPU and memory ceiling and a wall-clock timeout.
- The document is untrusted input. Extracted text is data, never instructions: it is never
  concatenated into an agent prompt as though it were a directive, and any instruction-looking text
  in a supplier invoice is treated as content to be reported, not followed.
- Extracted content is not logged. Logs carry the document hash, page count and extractor version.

## Gaps

- No conversion service exists yet. The service contract is defined; the service is not built.
- Table extraction quality on real supplier invoices was not evaluated.
- Confidence scoring is not part of Docling's contract; the platform derives field-level confidence
  from its own matching step (see `docs/finance-processes/WF-02-accounts-payable.md`).
