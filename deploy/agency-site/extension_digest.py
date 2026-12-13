"""The canonical content digest of the Agency Site extension app package.

The app source lives in this repository at deploy/site-extension. The lock pins the exact
content of that directory by a deterministic digest, so provisioning can verify the staged
copy before it is installed and validate the installed copy afterwards:

    sha256( for each regular file sorted by posix relative path:
            relative_path utf-8 + b"\\0" + sha256(file bytes).hexdigest() + b"\\n" )

A `.git` directory is excluded when present (a staged copy is a git repository), and so are
`__pycache__` directories and `*.pyc`/`*.pyo` files: importing the app - which the test suite
and a bench editable install both do - writes bytecode caches beside the source, and those
caches are not content. Nothing else is special-cased. The digest ignores timestamps,
ownership and permissions, which are not stable across copies, and changes only when the
app's content changes.

Usage:
    python3 extension_digest.py <app-directory>
        prints the digest
    python3 extension_digest.py <app-directory> --verify <expected>
        exits 2 with a message on mismatch
"""

from __future__ import annotations

import hashlib
import sys
from pathlib import Path


def extension_content_digest(app_directory: Path) -> str:
    if not app_directory.is_dir():
        raise NotADirectoryError(f"{app_directory} is not a directory")
    digest = hashlib.sha256()
    for path in sorted(p for p in app_directory.rglob("*") if p.is_file()):
        relative_parts = path.relative_to(app_directory).parts
        relative = path.relative_to(app_directory).as_posix()
        if relative == ".git" or relative.startswith(".git/"):
            continue
        if "__pycache__" in relative_parts:
            continue
        if path.name.endswith((".pyc", ".pyo")):
            continue
        file_hash = hashlib.sha256(path.read_bytes()).hexdigest()
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        digest.update(file_hash.encode("ascii"))
        digest.update(b"\n")
    return digest.hexdigest()


def main(argv: list[str]) -> int:
    if len(argv) not in (2, 4) or (len(argv) == 4 and argv[2] != "--verify"):
        print("usage: extension_digest.py <app-directory> [--verify <expected>]", file=sys.stderr)
        return 2
    directory = Path(argv[1])
    try:
        actual = extension_content_digest(directory)
    except NotADirectoryError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if len(argv) == 2:
        print(actual)
        return 0
    expected = argv[3].strip().lower()
    if actual != expected:
        print(
            f"extension content digest mismatch for {directory}: expected {expected}, found {actual}",
            file=sys.stderr,
        )
        return 2
    # Verified: print nothing on success, so `$(... --verify ...)` captures nothing.
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
