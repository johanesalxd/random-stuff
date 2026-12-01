#!/usr/bin/python3 -IB
"""Public repository hygiene, secret, and denylist checker."""

from __future__ import annotations

import argparse
import os
import pathlib
import re
import subprocess
import sys
from typing import Iterable

MAX_AGENTS_LINES = 80
ALLOW_PUBLIC_KEY_MARKER = "# hygiene:allow-public-key"
DEFAULT_DENYLIST_PATH = os.path.expanduser("~/.config/git-hygiene/public_denylist.regex")
ZERO_SHA_RE = re.compile(r"^0+$")

FORBIDDEN_DIR_SEGMENTS = frozenset({"temp", "scratch", "internal"})
FORBIDDEN_SUFFIXES = (".tmp", ".pem", ".key")
FORBIDDEN_NAMES = frozenset({"uv.lock", "agent-config.json"})

GENERIC_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("gcp-api-key", re.compile(r"AIza[0-9A-Za-z_-]{35}")),
    ("private-key-header", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    (
        "github-token",
        re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36}\b|\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    ),
    ("service-account-key-json", re.compile(r'"private_key"\s*:\s*"-----BEGIN')),
    ("internal-go-shortlink", re.compile(r"(?<![:/A-Za-z0-9_.-])go/[a-z][a-z0-9-]{2,}\b")),
    ("corp-google-domain", re.compile(r"\.corp\.google\.com\b", re.IGNORECASE)),
    ("corp-campus-ref", re.compile(r"\bgoogle" + r"plex\b", re.IGNORECASE)),
    ("uplink-domain", re.compile(r"\.uplink\.goog\b", re.IGNORECASE)),
)


def run_git(repo_root: pathlib.Path, args: list[str], binary: bool = False) -> bytes | str:
    """Execute a git command inside repo_root and return stdout."""
    proc = subprocess.run(
        ["git", "-C", str(repo_root), *args],
        capture_output=True,
        check=True,
    )
    return proc.stdout if binary else proc.stdout.decode("utf-8", errors="replace")


def is_binary_bytes(data: bytes) -> bool:
    """Return True if data appears to be binary."""
    return b"\x00" in data[:8192]


def is_forbidden_path(rel_path: str) -> str | None:
    """Return a violation label if rel_path is forbidden, else None."""
    parts = [seg.lower() for seg in pathlib.PurePosixPath(rel_path).parts]
    if not parts:
        return None
    if any(seg in FORBIDDEN_DIR_SEGMENTS for seg in parts[:-1]):
        return "forbidden-dir-segment"
    name = parts[-1]
    if name in FORBIDDEN_NAMES:
        return f"forbidden-file:{name}"
    if name.endswith(FORBIDDEN_SUFFIXES):
        return f"forbidden-suffix:{pathlib.PurePosixPath(name).suffix}"
    if name == ".env" or name.endswith(".env") or (name.startswith(".env.") and name != ".env.example"):
        return "forbidden-env-file"
    return None


def load_denylist(
    denylist_path: str, require_denylist: bool
) -> tuple[list[tuple[str, re.Pattern[str]]], list[re.Pattern[str]], bool]:
    """Load deny and allow regexes from denylist_path. Returns (deny, allow, ok)."""
    path = pathlib.Path(denylist_path)
    if not path.is_file():
        msg = f"denylist file missing: {denylist_path}"
        if require_denylist:
            print(f"ERROR: {msg}", file=sys.stderr)
            return [], [], False
        print(f"WARN: {msg}; continuing with generic checks only.", file=sys.stderr)
        return [], [], True

    try:
        raw_lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        msg = f"cannot read denylist file {denylist_path}: {exc}"
        if require_denylist:
            print(f"ERROR: {msg}", file=sys.stderr)
            return [], [], False
        print(f"WARN: {msg}; continuing with generic checks only.", file=sys.stderr)
        return [], [], True

    deny_patterns: list[tuple[str, re.Pattern[str]]] = []
    allow_patterns: list[re.Pattern[str]] = []
    for idx, raw in enumerate(raw_lines, 1):
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#"):
            m = re.match(r"^#\s*allow\s*:\s*(.+)$", line, re.IGNORECASE)
            if m:
                try:
                    allow_patterns.append(re.compile(m.group(1), re.IGNORECASE))
                except re.error as exc:
                    print(f"ERROR: invalid allow regex at {denylist_path}:{idx}: {exc}", file=sys.stderr)
                    return [], [], False
            continue
        try:
            deny_patterns.append((f"denylist:line-{idx}", re.compile(line, re.IGNORECASE)))
        except re.error as exc:
            print(f"ERROR: invalid deny regex at {denylist_path}:{idx}: {exc}", file=sys.stderr)
            return [], [], False

    if require_denylist and not deny_patterns:
        print(f"ERROR: denylist file has zero active patterns: {denylist_path}", file=sys.stderr)
        return [], [], False
    return deny_patterns, allow_patterns, True


