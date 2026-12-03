#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""verify_no_secrets.py -- fail the build if anything credential-shaped is committed.

Usage:
    python scripts/verify_no_secrets.py [repo_root]

Exit code:
    0 = clean
    1 = suspicious credential(s) found

Why this exists
---------------
A credential hardcoded in a source file is the single most common way a
personal project leaks something it should not. This script exists so that
"we did not commit a secret" is a mechanically enforced property of the
repository, not a promise in a README.

It is intentionally conservative: false positives are acceptable (they cost
one manual look), false negatives are not.
"""
from __future__ import annotations

import os
import re
import sys

# (pattern, label)
PATTERNS: list[tuple[str, str]] = [
    (r"AIza[0-9A-Za-z\-_]{35}", "Google API key"),
    (r"sk-[A-Za-z0-9]{20,}", "OpenAI-style secret key"),
    (r"sk-[A-Za-z0-9\-_]{32,}", "secret key"),
    (r"(?i)(api[_-]?key|secret|passwd|password|auth[_-]?token)\s*=\s*[\"'][^\"'\s]{12,}[\"']",
     "hardcoded credential"),
    (r"(?i)(token)\s*=\s*[\"'][a-z0-9][a-z0-9\-_]{14,}[\"']", "hardcoded token"),
    (r"gh[pousr]_[A-Za-z0-9]{36,}", "GitHub token"),
    (r"://[^/\s:]+:[^/\s@]{3,}@", "credentials embedded in URL"),
    (r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----", "private key"),
]

SKIP_DIRS = {".git", "__pycache__", ".venv", "venv", "env", "node_modules",
             ".pytest_cache", ".mypy_cache"}
SKIP_EXT = {".db", ".sqlite", ".sqlite3", ".png", ".jpg", ".jpeg", ".gif",
            ".wav", ".m4a", ".mp3", ".mp4", ".pdf", ".zip", ".woff", ".woff2"}

# Lines that legitimately contain credential-shaped words.
ALLOW_SUBSTRINGS = [
    "example.com",          # placeholder contact in USER_AGENT
    "your-token-here",
    "<token>",
    "${TOKEN}",
    "os.environ",
    "os.getenv",
    "getenv(",
]


def scan(root: str) -> list[tuple[str, int, str, str]]:
    hits: list[tuple[str, int, str, str]] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for fn in filenames:
            ext = os.path.splitext(fn)[1].lower()
            if ext in SKIP_EXT:
                continue
            fp = os.path.join(dirpath, fn)
            try:
                with open(fp, encoding="utf-8", errors="replace") as fh:
                    text = fh.read()
            except OSError:
                continue
            for pat, label in PATTERNS:
                for m in re.finditer(pat, text):
                    line_no = text[: m.start()].count("\n") + 1
                    line = text.splitlines()[line_no - 1] if text.splitlines() else ""
                    if any(a in line for a in ALLOW_SUBSTRINGS):
                        continue
                    raw = m.group(0)
                    masked = raw[:6] + "***" + raw[-4:] if len(raw) > 12 else "***"
                    hits.append((fp, line_no, label, masked))
    return hits


def main(argv: list[str]) -> int:
    root = argv[1] if len(argv) > 1 else "."
    hits = scan(root)
    if not hits:
        print("CLEAN: no credential patterns found")
        return 0
    print(f"FOUND {len(hits)} suspicious credential(s):\n")
    for fp, line_no, label, masked in hits:
        print(f"  {fp}:{line_no}  [{label}]  {masked}")
    print("\nFix each of these before publishing. If a hit is a false positive,")
    print("add the line to ALLOW_SUBSTRINGS with a comment explaining why.")
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
