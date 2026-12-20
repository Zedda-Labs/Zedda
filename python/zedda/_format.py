"""
zedda._format — shared formatting and display helpers.

FIX P-M2 / Batch 7: Extracted from __init__.py to reduce module size
and eliminate 6× duplicated copies of these helpers across the codebase.
Internal — not part of the public API.
"""

from __future__ import annotations

import contextlib
import math
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any


_SECRET_PATTERNS = re.compile(
    r"(?:"
    r"gsk_[A-Za-z0-9_-]{20,}"
    r"|sk-[A-Za-z0-9_-]{20,}"
    r"|Bearer\s+[A-Za-z0-9._~+/=-]{8,}"
    r")",
    re.IGNORECASE,
)


def redact_secrets(text: str) -> str:
    """Redact API keys and bearer tokens from error or diagnostic strings."""

    def _mask(match: re.Match[str]) -> str:
        val = match.group(0)
        low = val.lower()
        if low.startswith("gsk_"):
            return "gsk_***REDACTED***"
        if low.startswith("bearer"):
            return "Bearer ***REDACTED***"
        return "sk-***REDACTED***"

    return _SECRET_PATTERNS.sub(_mask, str(text))


def rich_escape(value: Any) -> str:
    """Escape Rich console markup tags so untrusted strings render literally."""
    s = str(value)
    try:
        from rich.markup import escape as _rich_escape

        return str(_rich_escape(s))
    except Exception:
        return s.replace("[", "\\[")


def sha256_file(path: str | Path, chunk_size: int = 1024 * 1024) -> str:
    """Compute SHA-256 hex digest using bounded chunked streaming I/O."""
    import hashlib

    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(chunk_size)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def atomic_write_text(
    target_path: str | Path, content: str, encoding: str = "utf-8"
) -> Path:
    """Atomically write UTF-8 text via a sibling temporary file + os.replace."""
    resolved = Path(target_path).resolve()
    parent = resolved.parent
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".tmp_{resolved.stem}_",
        suffix=resolved.suffix,
        dir=parent,
    )
    try:
        with os.fdopen(fd, "w", encoding=encoding) as handle:
            handle.write(content)
            handle.flush()
        os.replace(tmp_name, resolved)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise
    return resolved


def format_num(val: float | int | None, is_integer: bool = False) -> str:
    """Format a numeric value for clean terminal display."""
    if val is None or not math.isfinite(val):
        return "N/A"
    if val == 0.0:
        return "0"
    if is_integer:
        return f"{int(val):,}"
    abs_val = abs(val)
    if abs_val >= 1_000_000:
        return f"{val:,.0f}"
    elif abs_val >= 1_000:
        return f"{val:,.1f}"
    elif abs_val >= 1:
        return f"{val:.4f}"
    elif abs_val >= 0.001:
        return f"{val:.6f}"
    else:
        return f"{val:.2e}"


def format_ci(val: float) -> str:
    """Format a confidence-interval value."""
    if val == 0.0:
        return "0"
    abs_val = abs(val)
    if abs_val >= 1_000:
        return f"{val:,.1f}"
    elif abs_val >= 1:
        return f"{val:.1f}"
    elif abs_val >= 0.01:
        return f"{val:.2f}"
    else:
        return f"{val:.2g}"


def format_scan_time(ms: float) -> str:
    """Format a scan time in ms as either seconds or ms."""
    return f"{ms / 1000:.1f} sec" if ms >= 10_000 else f"{ms:.0f} ms"


def quality_label(score: int | float) -> tuple[str, str]:
    """Return (rich_color, label) for a quality score 0-100.

    Replaces 6 duplicated copies of this threshold logic.
    """
    if score >= 95:
        return "cyan", "PRISTINE"
    if score >= 80:
        return "green", "GOOD"
    if score >= 60:
        return "yellow", "FAIR"
    return "red", "POOR"