def scan_lines(
    source_label: str,
    lines: Iterable[tuple[int, str]],
    deny_patterns: list[tuple[str, re.Pattern[str]]],
    allow_patterns: list[re.Pattern[str]],
) -> list[str]:
    """Scan numbered lines for generic and denylist violations without leaking matched values."""
    findings: list[str] = []
    for line_no, line in lines:
        for rule_name, rx in GENERIC_PATTERNS:
            if rule_name == "gcp-api-key" and ALLOW_PUBLIC_KEY_MARKER in line:
                continue
            if rx.search(line):
                findings.append(f"[{rule_name}] {source_label}:{line_no}")
        if deny_patterns:
            masked = line
            for allow_rx in allow_patterns:
                masked = allow_rx.sub(" ", masked)
            for rule_name, rx in deny_patterns:
                if rx.search(masked):
                    findings.append(f"[{rule_name}] {source_label}:{line_no}")
    return findings


def check_control_plane_fs(repo_root: pathlib.Path) -> list[str]:
    """Verify AGENTS.md, GEMINI.md, and CLAUDE.md in the working tree."""
    errors: list[str] = []
    agents = repo_root / "AGENTS.md"
    if not agents.is_file() or agents.is_symlink():
        errors.append("[control-plane] AGENTS.md missing or is a symlink")
    else:
        line_count = len(agents.read_text(encoding="utf-8", errors="replace").splitlines())
        if line_count > MAX_AGENTS_LINES:
            errors.append(f"[control-plane] AGENTS.md exceeds {MAX_AGENTS_LINES} lines ({line_count})")

    for link_name in ("GEMINI.md", "CLAUDE.md"):
        link_path = repo_root / link_name
        if not link_path.is_symlink():
            errors.append(f"[control-plane] {link_name} must be a symlink to AGENTS.md")
        elif os.readlink(link_path) != "AGENTS.md":
            errors.append(f"[control-plane] {link_name} symlink target must be AGENTS.md")
    return errors


def check_control_plane_ref(repo_root: pathlib.Path, ref: str) -> list[str]:
    """Verify AGENTS.md, GEMINI.md, and CLAUDE.md inside git ref."""
    errors: list[str] = []
    out = run_git(repo_root, ["ls-tree", ref, "AGENTS.md", "GEMINI.md", "CLAUDE.md"])
    entries: dict[str, tuple[str, str]] = {}
    for line in out.splitlines():
        meta, path = line.split("\t", 1)
        mode, _obj_type, obj_sha = meta.split(" ", 2)
        entries[path] = (mode, obj_sha)

    if "AGENTS.md" not in entries or entries["AGENTS.md"][0] == "120000":
        errors.append(f"[control-plane] {ref}:AGENTS.md missing or is a symlink")
    else:
        blob = run_git(repo_root, ["cat-file", "-p", entries["AGENTS.md"][1]], binary=True)
        line_count = len(blob.decode("utf-8", errors="replace").splitlines())
        if line_count > MAX_AGENTS_LINES:
            errors.append(
                f"[control-plane] {ref}:AGENTS.md exceeds {MAX_AGENTS_LINES} lines ({line_count})"
            )

    for link_name in ("GEMINI.md", "CLAUDE.md"):
        if link_name not in entries:
            errors.append(f"[control-plane] {ref}:{link_name} missing")
            continue
        mode, obj_sha = entries[link_name]
        if mode != "120000":
            errors.append(f"[control-plane] {ref}:{link_name} must be a git symlink (120000)")
            continue
        target = run_git(repo_root, ["cat-file", "-p", obj_sha], binary=True).decode("utf-8", errors="replace")
        if target != "AGENTS.md":
            errors.append(f"[control-plane] {ref}:{link_name} symlink target must be AGENTS.md")
    return errors


def parse_unified_diff_added_lines(diff_text: str) -> list[tuple[str, int, str]]:
    """Extract (file_path, new_line_no, line_text) for added lines in a git diff."""
    results: list[tuple[str, int, str]] = []
    cur_file = "<unknown>"
    new_line = 0
    for line in diff_text.splitlines():
        if line.startswith("+++ "):
            target = line[4:].strip()
            cur_file = target[2:] if target.startswith("b/") else target
        elif line.startswith("@@ "):
            m = re.search(r"\+(\d+)(?:,\d+)?", line)
            if m:
                new_line = int(m.group(1))
        elif line.startswith("+") and not line.startswith("+++"):
            results.append((cur_file, new_line, line[1:]))
            new_line += 1
        elif not line.startswith("-") and not line.startswith("\\"):
            new_line += 1
    return results


