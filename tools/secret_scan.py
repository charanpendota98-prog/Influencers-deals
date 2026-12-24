#!/usr/bin/env python3
"""Fail when a committed file contains something that looks like a live credential.

Dependency-free on purpose, so it runs in CI and on a bare VM. It scans the files
Git tracks (or every file under the root when Git is unavailable), skips binary
and very large files, and prints only a masked preview of each hit, never the
full value.

Rules are deliberately conservative. A real credential shape is reported; an
obvious placeholder (``changeme``, ``your-…``, ``xxxx``, a reference to an
environment variable) is not. A line can opt out with the marker
``secret-scan: allow``, which should carry a reason and be reviewed.

Usage:
    python tools/secret_scan.py            # scan tracked files, exit 1 on findings
    python tools/secret_scan.py PATH ...   # scan specific files
"""
from __future__ import annotations

import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MAX_BYTES = 2 * 1024 * 1024
ALLOW_MARKER = "secret-scan: allow"

# Strong, format-based rules: reported wherever they appear.
STRONG_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("telegram-bot-token", re.compile(r"\b\d{8,11}:[A-Za-z0-9_-]{35}\b")),
    ("aws-access-key-id", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("private-key-block", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA |PGP )?PRIVATE KEY")),
    ("json-web-token", re.compile(r"\beyJ[A-Za-z0-9_-]{15,}\.[A-Za-z0-9_-]{15,}\.[A-Za-z0-9_-]{15,}\b")),
    ("github-token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{60,})\b")),
    ("slack-token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{20,}\b")),
)

# Context rules: a secret-like name assigned a long literal value.
ASSIGNMENT = re.compile(
    r"""(?ix)
    (?P<name>[A-Za-z_][A-Za-z0-9_]*(?:password|passwd|secret|token|api[_-]?key|api[_-]?hash|session[_-]?string))
    \s*[:=]\s*
    ["']?(?P<value>[^\s"'`;,)]{20,})["']?
    """
)
PLACEHOLDER = re.compile(
    r"(?i)(changeme|change-me|your[_-]|example|placeholder|dummy|xxxx|\*\*\*|<|\{|\$|os\.|getenv|environ|none|null|redacted)"
)


# Context rule (name = literal value) is skipped for intentionally fake material.
# The strong format rules above still run on every one of these files.
FIXTURE_DIRS = ("tests/",)
FIXTURE_NAME_HINTS = (".test.",)
DOCUMENTED_EXAMPLES = frozenset({
    # Demo passwords shown to the operator in setup walkthroughs; reviewed.
    "VERIFICATION.md",
    "tools/DEMO_WHATSAPP.md",
})


def is_fixture(path: str) -> bool:
    return path.startswith(FIXTURE_DIRS) or any(hint in path for hint in FIXTURE_NAME_HINTS)


@dataclass(frozen=True)
class Finding:
    path: str
    line: int
    rule: str
    preview: str


def _mask(value: str) -> str:
    return value[:4] + "…" + f"({len(value)} chars)"


def _looks_real(value: str) -> bool:
    """A context value counts only when it mixes letters and digits and is not a placeholder."""
    if PLACEHOLDER.search(value):
        return False
    return bool(re.search(r"[A-Za-z]", value)) and bool(re.search(r"[0-9]", value))


def scan_text(path: str, text: str) -> list[Finding]:
    findings: list[Finding] = []
    context_rule = not (is_fixture(path) or path in DOCUMENTED_EXAMPLES)
    for number, line in enumerate(text.splitlines(), start=1):
        if ALLOW_MARKER in line:
            continue
        for rule, pattern in STRONG_RULES:
            match = pattern.search(line)
            if match:
                findings.append(Finding(path, number, rule, _mask(match.group(0))))
        if not context_rule:
            continue
        for match in ASSIGNMENT.finditer(line):
            value = match.group("value")
            if _looks_real(value):
                findings.append(Finding(path, number, f"assigned-{match.group('name').lower()}", _mask(value)))
    return findings


def tracked_files(root: Path = ROOT) -> list[Path]:
    try:
        output = subprocess.check_output(["git", "ls-files", "-z"], cwd=root, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.CalledProcessError):
        return [p for p in root.rglob("*") if p.is_file() and ".git" not in p.parts
                and "node_modules" not in p.parts and ".venv" not in p.parts]
    return [root / name for name in output.decode("utf-8", "replace").split("\0") if name]


def scan_paths(paths: list[Path], root: Path = ROOT) -> list[Finding]:
    findings: list[Finding] = []
    for path in paths:
        try:
            if not path.is_file() or path.stat().st_size > MAX_BYTES:
                continue
            data = path.read_bytes()
        except OSError:
            continue
        if b"\0" in data[:8192]:
            continue  # binary
        relative = path.relative_to(root).as_posix() if path.is_absolute() and root in path.parents else str(path)
        findings.extend(scan_text(relative, data.decode("utf-8", "replace")))
    return findings


def main(argv: list[str]) -> int:
    paths = [Path(arg).resolve() for arg in argv] if argv else tracked_files()
    findings = scan_paths(paths)
    for item in findings:
        print(f"{item.path}:{item.line}: {item.rule}: {item.preview}")
    if findings:
        print(f"\n{len(findings)} possible credential(s). Remove them, rotate them, or mark a reviewed "
              f"line with '{ALLOW_MARKER}'.", file=sys.stderr)
        return 1
    print(f"secret scan clean ({len(paths)} file(s) checked)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