def render_quality_bar(score: int | float) -> str:
    """Render a 10-character progress bar for a quality score 0-100.

    Replaces 4 duplicated copies of this bar-rendering logic.
    """
    filled = max(0, min(10, int(score) // 10))
    try:
        encoding = getattr(sys.stdout, "encoding", "utf-8") or "utf-8"
        "█░".encode(encoding)
        return "█" * filled + "░" * (10 - filled)
    except (UnicodeEncodeError, LookupError):
        return "=" * filled + "-" * (10 - filled)


def render_sparkline_text(histogram_bins: list[int] | tuple | Any) -> str:
    """Render an 8-character UTF-8 sparkline from 16 numeric histogram bins.

    Uses Unicode block characters:  ▂▃▄▅▆▇█
    """
    if not histogram_bins or not any(histogram_bins):
        return "[dim]—[/dim]"

    raw_bins = list(histogram_bins)
    if len(raw_bins) == 16:
        bins = [raw_bins[i] + raw_bins[i + 1] for i in range(0, 16, 2)]
    else:
        bins = raw_bins

    try:
        encoding = getattr(sys.stdout, "encoding", "utf-8") or "utf-8"
        enc_norm = encoding.lower().replace("-", "").replace("_", "")
        if enc_norm in ("cp1252", "cp437", "cp850", "ascii", "charmap"):
            blocks = (" ", ".", ":", "-", "+", "=", "#", "%", "@")
        else:
            " ▁▂▃▄▅▆▇█".encode(encoding)
            blocks = (" ", "▁", "▂", "▃", "▄", "▅", "▆", "▇", "█")
    except (UnicodeEncodeError, LookupError):
        blocks = (" ", ".", ":", "-", "+", "=", "#", "%", "@")

    max_val = max(bins)
    if max_val <= 0:
        return "[dim]—[/dim]"

    chars = []
    for count in bins:
        if count <= 0:
            chars.append(" ")
        else:
            idx = max(1, min(8, int(round((count / max_val) * 8))))
            chars.append(blocks[idx])
    return "".join(chars)


def compute_display_name(path, is_temp: bool, label: str = "<DataFrame>") -> str:
    """Compute the display name for a file/DataFrame input.

    Replaces 6 duplicated copies of this conditional across
    profile/compare/fix/ml_ready/warnings/clean.
    """
    if is_temp:
        return label
    if isinstance(path, (str, Path)):
        return Path(path).name
    return label


def safe_col_name(name: str) -> str:
    """Return repr(name) — safe for use inside generated Python code.

    SEC-P01: Uses repr() to properly escape all special characters,
    preventing code injection via malicious column names in CSV files.
    """
    return repr(name)


def safe_symbol(sym: str, fallback: str) -> str:
    """Return sym if the current stdout encoding supports it, else fallback."""
    try:
        encoding = getattr(sys.stdout, "encoding", "utf-8") or "utf-8"
        enc_norm = encoding.lower().replace("-", "").replace("_", "")
        if enc_norm in ("cp1252", "cp437", "cp850", "ascii", "charmap"):
            if any(ord(c) > 127 for c in sym):
                return fallback
        sym.encode(encoding)
        return sym
    except (UnicodeEncodeError, LookupError):
        return fallback


def section_header(title: str, width: int = 55) -> str:
    """Return a ──── Title ──── style Rich-formatted section header."""
    ch = safe_symbol("─", "-")
    left = ch * 14
    right_len = max(1, width - 14 - len(title) - 2)
    right = ch * right_len
    return f"[dim]{left}[/dim] [bold]{title}[/bold] [dim]{right}[/dim]"


_section_header = section_header


def render_shape_descriptor(col: Any, total_rows: int = 0) -> str:
    """Render a hybrid shape descriptor (classification label for continuous, percentage split for discrete)."""
    try:
        encoding = getattr(sys.stdout, "encoding", "utf-8") or "utf-8"
        enc_norm = encoding.lower().replace("-", "").replace("_", "")
        has_unicode = enc_norm not in ("cp1252", "cp437", "cp850", "ascii", "charmap")
    except (UnicodeEncodeError, LookupError):
        has_unicode = False

    uniq = getattr(col, "unique_exact", None)
    if uniq is None or getattr(col, "exact_numeric_overflowed", False):
        uniq = getattr(col, "unique_approx", 0) or 0

    non_null = getattr(col, "non_null_count", 0)
    if non_null <= 0 and total_rows > 0:
        non_null = int(
            round(total_rows * (1.0 - getattr(col, "null_pct", 0.0) / 100.0))
        )

    v_sep = "│" if has_unicode else "|"

    if getattr(col, "valid_count", 1) == 0 or (total_rows > 0 and non_null == 0):
        return "All-Null"

    skew = getattr(col, "skewness", 0.0)
    skew = 0.0 if skew is None or not math.isfinite(skew) else float(skew)

    # 1. Discrete / Binary Column handling (unique <= 5)
    if uniq > 0 and uniq <= 5:
        mean_v = getattr(col, "mean", None)
        val_min = getattr(col, "val_min", None)
        val_max = getattr(col, "val_max", None)

        if (
            uniq == 2
            and val_min == 0
            and val_max == 1
            and mean_v is not None
            and 0 <= mean_v <= 1
        ):
            pct1 = int(round(mean_v * 100))
            pct0 = 100 - pct1
            return f"0: {pct0}% {v_sep} 1: {pct1}%"

        return f"Discrete ({int(uniq)} vals)"

    # 2. High Cardinality / ID Column handling (symmetric continuous or ID-like)
    if (
        total_rows > 0
        and abs(skew) <= 0.5
        and (uniq >= total_rows or getattr(col, "is_high_cardinality", False))
    ):
        icon = "▰ " if has_unicode else ""
        return f"{icon}Uniform"

    # 3. Continuous Column handling via Skewness & Distribution
    if skew > 1.2:
        icon = "📉 " if has_unicode else ""
        return f"{icon}Right-Skewed"
    elif skew < -1.2:
        icon = "📉 " if has_unicode else ""
        return f"{icon}Left-Skewed"
    elif -0.5 <= skew <= 0.5:
        icon = "📈 " if has_unicode else ""
        return f"{icon}Normal"
    else:
        icon = "📉 " if has_unicode else ""
        return f"{icon}Skewed"