def scan_repo_working_tree(
    repo_root: pathlib.Path,
    deny_patterns: list[tuple[str, re.Pattern[str]]],
    allow_patterns: list[re.Pattern[str]],
) -> list[str]:
    """Scan working-tree tracked/staged files and staged diff."""
    findings = check_control_plane_fs(repo_root)
    seen: set[str] = set()

    def add_finding(item: str) -> None:
        if item not in seen:
            seen.add(item)
            findings.append(item)

    raw_paths = run_git(repo_root, ["ls-files", "-z"], binary=True)
    rel_paths = [p.decode("utf-8", errors="replace") for p in raw_paths.split(b"\x00") if p]

    for rel_path in rel_paths:
        bad_path = is_forbidden_path(rel_path)
        if bad_path:
            add_finding(f"[{bad_path}] {rel_path}")
        full_path = repo_root / rel_path
        if not full_path.is_file() or full_path.is_symlink():
            continue
        try:
            data = full_path.read_bytes()
        except OSError:
            continue
        if is_binary_bytes(data):
            continue
        lines = enumerate(data.decode("utf-8", errors="replace").splitlines(), 1)
        for item in scan_lines(rel_path, lines, deny_patterns, allow_patterns):
            add_finding(item)

    staged_diff = run_git(repo_root, ["diff", "--cached", "--no-color", "-U0"])
    by_file: dict[str, list[tuple[int, str]]] = {}
    for file_path, line_no, text in parse_unified_diff_added_lines(staged_diff):
        by_file.setdefault(file_path, []).append((line_no, text))
    for file_path, lines in by_file.items():
        for item in scan_lines(f"staged:{file_path}", lines, deny_patterns, allow_patterns):
            add_finding(item)

    return findings


def read_git_blobs_batch(repo_root: pathlib.Path, shas: list[str]) -> dict[str, bytes]:
    """Read git blobs in a single cat-file --batch process."""
    if not shas:
        return {}
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "cat-file", "--batch"],
        input=("".join(f"{sha}\n" for sha in shas)).encode("utf-8"),
        capture_output=True,
        check=True,
    )
    out = proc.stdout
    blobs: dict[str, bytes] = {}
    pos = 0
    for _ in shas:
        nl = out.find(b"\n", pos)
        if nl == -1:
            break
        header = out[pos:nl].decode("utf-8", errors="replace")
        pos = nl + 1
        parts = header.split(" ")
        if len(parts) < 3 or parts[1] == "missing":
            continue
        sha, _obj_type, size_str = parts[0], parts[1], parts[2]
        size = int(size_str)
        blobs[sha] = out[pos : pos + size]
        pos += size + 1  # trailing newline
    return blobs


