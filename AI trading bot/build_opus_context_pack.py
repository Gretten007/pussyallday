#!/usr/bin/env python3
"""
Bygger en kompakt, delbar kontekstpakke av trading-bot-prosjektet.

Eksempel:
  python build_opus_context_pack.py
  python build_opus_context_pack.py --output opus48_context_pack.md --max-total-bytes 1200000
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable


DEFAULT_OUTPUT = "opus48_context_pack.md"

# Prioriterte filer som nesten alltid er nyttige for modell-review.
PINNED_FILES = [
    "README.md",
    "dashboard_config.json",
    "alpha_review_latest.json",
    "backtesting_layer.py",
    "backtest.py",
    "policy_v3.py",
    "runtime_config.py",
    "supervisor.py",
    "coordinator.py",
    "news_agent.py",
    "polymarket_calib.py",
    "portfolio_autoscale_guardian.py",
    "start_runtime_single.ps1",
    "live_readiness_gate.py",
]

INCLUDE_PATTERNS = [
    "*agent.py",
    "*review*.py",
    "*guardian*.py",
    "*.ps1",
    "*.md",
    "bot_state_*.json",
]

EXCLUDE_DIRS = {
    ".git",
    ".venv",
    "venv",
    "__pycache__",
    "logs",
    "data/regime_cache",
    "node_modules",
}

EXCLUDE_FILES = {
    DEFAULT_OUTPUT,
    "brain.json",
}

SECRET_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"(?i)(api[_-]?key\s*[=:]\s*[\"'])[^\"'\n]+([\"'])"), r"\1***REDACTED***\2"),
    (re.compile(r"(?i)(secret\s*[=:]\s*[\"'])[^\"'\n]+([\"'])"), r"\1***REDACTED***\2"),
    (re.compile(r"(?i)(token\s*[=:]\s*[\"'])[^\"'\n]+([\"'])"), r"\1***REDACTED***\2"),
    (re.compile(r"(?i)(pass(word)?\s*[=:]\s*[\"'])[^\"'\n]+([\"'])"), r"\1***REDACTED***\3"),
]


@dataclass
class PackedFile:
    rel_path: str
    lang: str
    content: str
    truncated: bool
    bytes_kept: int
    bytes_total: int


def guess_lang(path: str) -> str:
    ext = Path(path).suffix.lower()
    return {
        ".py": "python",
        ".json": "json",
        ".md": "markdown",
        ".ps1": "powershell",
        ".bat": "bat",
        ".txt": "text",
        ".yml": "yaml",
        ".yaml": "yaml",
    }.get(ext, "text")


def should_exclude_dir(root: Path, d: Path) -> bool:
    rel = d.relative_to(root).as_posix()
    return rel in EXCLUDE_DIRS or d.name in EXCLUDE_DIRS


def iter_project_files(root: Path) -> Iterable[Path]:
    for cur, dirs, files in os.walk(root):
        cur_path = Path(cur)
        dirs[:] = [d for d in dirs if not should_exclude_dir(root, cur_path / d)]
        for name in files:
            if name in EXCLUDE_FILES:
                continue
            p = cur_path / name
            rel = p.relative_to(root).as_posix()
            if any(rel == f for f in PINNED_FILES):
                yield p
                continue
            if any(fnmatch.fnmatch(name, pat) for pat in INCLUDE_PATTERNS):
                yield p


def read_text_safe(path: Path) -> tuple[str, int]:
    raw = path.read_bytes()
    try:
        return raw.decode("utf-8"), len(raw)
    except UnicodeDecodeError:
        return raw.decode("utf-8", errors="replace"), len(raw)


def redact(text: str) -> str:
    out = text
    for pat, repl in SECRET_PATTERNS:
        out = pat.sub(repl, out)
    return out


def trim_to_bytes(text: str, max_bytes: int) -> tuple[str, bool, int]:
    b = text.encode("utf-8")
    if len(b) <= max_bytes:
        return text, False, len(b)

    cut = b[:max_bytes]
    while True:
        try:
            s = cut.decode("utf-8")
            break
        except UnicodeDecodeError:
            cut = cut[:-1]
            if not cut:
                return "", True, 0
    return s, True, len(cut)


def git_sha(root: Path) -> str:
    try:
        out = subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], cwd=root, stderr=subprocess.DEVNULL)
        return out.decode("utf-8", errors="replace").strip()
    except Exception:
        return "unknown"


def build_pack(
    root: Path,
    output: Path,
    max_file_bytes: int,
    max_total_bytes: int,
    max_files: int,
) -> dict:
    all_files = sorted(set(iter_project_files(root)), key=lambda p: p.relative_to(root).as_posix())

    # Legg pinned-filer først i deterministisk rekkefolge.
    pinned_order = {name: i for i, name in enumerate(PINNED_FILES)}

    def sort_key(p: Path):
        rel = p.relative_to(root).as_posix()
        if rel in pinned_order:
            return (0, pinned_order[rel], rel)
        return (1, 9999, rel)

    files = sorted(all_files, key=sort_key)

    packed: list[PackedFile] = []
    total_kept = 0

    for p in files:
        if len(packed) >= max_files:
            break
        rel = p.relative_to(root).as_posix()
        text, byte_total = read_text_safe(p)
        text = redact(text)
        body, truncated, kept = trim_to_bytes(text, max_file_bytes)

        if total_kept + kept > max_total_bytes:
            remaining = max_total_bytes - total_kept
            if remaining <= 0:
                break
            body, truncated2, kept2 = trim_to_bytes(text, remaining)
            truncated = truncated or truncated2
            kept = kept2

        packed.append(
            PackedFile(
                rel_path=rel,
                lang=guess_lang(rel),
                content=body,
                truncated=truncated,
                bytes_kept=kept,
                bytes_total=byte_total,
            )
        )
        total_kept += kept
        if total_kept >= max_total_bytes:
            break

    now = datetime.now(timezone.utc).isoformat()
    meta = {
        "generated_utc": now,
        "project_root": str(root),
        "git_sha": git_sha(root),
        "files_included": len(packed),
        "bytes_included": total_kept,
        "max_files": max_files,
        "max_file_bytes": max_file_bytes,
        "max_total_bytes": max_total_bytes,
    }

    lines: list[str] = []
    lines.append("# Opus 4.8 Context Pack")
    lines.append("")
    lines.append("## Metadata")
    lines.append("")
    lines.append("```json")
    lines.append(json.dumps(meta, indent=2, ensure_ascii=False))
    lines.append("```")
    lines.append("")
    lines.append("## Suggested Prompt")
    lines.append("")
    lines.append(
        "Please review this trading bot project pack. Focus on:\n"
        "1) logic bugs and hidden failure modes,\n"
        "2) risk management flaws or overfitting risks,\n"
        "3) execution/runtime stability risks,\n"
        "4) highest ROI improvements with minimal code change.\n"
        "Return: (a) top 10 findings by severity, (b) concrete patch suggestions, (c) quick validation checklist."
    )
    lines.append("")
    lines.append("## Files")
    lines.append("")

    for item in packed:
        lines.append(f"### {item.rel_path}")
        lines.append("")
        if item.truncated:
            lines.append(
                f"_Truncated: kept {item.bytes_kept} bytes of {item.bytes_total} bytes._"
            )
            lines.append("")
        lines.append(f"```{item.lang}")
        lines.append(item.content.rstrip("\n"))
        lines.append("```")
        lines.append("")

    output.write_text("\n".join(lines), encoding="utf-8")

    return {
        "meta": meta,
        "output": str(output),
        "files": [pf.rel_path for pf in packed],
    }


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Build Opus context pack for AI trading bot")
    ap.add_argument("--root", default=".", help="Project root (default: current dir)")
    ap.add_argument("--output", default=DEFAULT_OUTPUT, help="Output markdown file")
    ap.add_argument("--max-file-bytes", type=int, default=75000, help="Max bytes per file")
    ap.add_argument("--max-total-bytes", type=int, default=1200000, help="Max total bytes in pack")
    ap.add_argument("--max-files", type=int, default=60, help="Max number of files")
    return ap.parse_args()


def main() -> int:
    args = parse_args()
    root = Path(args.root).resolve()
    output = Path(args.output)
    if not output.is_absolute():
        output = root / output

    result = build_pack(
        root=root,
        output=output,
        max_file_bytes=args.max_file_bytes,
        max_total_bytes=args.max_total_bytes,
        max_files=args.max_files,
    )

    print(json.dumps(result["meta"], indent=2, ensure_ascii=False))
    print(f"Output: {result['output']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
