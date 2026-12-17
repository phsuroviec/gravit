#!/usr/bin/env python3
"""Deterministic Code Quality and Policy Guardrail Scanner.

Scans repositories for high-signal issues without relying on LLM memory:
1. Unapproved excuse comments and bare suppressions (@Suppress, eslint-disable, @ts-ignore, TODO without #issue).
2. Committed secrets, private keys, or client-visible secret patterns.
3. KMP commonMain leaks (JVM-only concurrency and java.io in commonMain).
4. Catalog and Feature Map ID collisions.
5. Route / Feature Map synchronization drift.
6. Tautological assertions in test suites.
7. Non-ASCII PowerShell scripts, modules, and manifests without a Unicode BOM.

Zero external dependencies; runs on Python 3.8+ across Linux, WSL2, and Windows.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import NamedTuple

DEFAULT_IGNORED_DIRS = {
    ".git",
    "node_modules",
    "build",
    ".gradle",
    "dist",
    ".venv",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    "__pycache__",
    ".idea",
    ".vscode",
    "kotlin-js-store",
    ".expo",
    "playwright-report",
    "test-results",
    "graphify-out",
    "coverage",
    ".ccgram-uploads",
    ".artifacts",
    "deliverables",
    "fixtures",
    "backup",
    "testdata",
    "skills",
    ".worktrees",
    "worktrees",
}

POWERSHELL_EXTENSIONS = {".ps1", ".psm1", ".psd1"}
UNICODE_BOMS = (b"\xef\xbb\xbf", b"\xff\xfe", b"\xfe\xff")

VALID_CODE_EXTENSIONS = {
    ".kt",
    ".kts",
    ".ts",
    ".tsx",
    ".js",
    ".jsx",
    ".py",
    ".gd",
    ".java",
}

ISSUE_REF_PATTERN = re.compile(r"(?:#\d+|gh-\d+|Issue\s*#?\d+|jira-[A-Z]+-\d+)", re.IGNORECASE)

# Patterns for excuse comments & suppressions
EXCUSE_PATTERNS = [
    (re.compile(r"@Suppress\s*\(([^)]*)\)"), "Bare Kotlin @Suppress without issue reference"),
    (re.compile(r"//\s*@ts-ignore\b"), "TypeScript @ts-ignore without issue reference"),
    (re.compile(r"//\s*@ts-nocheck\b"), "TypeScript @ts-nocheck without issue reference"),
    (re.compile(r"//\s*@typescript-eslint/ban-ts-comment\b"), "TypeScript ban-ts-comment suppression"),
    (re.compile(r"/\*?\s*eslint-disable(?:-next-line|-line)?(?:\s+[^*]+)?\*/?"), "ESLint disable without issue reference"),
    (re.compile(r"#\s*type:\s*ignore\b"), "Python type: ignore without issue reference"),
    (re.compile(r"#\s*noqa\b"), "Python noqa without issue reference"),
    (re.compile(r"(?://|#)\s*(?:TODO|FIXME)\b(?!\s*\([^)]*\))"), "TODO/FIXME without issue reference"),
    (re.compile(r"catch\s*\([^)]*\)\s*\{\s*\}"), "Empty catch block swallowing exception"),
    (re.compile(r"except(?:\s+[^:]+)?:\s*(?:pass|\.\.\.)"), "Empty except block swallowing exception"),
]

# Patterns for secrets
SECRET_PATTERNS = [
    (re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"), "Private key block detected"),
    (re.compile(r"\bAIza[0-9A-Za-z-_]{35}\b"), "Google API Key detected"),
    (re.compile(r"\bsk-[a-zA-Z0-9]{32,}\b"), "OpenAI API key detected"),
    (re.compile(r"\bghp_[a-zA-Z0-9]{36}\b"), "GitHub personal access token detected"),
    # Publishable/anon keys are client-visible by design; only secret-named vars are flagged.
    (
        re.compile(
            r"EXPO_PUBLIC_[A-Z0-9_]*(?:SECRET|PASSWORD|TOKEN|PRIVATE|SERVICE_ROLE|SERVICE_KEY)[A-Z0-9_]*\s*="
        ),
        "Secret pattern in client-visible EXPO_PUBLIC_* variable",
    ),
]

# Patterns for KMP commonMain leaks
KMP_COMMON_LEAKS = [
    (re.compile(r"@Volatile\b"), "JVM @Volatile used in KMP commonMain (use atomic-fu or Mutex)"),
    (re.compile(r"\bsynchronized\s*\("), "JVM synchronized used in KMP commonMain"),
    (re.compile(r"import\s+java\.io\."), "java.io import in KMP commonMain"),
    (re.compile(r"import\s+java\.nio\."), "java.nio import in KMP commonMain"),
    (re.compile(r"\bThread\.sleep\s*\("), "Thread.sleep in KMP commonMain"),
]

# Patterns for tautological assertions
TAUTOLOGY_PATTERNS = [
    (re.compile(r"expect\(\s*([^()]+?)\s*\)\.toBe\(\s*\1\s*\)"), "Tautological expect(x).toBe(x)"),
    (re.compile(r"expect\(\s*([^()]+?)\s*\)\.toEqual\(\s*\1\s*\)"), "Tautological expect(x).toEqual(x)"),
    (re.compile(r"assertEquals\(\s*([^,]+?)\s*,\s*\1\s*\)"), "Tautological assertEquals(x, x)"),
    (re.compile(r"assert\s+True\b"), "Tautological assert True"),
    (re.compile(r"assert\s+([a-zA-Z0-9_]+)\s*==\s*\1\b"), "Tautological assert x == x"),
    (re.compile(r"assertTrue\(\s*true\s*\)", re.IGNORECASE), "Tautological assertTrue(true)"),
]

CATALOG_ID_PATTERN = re.compile(r"\b([A-Z0-9]{2,10}-\d{3,5})\b")
ROUTE_PATTERN = re.compile(r"(?:src/app/|app/|pages/)[^/]+\.(?:tsx|jsx|ts|js)$")


class Violation(NamedTuple):
    file_path: Path
    line_number: int
    rule: str
    message: str
    line_content: str


def load_allowlist(repo_root: Path) -> set[str]:
    allowlist_file = repo_root / ".suppress-allowlist"
    allowed = set()
    if allowlist_file.is_file():
        for line in allowlist_file.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                allowed.add(line)
    return allowed


def is_ignored(path: Path, repo_root: Path) -> bool:
    try:
        rel = path.relative_to(repo_root)
    except ValueError:
        rel = path
    for part in rel.parts:
        if part in DEFAULT_IGNORED_DIRS:
            return True
    return False


def suppressed_at(lines: list[str], idx: int) -> bool:
    """True if this line, or the line directly above it, carries the ignore marker.

    The marker is honoured on the annotated line itself and on the preceding line, so an
    exception can be documented above the code it excuses (`// eslint-disable-next-line` style).
    idx is 1-based.
    """
    for n in (idx, idx - 1):
        if 1 <= n <= len(lines) and "deterministic-check-ignore" in lines[n - 1]:
            return True
    return False


def scan_file_for_suppressions(file_path: Path, content: str, allowlist: set[str]) -> list[Violation]:
    violations: list[Violation] = []
    lines = content.splitlines()

    for idx, line in enumerate(lines, start=1):
        # Allow intentional ignore annotation for tests/fixtures
        if suppressed_at(lines, idx):
            continue

        for pattern, msg in EXCUSE_PATTERNS:
            match = pattern.search(line)
            if not match:
                continue

            # Check if this line or adjacent lines carry an issue reference (#123)
            context_window = [line]
            if idx > 1:
                context_window.append(lines[idx - 2])
            if idx < len(lines):
                context_window.append(lines[idx])

            has_issue = any(ISSUE_REF_PATTERN.search(ctx) for ctx in context_window)
            is_allowlisted = any(allowed in line for allowed in allowlist)

            if not has_issue and not is_allowlisted:
                violations.append(
                    Violation(file_path, idx, "EXCUSE_COMMENT_OR_SUPPRESSION", msg, line.strip())
                )
    return violations


def scan_file_for_secrets(file_path: Path, content: str) -> list[Violation]:
    violations: list[Violation] = []
    # Check filename
    name = file_path.name.lower()
    if name.startswith(".env") and not (name.endswith(".example") or name.endswith(".template")):
        violations.append(
            Violation(file_path, 1, "COMMITTED_SECRET_FILE", "Potential .env credential file", name)
        )

    lines = content.splitlines()
    for idx, line in enumerate(lines, start=1):
        if suppressed_at(lines, idx):
            continue
        for pattern, msg in SECRET_PATTERNS:
            if pattern.search(line):
                violations.append(
                    Violation(file_path, idx, "DETECTED_SECRET", msg, "[REDACTED]")
                )
    return violations


def scan_file_for_powershell_encoding(file_path: Path, raw_content: bytes) -> list[Violation]:
    if file_path.suffix.lower() not in POWERSHELL_EXTENSIONS:
        return []
    if raw_content.startswith(UNICODE_BOMS) or all(byte < 0x80 for byte in raw_content):
        return []
    return [
        Violation(
            file_path,
            1,
            "POWERSHELL_UTF8_BOM_REQUIRED",
            "Non-ASCII PowerShell file without a Unicode BOM is misread by Windows PowerShell 5.1; save it as UTF-8 or UTF-16 with BOM",
            file_path.name,
        )
    ]


def scan_file_for_kmp_leaks(file_path: Path, content: str) -> list[Violation]:
    violations: list[Violation] = []
    # Only applies to files in commonMain
    parts = file_path.parts
    if "commonMain" not in parts:
        return violations

    lines = content.splitlines()
    for idx, line in enumerate(lines, start=1):
        if suppressed_at(lines, idx):
            continue
        for pattern, msg in KMP_COMMON_LEAKS:
            if pattern.search(line):
                violations.append(
                    Violation(file_path, idx, "KMP_COMMON_MAIN_LEAK", msg, line.strip())
                )
    return violations


def scan_file_for_tautologies(file_path: Path, content: str) -> list[Violation]:
    violations: list[Violation] = []
    # Check test files
    name = file_path.name.lower()
    is_test_file = any(t in name for t in ("test", "spec")) or "tests" in file_path.parts

    if not is_test_file:
        return violations

    lines = content.splitlines()
    for idx, line in enumerate(lines, start=1):
        if suppressed_at(lines, idx):
            continue
        for pattern, msg in TAUTOLOGY_PATTERNS:
            if pattern.search(line):
                violations.append(
                    Violation(file_path, idx, "TAUTOLOGICAL_ASSERTION", msg, line.strip())
                )
    return violations


def scan_catalog_id_collisions(repo_root: Path, target_files: list[Path]) -> list[Violation]:
    violations: list[Violation] = []
    catalog_files = [
        f for f in target_files
        if "REGRESSION_CATALOG" in f.name or "FEATURE_MAP" in f.name
    ]

    seen_ids: dict[str, tuple[Path, int]] = {}

    for file_path in catalog_files:
        if is_ignored(file_path, repo_root):
            continue
        try:
            content = file_path.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            continue

        lines = content.splitlines()
        for idx, line in enumerate(lines, start=1):
            if suppressed_at(lines, idx):
                continue
            matches = CATALOG_ID_PATTERN.findall(line)
            for cid in matches:
                if cid in seen_ids:
                    prev_path, prev_line = seen_ids[cid]
                    violations.append(
                        Violation(
                            file_path,
                            idx,
                            "CATALOG_ID_COLLISION",
                            f"Duplicate catalog/feature ID '{cid}' (already defined in {prev_path.name}:{prev_line})",
                            line.strip(),
                        )
                    )
                else:
                    seen_ids[cid] = (file_path, idx)

    return violations


def scan_route_feature_map_drift(repo_root: Path, changed_files: list[Path]) -> list[Violation]:
    violations: list[Violation] = []
    # Look for route changes
    route_changes = [
        f for f in changed_files
        if ROUTE_PATTERN.search(f.as_posix()) and not is_ignored(f, repo_root)
    ]
    if not route_changes:
        return violations

    # Check if FEATURE_MAP.md or docs/FEATURE_MAP.md was also changed
    feature_map_touched = any("FEATURE_MAP" in f.name for f in changed_files)
    if not feature_map_touched:
        for rf in route_changes:
            violations.append(
                Violation(
                    rf,
                    1,
                    "FEATURE_MAP_DRIFT",
                    f"Route file {rf.name} modified without updating FEATURE_MAP.md",
                    rf.as_posix(),
                )
            )

    return violations


def get_staged_files(repo_root: Path) -> list[Path]:
    try:
        out = subprocess.check_output(
            ["git", "diff", "--cached", "--name-only", "--diff-filter=ACMR"],
            cwd=repo_root,
            text=True,
            stderr=subprocess.DEVNULL,
        )
        files = [repo_root / line.strip() for line in out.splitlines() if line.strip()]
        return [f for f in files if f.is_file()]
    except Exception:
        return []


def get_all_repo_files(repo_root: Path) -> list[Path]:
    """Enumerate files a commit could contain: git-tracked plus untracked-but-not-ignored.

    Falls back to a directory walk outside git so the gate still works in a plain checkout.
    Without this, gitignored files (`.env.local`, build output, caches) produce false positives.
    """
    try:
        out = subprocess.check_output(
            ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            cwd=repo_root,
            stderr=subprocess.DEVNULL,
        ).decode("utf-8", "replace")
        names = [n for n in out.split("\0") if n.strip()]
        if names:
            return [repo_root / n for n in names if (repo_root / n).is_file()]
    except Exception:
        pass

    files: list[Path] = []
    for root, dirs, filenames in os.walk(repo_root):
        dirs[:] = [d for d in dirs if d not in DEFAULT_IGNORED_DIRS]
        for name in filenames:
            files.append(Path(root) / name)
    return files


def run_checks(repo_root: Path, files: list[Path], is_diff_scan: bool = False) -> list[Violation]:
    violations: list[Violation] = []
    allowlist = load_allowlist(repo_root)

    # 1. File-level scans
    for f in files:
        if is_ignored(f, repo_root):
            continue

        ext = f.suffix.lower()
        try:
            content = f.read_text(encoding="utf-8", errors="ignore")
            raw_content = f.read_bytes() if ext in POWERSHELL_EXTENSIONS else None
        except Exception:
            continue

        # Secret scan applies to all non-ignored files
        violations.extend(scan_file_for_secrets(f, content))
        if raw_content is not None:
            violations.extend(scan_file_for_powershell_encoding(f, raw_content))

        # Code checks apply only to code files
        if ext in VALID_CODE_EXTENSIONS:
            violations.extend(scan_file_for_suppressions(f, content, allowlist))
            violations.extend(scan_file_for_kmp_leaks(f, content))
            violations.extend(scan_file_for_tautologies(f, content))

    # 2. Cross-file catalog checks
    violations.extend(scan_catalog_id_collisions(repo_root, files))

    # 3. Route drift check (only relevant on diff / staged scans)
    if is_diff_scan:
        violations.extend(scan_route_feature_map_drift(repo_root, files))

    return violations


def main() -> int:
    parser = argparse.ArgumentParser(description="Deterministic Code & Policy Guardrail Scanner")
    parser.add_argument("--repo", type=Path, default=Path.cwd(), help="Path to repository root")
    parser.add_argument("--staged", action="store_true", help="Check only git staged files")
    parser.add_argument("--files", nargs="*", type=Path, help="Check specific files")
    parser.add_argument("--exit-zero", action="store_true", help="Always exit with code 0 (warning mode)")
    args = parser.parse_args()

    repo_root = args.repo.resolve()
    if not repo_root.is_dir():
        print(f"Error: {repo_root} is not a directory", file=sys.stderr)
        return 2

    is_diff_scan = False
    if args.files:
        target_files = [f.resolve() for f in args.files if f.is_file()]
    elif args.staged:
        target_files = get_staged_files(repo_root)
        is_diff_scan = True
    else:
        target_files = get_all_repo_files(repo_root)

    violations = run_checks(repo_root, target_files, is_diff_scan=is_diff_scan)

    if not violations:
        print(f"✅ Deterministic check PASSED ({len(target_files)} files scanned, 0 violations).")
        return 0

    print(f"❌ Deterministic check FAILED: {len(violations)} violation(s) found:\n")
    for v in violations:
        try:
            rel = v.file_path.relative_to(repo_root)
        except ValueError:
            rel = v.file_path
        print(f"  [{v.rule}] {rel}:{v.line_number}")
        print(f"    Message: {v.message}")
        if v.line_content:
            print(f"    Code:    {v.line_content}")
        print()

    print("Correction guide:")
    print("  - Bare suppressions (@Suppress, eslint-disable, TODO): Add a tracked issue number (e.g. #123) or add to .suppress-allowlist.")
    print("  - Tautological tests: Assert against independent specification or ground truth, not recomputed code.")
    print("  - KMP leaks: Use Mutex / atomicfu instead of @Volatile/synchronized in commonMain.")
    print("  - Catalog collisions: Assign unique IDs in REGRESSION_CATALOG.md.")
    print("  - PowerShell encoding: Save non-ASCII .ps1/.psm1/.psd1 files as UTF-8 or UTF-16 with BOM for Windows PowerShell 5.1.")

    return 0 if args.exit_zero else 1


if __name__ == "__main__":
    sys.exit(main())