def scan_ref_and_commits(
    repo_root: pathlib.Path,
    ref: str,
    base_ref: str | None,
    deny_patterns: list[tuple[str, re.Pattern[str]]],
    allow_patterns: list[re.Pattern[str]],
) -> list[str]:
    """Scan tree at ref and added diff lines in commit range base_ref..ref."""
    findings = check_control_plane_ref(repo_root, ref)
    tree_out = run_git(repo_root, ["ls-tree", "-r", "-z", ref], binary=True)
    blob_entries: list[tuple[str, str]] = []
    for raw_entry in tree_out.split(b"\x00"):
        if not raw_entry:
            continue
        meta_b, path_b = raw_entry.split(b"\t", 1)
        meta = meta_b.decode("utf-8", errors="replace")
        rel_path = path_b.decode("utf-8", errors="replace")
        mode, obj_type, sha = meta.split(" ", 2)
        bad_path = is_forbidden_path(rel_path)
        if bad_path:
            findings.append(f"[{bad_path}] {ref}:{rel_path}")
        if obj_type == "blob" and mode != "120000":
            blob_entries.append((rel_path, sha))

    blobs = read_git_blobs_batch(repo_root, [sha for _, sha in blob_entries])
    for rel_path, sha in blob_entries:
        data = blobs.get(sha, b"")
        if is_binary_bytes(data):
            continue
        lines = enumerate(data.decode("utf-8", errors="replace").splitlines(), 1)
        findings.extend(scan_lines(f"{ref}:{rel_path}", lines, deny_patterns, allow_patterns))

    if base_ref and not ZERO_SHA_RE.match(base_ref):
        rev_args = [f"{base_ref}..{ref}"]
    else:
        rev_args = [ref, "--not", "--remotes"]

    changed_names = run_git(
        repo_root,
        ["log", "-m", "--diff-filter=d", "--name-only", "--pretty=format:", "-z", *rev_args],
        binary=True,
    )
    seen_paths: set[str] = set()
    for raw_name in changed_names.split(b"\x00"):
        rel_path = raw_name.decode("utf-8", errors="replace").strip("\n")
        if not rel_path or rel_path in seen_paths:
            continue
        seen_paths.add(rel_path)
        bad_path = is_forbidden_path(rel_path)
        if bad_path:
            findings.append(f"[{bad_path}] commit-range:{rel_path}")

    meta_raw = run_git(
        repo_root,
        ["log", "--format=%H%x00%an <%ae>%x00%cn <%ce>%x00%B%x1e", *rev_args],
        binary=True,
    )
    for rec in meta_raw.split(b"\x1e"):
        rec = rec.strip(b"\n")
        if not rec:
            continue
        fields = [f.decode("utf-8", errors="replace") for f in rec.split(b"\x00")]
        if len(fields) < 4:
            continue
        sha12 = fields[0][:12]
        meta_lines: list[tuple[int, str]] = [
            (1, fields[1]),
            (2, fields[2]),
        ]
        for offset, msg_line in enumerate(fields[3].splitlines(), 3):
            meta_lines.append((offset, msg_line))
        findings.extend(scan_lines(f"commit-meta:{sha12}", meta_lines, deny_patterns, allow_patterns))

    patch_text = run_git(
        repo_root, ["log", "-m", "-p", "--diff-filter=d", "--no-color", "-U0", *rev_args]
    )
    current_commit = ref
    current_file = "<unknown>"
    new_line = 0
    commit_lines: dict[str, list[tuple[int, str]]] = {}
    for line in patch_text.splitlines():
        if line.startswith("commit "):
            current_commit = line.split(" ", 2)[1][:12]
        elif line.startswith("+++ "):
            target = line[4:].strip()
            current_file = target[2:] if target.startswith("b/") else target
        elif line.startswith("@@ "):
            m = re.search(r"\+(\d+)(?:,\d+)?", line)
            if m:
                new_line = int(m.group(1))
        elif line.startswith("+") and not line.startswith("+++"):
            key = f"commit:{current_commit}:{current_file}"
            commit_lines.setdefault(key, []).append((new_line, line[1:]))
            new_line += 1
        elif not line.startswith("-") and not line.startswith("\\"):
            new_line += 1

    for key, lines in commit_lines.items():
        findings.extend(scan_lines(key, lines, deny_patterns, allow_patterns))
    return findings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check public repository hygiene.")
    parser.add_argument("--check-ref", help="Git ref/SHA to validate (tree + commit range).")
    parser.add_argument("--base", help="Base ref/SHA for commit range checks.")
    parser.add_argument(
        "--denylist",
        default=os.environ.get("PUBLIC_HYGIENE_DENYLIST_FILE") or DEFAULT_DENYLIST_PATH,
        help="Path to external regex denylist file.",
    )
    parser.add_argument(
        "--require-denylist",
        action="store_true",
        help="Fail closed if the external denylist file is missing or empty.",
    )
    args = parser.parse_args(argv)

    try:
        repo_root = pathlib.Path(
            subprocess.check_output(
                ["git", "rev-parse", "--show-toplevel"],
                cwd=str(pathlib.Path(__file__).resolve().parent),
                text=True,
            ).strip()
        )

        deny_patterns, allow_patterns, denylist_ok = load_denylist(
            args.denylist, args.require_denylist
        )
        if not denylist_ok:
            return 1

        if args.check_ref:
            findings = scan_ref_and_commits(
                repo_root, args.check_ref, args.base, deny_patterns, allow_patterns
            )
        else:
            findings = scan_repo_working_tree(repo_root, deny_patterns, allow_patterns)
    except subprocess.CalledProcessError as exc:
        print(f"FAIL: git command failed (rc={exc.returncode}): {exc.cmd}", file=sys.stderr)
        return 1

    if findings:
        print(f"FAIL: {len(findings)} public hygiene violation(s) detected:", file=sys.stderr)
        for item in findings:
            print(f"  - {item}", file=sys.stderr)
        return 1

    mode_label = f"ref {args.check_ref}" if args.check_ref else "working tree"
    print(f"OK: public hygiene check passed ({mode_label}).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
