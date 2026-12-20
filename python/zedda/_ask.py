"""
zedda._ask - Natural language question answering engine.

Extracted from __init__.py during Phase 5.11 migration.
Internal module.
"""

from __future__ import annotations

import math
import re
import time
from pathlib import Path
from typing import Any


from ._constants import (
    ASK_ALLOWED_EXT as _ASK_ALLOWED_EXT,
    ASK_BLOCKED_ROOTS as _ASK_BLOCKED_ROOTS,
    AI_PRICING as _AI_PRICING,
    AI_DEFAULT_MODEL as _AI_DEFAULT_MODEL,
    AI_ENDPOINT as _AI_ENDPOINT,
)
from ._engine import scan as _scan_wrapper
from ._errors import ZeddaError
from ._format import format_num as _format_num, safe_symbol as _safe_symbol
from ._profile_print import _RICH_AVAILABLE, _console, rich_escape, _quality_score
from ._resolve import resolve_input as _resolve_input, cleanup_temp as _cleanup_temp

# ── SEC-Q03: Extension allowlist for ask() ───────────────────────

# ── SEC-Q02: Blocked OS root paths (case-insensitive path containment) ─
# FIX P-H1: Use Path objects + Path.relative_to() so '/rootkit/x.csv' no
# longer matches '/root'. Containment is checked in _ask_validate_path.

# ── Zedda AI pricing table (internal — never shown to user) ──────

# ── Default AI model (internal — not exposed to user) ───────────

# ── AI system prompt (internal) ──────────────────────────────────
_AI_SYSTEM_PROMPT = (
    "You are Zedda AI, an expert data analyst assistant built into the Zedda "
    "data profiling library. You answer concise, practical questions about "
    "datasets based on their statistical profile. "
    "Format your response with clear sections using labels like "
    "'Drop immediately:', 'Drop or transform:', 'Keep:' when recommending "
    "column actions. Keep answers under 400 words. "
    "Never mention Groq, LLaMA, any model name, or any API. "
    "Always respond as if you are Zedda's own built-in intelligence."
)

# ── Domain signals for Pattern B ─────────────────────────────────
_DOMAIN_SIGNALS: dict = {
    "fraud": {
        "question_keywords": ["fraud"],
        "col_keywords": ["fraud", "isfraud", "is_fraud", "fraudulent"],
        "needs_amount": True,
        "needs_timestamp": True,
        "positive_label": "fraud / anomaly detection",
    },
    "churn": {
        "question_keywords": ["churn"],
        "col_keywords": ["churn", "is_churn", "churned"],
        "needs_amount": False,
        "needs_timestamp": False,
        "positive_label": "churn prediction",
    },
    "regression": {
        "question_keywords": [
            "regression",
            "predict",
            "price prediction",
            "sales forecast",
        ],
        "col_keywords": [
            "price",
            "salary",
            "revenue",
            "sales",
            "score",
            "value",
            "amount",
        ],
        "needs_amount": False,
        "needs_timestamp": False,
        "positive_label": "regression / prediction",
    },
    "classification": {
        "question_keywords": ["classification", "classify"],
        "col_keywords": ["class", "label", "target", "category", "type"],
        "needs_amount": False,
        "needs_timestamp": False,
        "positive_label": "classification",
    },
    "recommendation": {
        "question_keywords": ["recommendation", "recommend", "collaborative filtering"],
        "col_keywords": ["rating", "user_id", "item_id", "product_id", "movie_id"],
        "needs_amount": False,
        "needs_timestamp": False,
        "positive_label": "recommendation systems",
    },
    "nlp": {
        "question_keywords": ["nlp", "text classification", "sentiment"],
        "col_keywords": ["text", "review", "comment", "description", "content", "body"],
        "needs_amount": False,
        "needs_timestamp": False,
        "positive_label": "NLP / text classification",
    },
    "time_series": {
        "question_keywords": ["time series", "forecasting", "forecast", "temporal"],
        "col_keywords": [],  # triggered by timestamp column presence
        "needs_amount": False,
        "needs_timestamp": True,
        "positive_label": "time-series forecasting",
    },
}


# ─────────────────────────────────────────────────────────────────
#  SEC-Q01 / SEC-Q02 / SEC-Q03: Path validation
# ─────────────────────────────────────────────────────────────────
def _ask_validate_path(path: str) -> None:
    """Validate path for ask(). Raises FileNotFoundError, ValueError, or PermissionError."""
    import os

    # SEC-P02 (carried forward): reject null-byte paths
    if "\x00" in str(path):
        raise ValueError("Path contains null bytes — rejected.")

    # SEC-Q02: block system-critical root paths BEFORE os.path.exists()
    # to avoid filesystem existence probing on protected directories.
    # Resolve both the candidate and blocked root (macOS maps /etc -> /private/etc).
    abs_path = Path(os.path.abspath(path))
    real = Path(os.path.realpath(path))
    for blocked in _ASK_BLOCKED_ROOTS:
        blocked_real = Path(os.path.realpath(blocked))
        for candidate in (abs_path, real):
            for root in (blocked, blocked_real):
                try:
                    candidate.relative_to(root)
                    raise PermissionError(
                        f"Access to system path '{path}' is not allowed."
                    )
                except ValueError:
                    continue

    # SEC-Q03: extension must be in the allowlist (checked before exists())
    ext = os.path.splitext(path)[1].lower()
    if ext not in _ASK_ALLOWED_EXT:
        raise ValueError(
            f"Unsupported format '{ext}'. Supported: "
            + ", ".join(sorted(_ASK_ALLOWED_EXT))
        )

    # SEC-Q01: must exist and be a file
    if not os.path.exists(path):
        raise FileNotFoundError(path)
    if not os.path.isfile(path):
        raise ValueError(f"'{path}' is a directory, not a file.")


# ─────────────────────────────────────────────────────────────────
#  SEC-Q04: Question sanitization
# ─────────────────────────────────────────────────────────────────
def sanitize_question(q: str) -> str:
    """Strip prompt-injection chars, truncate to 500, raise if empty."""
    import re as _re

    q = q.strip()[:500]  # length cap
    q = q.replace('"""', "").replace("'''", "")  # triple-quote removal
    q = _re.sub(r"[\x00-\x1f`<>{}\x7f]", "", q)  # control + injection chars
    q = q.strip()
    if not q:
        raise ValueError("Question cannot be empty after sanitization.")
    return q


_ask_sanitize_question = sanitize_question


# ─────────────────────────────────────────────────────────────────
#  Pattern A — "which columns have more than X% nulls?"
# ─────────────────────────────────────────────────────────────────
def _ask_pattern_a(p: Any, question: str, path: str):
    """
    Returns (answer_text, show_fix_tip, render_kwargs) or None.
    render_kwargs may contain: gradient_rows (list of (label, val, color))
    """
    import re as _re

    q_lower = question.lower()
    if not ("null" in q_lower or "missing" in q_lower):
        return None
    # FIX BUG-10: Support decimal thresholds like "2.5%".
    m = _re.search(r"(\d+\.?\d*)\s*%", question)
    if not m:
        return None

    threshold = float(m.group(1))
    if any(tok in q_lower for tok in ("at most", "no more than", "up to", "<=")):
        op_desc = f"at most {threshold}%"
        matched = sorted(
            [col for col in p.columns if col.null_pct <= threshold],
            key=lambda c: c.null_pct,
        )
    elif any(
        tok in q_lower for tok in ("less than", "under", "below", "fewer than", "<")
    ):
        op_desc = f"less than {threshold}%"
        matched = sorted(
            [col for col in p.columns if col.null_pct < threshold],
            key=lambda c: c.null_pct,
        )
    elif any(tok in q_lower for tok in ("at least", ">=")):
        op_desc = f"at least {threshold}%"
        matched = sorted(
            [col for col in p.columns if col.null_pct >= threshold],
            key=lambda c: c.null_pct,
            reverse=True,
        )
    else:
        op_desc = f"more than {threshold}%"
        matched = sorted(
            [col for col in p.columns if col.null_pct > threshold],
            key=lambda c: c.null_pct,
            reverse=True,
        )

    if not matched:
        answer = f"No columns have {op_desc} nulls."
        return answer, False, {}

    # Build the gradient_rows list used by _render_ask_output
    gradient_rows = []
    lines = []
    for col in matched:
        # Robust null_count: use C++ field directly, fall back to computed
        try:
            null_c = int(col.null_count)
            if null_c == 0 and col.null_pct > 0:
                null_c = int(p.num_rows * col.null_pct / 100)
        except Exception:
            null_c = int(p.num_rows * col.null_pct / 100)

        if col.null_pct > 50:
            color = "red"
        elif col.null_pct > 10:
            color = "yellow"
        else:
            color = "default"

        label = f"{col.name}   {col.null_pct:.1f}%   ({null_c:,} of {p.num_rows:,} rows missing)"
        lines.append(label)
        gradient_rows.append((col.name, col.null_pct, color))

    n = len(matched)
    answer = f"{n} column{'s' if n > 1 else ''} have {op_desc} nulls:\n\n" + "\n".join(
        lines
    )
    return answer, True, {"gradient_rows": gradient_rows}


# ─────────────────────────────────────────────────────────────────
#  Pattern B — "is this dataset good for X?"
# ─────────────────────────────────────────────────────────────────
def _ask_pattern_b(p: Any, question: str):
    """
    Returns (answer_text, show_fix_tip, render_kwargs) or None.
    render_kwargs may contain: checklist_rows (list of (bool, str))
    """
    q_lower = question.lower()

    # Must contain an intent phrase
    intent_phrases = [
        "good for",
        "suitable for",
        "is this dataset",
        "use this for",
        "use for",
        "work for",
        "fit for",
        "best for",
    ]
    if not any(ph in q_lower for ph in intent_phrases):
        return None

    # Find which domain the question is about
    matched_domain = None
    matched_key = None
    for domain_key, signals in _DOMAIN_SIGNALS.items():
        if any(kw in q_lower for kw in signals["question_keywords"]):
            matched_domain = signals
            matched_key = domain_key
            break

    if matched_domain is None:
        return None  # domain not recognized — let LLM handle it

    col_names_lower = {c.name.lower() for c in p.columns}

    # Check for domain-specific column keywords
    domain_col_found = (
        any(kw in cn for kw in matched_domain["col_keywords"] for cn in col_names_lower)
        if matched_domain["col_keywords"]
        else True
    )  # time_series has empty list

    # Check for amount / timestamp columns
    has_amount = any(
        amt in cn
        for amt in ("amount", "price", "value", "balance", "total", "sum")
        for cn in col_names_lower
    )
    has_timestamp = any(
        ts in cn
        for ts in ("date", "time", "_at", "timestamp", "created", "updated")
        for cn in col_names_lower
    )

    # Detect overall dataset type
    best_binary_col = next(
        (
            col
            for col in p.columns
            if col.type_str in ("int", "float")
            and col.unique_approx is not None
            and col.unique_approx <= 2
            and col.val_min == 0
            and col.val_max == 1
        ),
        None,
    )
    if best_binary_col:
        dataset_type = "classification (binary)"
        suggested_target = best_binary_col.name
    elif p.num_numeric > p.num_string:
        dataset_type = "numeric / regression"
        suggested_target = None
    else:
        dataset_type = "tabular / general"
        suggested_target = None

    # Build checklist
    checklist: list = []
    all_ok = True

    if matched_domain["col_keywords"]:
        ok = domain_col_found
        if not ok:
            all_ok = False
        checklist.append(
            (
                ok,
                f"Domain column found ({', '.join(matched_domain['col_keywords'][:3])})...",
            )
        )

    if matched_domain["needs_amount"]:
        ok = has_amount
        if not ok:
            all_ok = False
        checklist.append((ok, "Amount / value column present"))

    if matched_domain["needs_timestamp"]:
        ok = has_timestamp
        if not ok:
            all_ok = False
        checklist.append((ok, "Timestamp / date column present"))

    null_ok = p.overall_null_pct < 30
    if not null_ok:
        all_ok = False
    checklist.append(
        (
            null_ok,
            f"Overall null rate acceptable ({p.overall_null_pct:.1f}%)",
        )
    )
    rows_ok = p.num_rows >= 100
    if not rows_ok:
        all_ok = False
    checklist.append((rows_ok, f"Sufficient row count ({p.num_rows:,} rows)"))

    # Compose answer
    pos_label = matched_domain["positive_label"]
    if all_ok:
        verdict = f"Yes — this dataset looks suitable for {pos_label}."
    else:
        missing_parts = (
            (
                [f"a '{matched_key}'-related column"]
                if matched_domain["col_keywords"] and not domain_col_found
                else []
            )
            + (
                ["amount/value columns"]
                if matched_domain["needs_amount"] and not has_amount
                else []
            )
            + (
                ["timestamp/date columns"]
                if matched_domain["needs_timestamp"] and not has_timestamp
                else []
            )
        )
        quality_gaps = []
        if not null_ok:
            quality_gaps.append(
                f"lower missingness (currently {p.overall_null_pct:.1f}% overall nulls)"
            )
        if not rows_ok:
            quality_gaps.append(f"at least 100 rows (currently {p.num_rows:,})")
        reasons = (
            ", ".join(missing_parts + quality_gaps) or "the required domain columns"
        )
        verdict = (
            f"No — this dataset is not yet suitable for {pos_label}.\n"
            f"Suggestion: Ensure the dataset includes {reasons}."
        )

    detail_lines = [f"Dataset type detected: {dataset_type}"]
    if suggested_target:
        detail_lines.append(f"Suggested target column: '{suggested_target}'")

    answer = verdict + "\n\n" + "\n".join(detail_lines)
    return answer, False, {"checklist_rows": checklist, "verdict_yes": all_ok}


# ─────────────────────────────────────────────────────────────────
#  Pattern C — "what is the X rate by Y?"
# ─────────────────────────────────────────────────────────────────
def _match_ask_column(columns: Any, hint: str) -> Any:
    """Resolve a column mention without matching short words inside unrelated text."""
    import re as _re

    hint_l = hint.strip().strip("`'\"").lower()
    if not hint_l:
        return None
    for col in columns:
        if col.name.lower() == hint_l:
            return col
    hint_tokens = set(_re.findall(r"[a-z0-9_]+", hint_l))
    for col in columns:
        if col.name.lower() in hint_tokens:
            return col
    if len(hint_l) >= 3:
        for col in columns:
            if hint_l in col.name.lower():
                return col
    candidates = [
        col for col in columns if len(col.name) >= 3 and col.name.lower() in hint_l
    ]
    if candidates:
        return max(candidates, key=lambda c: len(c.name))
    return None


def _ask_pattern_c(p: Any, question: str, path: str):
    """
    Performs a pandas groupby on the dataset.
    Returns (answer_text, show_fix_tip, render_kwargs) or None.
    render_kwargs may contain: gradient_rows (list of (label, value, color))
    """
    import os as _os
    import re as _re

    q_lower = question.lower()

    # Pattern: "X rate/mean/average by Y" or "average X by Y"
    m = _re.search(
        r"(?:(\w[\w\s]*?)\s+)?(?:rate|mean|average|avg)\s+(?:of\s+)?([\w\s]+?)\s+by\s+([\w\s]+)",
        q_lower,
    )
    if not m:
        # Simpler fallback: "X by Y"
        m2 = _re.search(r"([\w]+(?:\s+[\w]+)*)\s+by\s+([\w]+(?:\s+[\w]+)*)", q_lower)
        if not m2:
            return None
        target_hint = m2.group(1).strip()
        group_hint = m2.group(2).strip()
    else:
        target_hint = (m.group(2) or "").strip()
        group_hint = (m.group(3) or "").strip()

    target_col = _match_ask_column(p.columns, target_hint)
    group_col = _match_ask_column(p.columns, group_hint)

    if target_col is None or group_col is None:
        return None
    if target_col.name == group_col.name:
        return None
    if target_col.type_str not in ("int", "float"):
        return None
    if (
        group_col.unique_approx is None or group_col.unique_approx > 50
    ):  # too many groups — would produce noise
        return None

    # SEC-Q: 2 GB file-size guard
    try:
        file_bytes = _os.path.getsize(path)
    except Exception:
        file_bytes = 0

    if file_bytes > 2 * 1024**3:
        # Friendly message, not a silent skip
        answer = (
            f"This dataset is too large for an inline groupby analysis "
            f"(file is {file_bytes / 1024**3:.1f} GB).\n"
            f"Try loading a subset into a DataFrame first (e.g. pd.read_csv(path, nrows=1_000_000)) "
            f"and passing it to zd.ask(df, question)."
        )
        return answer, False, {}

    # Lazy pandas import (SEC: no hard dependency)
    try:
        import pandas as _pd
    except ImportError:
        return None  # fall through to Pattern D or LLM

    try:
        ext = _os.path.splitext(path)[1].lower()
        if ext == ".csv":
            df = _pd.read_csv(
                path, nrows=5_000_000, usecols=[group_col.name, target_col.name]
            )
        elif ext == ".parquet":
            # FIX P-M30: Cap parquet reads at 5M rows (was uncapped — a 2GB
            # parquet with 50M rows would OOM a typical workstation).
            # pyarrow doesn't support nrows= directly, but we can read
            # row groups until we hit the cap.
            import pyarrow.parquet as _pq

            _pf = _pq.ParquetFile(path)
            _tables = []
            _rows = 0
            for _rg in range(_pf.metadata.num_row_groups):
                if _rows >= 5_000_000:
                    break
                _t = _pf.read_row_group(_rg, columns=[group_col.name, target_col.name])
                _tables.append(_t)
                _rows += _t.num_rows
            if _tables:
                df = _pd.concat([_t.to_pandas() for _t in _tables], ignore_index=True)
            else:
                return None
        elif ext in (".arrow", ".ipc", ".feather"):
            from ._resolve import load_dataframe

            df = load_dataframe(path, columns=[group_col.name, target_col.name])
            if len(df) > 5_000_000:
                df = df.head(5_000_000)
        else:
            return None
    except Exception:
        return None  # any read failure — fall through gracefully

    try:
        result = (
            df.groupby(group_col.name)[target_col.name]
            .mean()
            .sort_values(ascending=False)
        )
    except Exception:
        return None

    if result.empty:
        return None

    result = result.dropna()
    if result.empty:
        return None

    # 3-color gradient
    max_val = float(result.max())
    min_val = float(result.min())
    val_range = max_val - min_val

    gradient_rows = []
    for grp_val, mean_val in result.items():
        mv = float(mean_val)
        if not math.isfinite(mv):
            continue
        if val_range > 0:
            frac = (mv - min_val) / val_range
        else:
            frac = 1.0
        if frac >= 0.67:
            color = "green"
        elif frac >= 0.33:
            color = "yellow"
        else:
            color = "red"
        gradient_rows.append((str(grp_val), mv, color))

    if not gradient_rows:
        return None

    # Interpretation line
    corr_note = ""
    for cr in p.correlations:
        if {cr.col_a, cr.col_b} == {group_col.name, target_col.name}:
            sign = "positive" if cr.r > 0 else "negative"
            corr_note = (
                f"Strong {sign} correlation (r={cr.r:+.2f}) detected between "
                f"'{group_col.name}' and '{target_col.name}'."
            )
            break
    if not corr_note:
        corr_note = ""

    n_groups = len(gradient_rows)
    answer = (
        f"Mean '{target_col.name}' by '{group_col.name}' ({n_groups} groups):\n\n"
        + "\n".join(f"  {g}: {v:.4g}" for g, v, _ in gradient_rows)
        + (f"\n\n{corr_note}" if corr_note else "")
    )
    return (
        answer,
        False,
        {
            "gradient_rows": gradient_rows,
            "group_label": group_col.name,
            "target_label": target_col.name,
            "corr_note": corr_note,
        },
    )


# ─────────────────────────────────────────────────────────────────
#  Pattern D — General profile lookups (fallback offline)
# ─────────────────────────────────────────────────────────────────
# FIX P-M19: Hoist regex compilation to module scope (was rebuilt on
# every call to _ask_pattern_d — 7 regexes × every ask() call).
_SINGLE_COL_PATTERNS = [
    (
        re.compile(
            r"(?:^|\b)(?:what(?:'s|\s+is)\s+(?:the\s+)?)?mean\s+(?:of\s+)?([^\s?!,]+(?:\s+[^\s?!,]+){0,2})\??$",
            re.I,
        ),
        "mean",
    ),
    (
        re.compile(
            r"(?:^|\b)(?:what(?:'s|\s+is)\s+(?:the\s+)?)?null\s+(?:rate|pct|percent)\s+(?:of\s+)?([^\s?!,]+(?:\s+[^\s?!,]+){0,2})\??$",
            re.I,
        ),
        "null_pct",
    ),
    (
        re.compile(
            r"(?:^|\b)(?:what(?:'s|\s+is)\s+(?:the\s+)?)?type\s+of\s+([^\s?!,]+)\??$",
            re.I,
        ),
        "type_str",
    ),
    (
        re.compile(
            r"(?:^|\b)(?:what(?:'s|\s+is)\s+(?:the\s+)?)?min(?:imum)?\s+(?:of\s+)?([^\s?!,]+)\??$",
            re.I,
        ),
        "val_min",
    ),
    (
        re.compile(
            r"(?:^|\b)(?:what(?:'s|\s+is)\s+(?:the\s+)?)?max(?:imum)?\s+(?:of\s+)?([^\s?!,]+)\??$",
            re.I,
        ),
        "val_max",
    ),
    (
        re.compile(
            r"(?:^|\b)(?:what(?:'s|\s+is)\s+(?:the\s+)?)?stddev\s+(?:of\s+)?([^\s?!,]+)\??$",
            re.I,
        ),
        "stddev",
    ),
    (
        re.compile(
            r"(?:^|\b)(?:what(?:'s|\s+is)\s+(?:the\s+)?)?skewness\s+(?:of\s+)?([^\s?!,]+)\??$",
            re.I,
        ),
        "skewness",
    ),
]

_NON_COL_HINT_WORDS = {
    "dataset",
    "file",
    "table",
    "columns",
    "column",
    "nulls",
    "missing",
    "rows",
    "data",
}


def _ask_pattern_d(p: Any, question: str):
    """
    Returns (answer_text, show_fix_tip, render_kwargs) or None.
    Handles all common profile Q&A without any pandas or network.
    """
    import re as _re

    q_lower = question.lower()
    num_cols = p.num_cols
    num_rows = p.num_rows

    # ── Single-column stat lookups ─────────────────────────────────
    # FIX P-M19: Use module-level compiled patterns (was rebuilding 7
    # regexes on every call).
    for pat, attr in _SINGLE_COL_PATTERNS:
        m = pat.search(question)
        if m:
            col_hint = m.group(1).strip().rstrip("?").strip()
            col_hint_l = col_hint.lower()
            if col_hint_l in _NON_COL_HINT_WORDS:
                continue
            found = _match_ask_column(p.columns, col_hint)
            if found is None:
                if " " in col_hint_l or len(col_hint_l) > 40:
                    continue
                avail = ", ".join(c.name for c in p.columns[:15])
                if len(p.columns) > 15:
                    avail += f" ... ({num_cols - 15} more)"
                return (
                    f"Column '{col_hint}' not found.\nAvailable columns: {avail}",
                    False,
                    {},
                )
            val = getattr(found, attr, None)
            if attr == "mean" and found.type_str not in ("int", "float"):
                return (
                    f"'{found.name}' is a {found.type_str} column — mean is not applicable.",
                    False,
                    {},
                )
            if attr in (
                "val_min",
                "val_max",
                "stddev",
                "skewness",
            ) and found.type_str not in ("int", "float"):
                return (
                    f"'{found.name}' is a {found.type_str} column — {attr} is not applicable.",
                    False,
                    {},
                )
            return (
                f"{attr.replace('_', ' ').title()} of '{found.name}': {val}",
                False,
                {},
            )

    # ── Row count ─────────────────────────────────────────────────
    if any(
        kw in q_lower
        for kw in ("row count", "how many rows", "number of rows", "rows in")
    ):
        sampled = " (sampled)" if p.is_sampled else ""
        return (f"This dataset has {num_rows:,} rows{sampled}.", False, {})

    # ── Column count ──────────────────────────────────────────────
    if any(
        kw in q_lower
        for kw in (
            "column count",
            "how many columns",
            "number of columns",
            "how many features",
        )
    ):
        return (
            f"This dataset has {num_cols} columns "
            f"({p.num_numeric} numeric, {p.num_string} string).",
            False,
            {},
        )

    # ── Quality / ML readiness score ──────────────────────────────
    if any(
        kw in q_lower
        for kw in (
            "quality score",
            "data quality",
            "ml ready",
            "ml-ready",
            "ml readiness",
        )
    ):
        score = _quality_score(p)
        label = "GOOD" if score >= 80 else "FAIR" if score >= 60 else "POOR"
        return (
            f"Data quality score: {score}/100  [{label}]\n"
            f"Breakdown: {p.num_numeric} numeric, {p.num_string} string columns, "
            f"{p.overall_null_pct:.1f}% overall null rate.",
            False,
            {},
        )

    # ── Most-null column ──────────────────────────────────────────
    if any(
        kw in q_lower
        for kw in ("most null", "most missing", "highest null", "worst null")
    ):
        if not p.columns:
            return ("No columns found in dataset.", False, {})
        worst = max(p.columns, key=lambda c: c.null_pct)
        return (
            f"Column with most nulls: '{worst.name}' — {worst.null_pct:.1f}% missing.",
            worst.null_pct > 20,
            {},
        )

    # ── All null/missing columns ──────────────────────────────────
    if any(kw in q_lower for kw in ("null", "missing")):
        null_cols = sorted(
            [c for c in p.columns if c.null_pct > 0],
            key=lambda c: c.null_pct,
            reverse=True,
        )
        if not null_cols:
            return ("No missing values found — all columns are complete.", False, {})
        lines = [f"  {c.name}: {c.null_pct:.1f}% missing" for c in null_cols]
        return (
            f"{len(null_cols)} column(s) have missing values:\n" + "\n".join(lines),
            len(null_cols) > 0,
            {},
        )

    # ── Outlier columns ───────────────────────────────────────────
    if "outlier" in q_lower:
        from ._warnings import is_outlier_column

        outliers = [c for c in p.columns if is_outlier_column(c)]
        if not outliers:
            return ("No extreme outlier columns detected.", False, {})
        is_int = lambda c: c.type_str == "int"
        lines = []
        for c in outliers:
            c_mean = getattr(c, "mean", None)
            c_max = getattr(c, "val_max", None)
            ratio_str = (
                f"{(c_max / c_mean):.0f}x"
                if c_mean is not None and c_mean > 0 and c_max is not None
                else "far"
            )
            max_str = _format_num(c_max, is_int(c)) if c_max is not None else "N/A"
            lines.append(f"  {c.name}: max={max_str} is {ratio_str} above mean")
        return (
            f"{len(outliers)} column(s) with potential outliers:\n" + "\n".join(lines),
            True,
            {},
        )

    # ── Binary / target columns ───────────────────────────────────
    if any(kw in q_lower for kw in ("binary", "target column", "binary column")):
        binary = [
            c
            for c in p.columns
            if c.type_str.lower() in ("int", "integer", "float", "float64", "float32")
            and c.unique_approx is not None
            and c.unique_approx <= 2
            and c.val_min == 0
            and c.val_max == 1
        ]
        if not binary:
            return ("No binary (0/1) columns found.", False, {})
        names = ", ".join(f"'{c.name}'" for c in binary)
        return (
            f"Binary (0/1) column{'s' if len(binary) > 1 else ''}: {names}",
            False,
            {},
        )

    # ── ID columns ────────────────────────────────────────────────
    if any(kw in q_lower for kw in ("id column", "id columns", "identifier")):
        from ._constants import (
            ID_UNIQUE_PCT,
            NULL_HIGH_PCT,
            is_int_type,
            is_numeric_type,
        )

        id_cols = [
            c
            for c in p.columns
            if is_int_type(c.type_str) and c.unique_pct > ID_UNIQUE_PCT
        ]
        if not id_cols:
            return ("No obvious ID columns detected.", False, {})
        names = ", ".join(f"'{c.name}'" for c in id_cols)
        return (
            f"Likely ID column{'s' if len(id_cols) > 1 else ''} "
            f"(>95% unique integers): {names}",
            True,
            {},
        )

    # ── Correlated columns ────────────────────────────────────────
    if any(kw in q_lower for kw in ("correlated", "correlation", "multicollinear")):
        if not p.correlations:
            return ("No strong correlations (|r| >= 0.5) found.", False, {})
        lines = [
            f"  '{cr.col_a}' <-> '{cr.col_b}'  r={cr.r:+.2f}  [{cr.strength}]"
            for cr in p.correlations
        ]
        return (
            f"{len(p.correlations)} correlated pair(s):\n" + "\n".join(lines),
            False,
            {},
        )

    # ── Constant columns ─────────────────────────────────────────
    if "constant" in q_lower:
        const_cols = [c for c in p.columns if c.is_constant]
        if not const_cols:
            return ("No constant columns found.", False, {})
        names = ", ".join(f"'{c.name}'" for c in const_cols)
        return (
            f"Constant column{'s' if len(const_cols) > 1 else ''}: {names}",
            True,
            {},
        )

    # ── Skewed columns ────────────────────────────────────────────
    if "skew" in q_lower:
        # Adaptive threshold: use |skewness| > 1 for smaller datasets,
        # |skewness| > 2 for large ones (reduces false positives at scale)
        threshold = 2.0 if num_rows >= 10_000 else 1.0
        from ._constants import is_numeric_type

        skewed = [
            c
            for c in p.columns
            if is_numeric_type(c.type_str)
            and c.skewness is not None
            and abs(c.skewness) > threshold
        ]
        if not skewed:
            return (
                f"No heavily skewed numeric columns found "
                f"(threshold |skewness| > {threshold:.0f}).",
                False,
                {},
            )
        lines = [
            f"  {c.name}: skewness={c.skewness:.2f} "
            f"({'right' if c.skewness > 0 else 'left'}-skewed)"
            for c in sorted(skewed, key=lambda c: abs(c.skewness), reverse=True)
        ]
        return (
            f"{len(skewed)} skewed column{'s' if len(skewed) > 1 else ''} "
            f"(|skewness| > {threshold:.0f}):\n" + "\n".join(lines),
            True,
            {},
        )

    # ── String / text columns ─────────────────────────────────────
    if any(
        kw in q_lower for kw in ("string", "text column", "text columns", "categorical")
    ):
        from ._constants import is_numeric_type

        str_cols = [
            c for c in p.columns if not is_numeric_type(c.type_str, include_bool=True)
        ]
        if not str_cols:
            return ("No string/categorical columns found.", False, {})
        lines = [f"  {c.name} ({c.unique_approx} unique values)" for c in str_cols]
        return (
            f"{len(str_cols)} string/categorical column(s):\n" + "\n".join(lines),
            False,
            {},
        )

    # ── Numeric columns ───────────────────────────────────────────
    if any(kw in q_lower for kw in ("numeric", "numeric columns", "numerical")):
        from ._constants import is_numeric_type

        num = [c for c in p.columns if is_numeric_type(c.type_str)]
        if not num:
            return ("No numeric columns found.", False, {})
        lines = [
            f"  {c.name} ({c.type_str})  mean="
            + (
                _format_num(c.mean, False)
                if c.mean is not None and math.isfinite(c.mean)
                else "N/A"
            )
            for c in num
        ]
        return (f"{len(num)} numeric column(s):\n" + "\n".join(lines), False, {})

    # ── High cardinality columns ──────────────────────────────────
    if any(
        kw in q_lower for kw in ("high cardinality", "high-cardinality", "many unique")
    ):
        high_card = [
            c for c in p.columns if c.unique_approx is not None and c.unique_approx > 50
        ]
        if not high_card:
            return (
                "No high-cardinality columns found (threshold: >50 unique values).",
                False,
                {},
            )
        lines = [f"  {c.name}: ~{c.unique_approx:,} unique values" for c in high_card]
        return (
            f"{len(high_card)} high-cardinality column(s):\n" + "\n".join(lines),
            False,
            {},
        )

    # ── What should I drop? ───────────────────────────────────────
    if any(kw in q_lower for kw in ("what should i drop", "drop", "remove", "useless")):
        drop_list = []
        for c in p.columns:
            reasons = []
            from ._constants import ID_UNIQUE_PCT, NULL_HIGH_PCT, is_int_type

            if is_int_type(c.type_str) and c.unique_pct > ID_UNIQUE_PCT:
                reasons.append(f"ID-like ({c.unique_pct:.0f}% unique)")
            if c.is_constant:
                reasons.append("constant")
            if c.null_pct > NULL_HIGH_PCT:
                reasons.append(f"{c.null_pct:.0f}% nulls")
            if reasons:
                drop_list.append((c.name, ", ".join(reasons)))
        if not drop_list:
            return (
                "No obvious columns to drop — dataset looks reasonably clean.",
                False,
                {},
            )
        lines = [f"  Drop '{name}': {reason}" for name, reason in drop_list]
        return (
            f"{len(drop_list)} column(s) recommended for dropping:\n"
            + "\n".join(lines),
            True,
            {},
        )

    # ── Sampled? ──────────────────────────────────────────────────
    if any(kw in q_lower for kw in ("sampled", "was this sampled", "is this sampled")):
        if p.is_sampled:
            return (
                f"Yes — this dataset was sampled. {num_rows:,} rows were analyzed.",
                False,
                {},
            )
        return (f"No — the full dataset was scanned ({num_rows:,} rows).", False, {})

    # ── Scan time ─────────────────────────────────────────────────
    if any(kw in q_lower for kw in ("scan time", "how long", "how fast")):
        ms = p.scan_time_ms
        time_str = f"{ms / 1000:.1f} seconds" if ms >= 10_000 else f"{ms:.0f} ms"
        return (f"Scan completed in {time_str}.", False, {})

    # ── No offline pattern matched ─────────────────────────────────
    return None


# ─────────────────────────────────────────────────────────────────
#  SEC-Q06: Build safe AI context JSON (internal)
# ─────────────────────────────────────────────────────────────────
def _build_ask_context(p: Any, question: str) -> str:
    """Build a safe, capped JSON context to send to Zedda AI."""
    import json as _json
    import os as _os
    import re as _re

    def _safe_name(name: str) -> str:
        # SEC-Q06: Strip non-word chars from column names sent to AI
        return _re.sub(r"[^\w\s]", "", name)

    cols_payload = []
    for col in p.columns[:50]:  # cap at 50
        entry = {
            "name": _safe_name(col.name),
            "type": col.type_str,
            "null_pct": round(col.null_pct, 2),
            "unique_approx": col.unique_approx,
        }
        if col.type_str in ("int", "float"):
            entry["mean"] = round(col.mean, 4) if col.mean is not None else None
            entry["stddev"] = round(col.stddev, 4) if col.stddev is not None else None
            entry["val_min"] = (
                round(col.val_min, 4) if col.val_min is not None else None
            )
            entry["val_max"] = (
                round(col.val_max, 4) if col.val_max is not None else None
            )
            entry["skewness"] = (
                round(col.skewness, 4) if col.skewness is not None else None
            )
        cols_payload.append(entry)

    corr_payload = [
        {
            "col_a": _safe_name(cr.col_a),
            "col_b": _safe_name(cr.col_b),
            "r": round(cr.r, 4),
        }
        for cr in p.correlations[:20]  # cap at 20
    ]

    context = {
        "dataset": {
            "file": _os.path.basename(p.file_name),  # SEC-Q06: basename only
            "num_rows": p.num_rows,
            "num_cols": p.num_cols,
            "num_numeric": p.num_numeric,
            "num_string": p.num_string,
            "overall_null_pct": round(p.overall_null_pct, 2),
            "is_sampled": p.is_sampled,
        },
        "columns": cols_payload,
        "correlations": corr_payload,
        "question": question,
    }
    return _json.dumps(context, separators=(",", ":"))


def _is_blocked_ai_ip(ip_obj: Any) -> bool:
    return bool(
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_unspecified
        or ip_obj.is_multicast
        or ip_obj.is_reserved
    )


def _resolve_ai_endpoint() -> str:
    """Resolve and validate the configured Zedda AI HTTPS endpoint URL."""
    import ipaddress
    import os
    import socket
    from urllib.parse import urlparse

    default_url = "https://api.groq.com/openai/v1/chat/completions"
    raw = os.environ.get("ZEDDA_AI_ENDPOINT")
    if raw is None or not raw.strip():
        raw = _AI_ENDPOINT or default_url
    endpoint = raw.strip()
    parsed = urlparse(endpoint)
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        raise ZeddaError(
            "Invalid ZEDDA_AI_ENDPOINT: URL must use https:// with a valid hostname."
        )
    host = parsed.hostname.lower().rstrip(".")
    if host in {
        "localhost",
        "localhost.localdomain",
        "metadata.google.internal",
    } or host.endswith((".local", ".internal", ".localhost")):
        raise ZeddaError(
            f"Blocked ZEDDA_AI_ENDPOINT hostname '{parsed.hostname}': "
            "local or metadata hosts are disallowed."
        )
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None:
        if _is_blocked_ai_ip(ip):
            raise ZeddaError(
                f"Blocked ZEDDA_AI_ENDPOINT address '{parsed.hostname}': "
                "private/loopback/link-local addresses are disallowed."
            )
    else:
        try:
            port = parsed.port or 443
            addr_infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            for info in addr_infos:
                raw_addr = str(info[4][0])
                # Strip IPv6 scope ID if present
                clean_addr = raw_addr.split("%", 1)[0]
                resolved_ip = ipaddress.ip_address(clean_addr)
                if _is_blocked_ai_ip(resolved_ip):
                    raise ZeddaError(
                        f"Blocked ZEDDA_AI_ENDPOINT host '{parsed.hostname}': "
                        "resolves to private/loopback/link-local address."
                    )
        except socket.gaierror:
            pass
    return endpoint


# ─────────────────────────────────────────────────────────────────
#  SEC-Q05 / SEC-Q07: Zedda AI call (internal — never exposed)
# ─────────────────────────────────────────────────────────────────
def _ask_zedda_ai(context_json: str, question: str, model: str):
    """
    Call the Zedda AI backend. Returns (answer_text, usage_dict) on
    success, or (None, error_string) on any failure.

    Security:
      SEC-Q05: API key read from env var only; never logged or printed.
      SEC-Q07: timeout=10; all exceptions caught and returned as strings.
    """
    import os as _os

    try:
        endpoint = _resolve_ai_endpoint()
    except ZeddaError as exc:
        return None, str(exc)

    try:
        import requests as _requests
    except ImportError:
        return None, (
            "Zedda AI requires the 'requests' library.\n"
            "Install it with: pip install requests"
        )

    # SEC-Q05: Key from env only — never log, print, or embed in strings
    api_key = _os.environ.get("ZEDDA_AI_KEY") or _os.environ.get("GROQ_API_KEY", "")
    if not api_key:
        return None, (
            "Zedda AI is not configured.\n"
            "Set the ZEDDA_AI_KEY or GROQ_API_KEY environment variable to enable AI analysis.\n"
            "For offline analysis, try asking about: nulls, outliers, "
            "correlations, data quality, or specific column stats."
        )

    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": _AI_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": f"Dataset profile:\n{context_json}\n\nQuestion: {question}",
            },
        ],
        "max_tokens": 800,
        "temperature": 0.2,
    }

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    try:
        import inspect

        accepts_allow_redirects = False
        try:
            sig = inspect.signature(_requests.post)
            accepts_allow_redirects = "allow_redirects" in sig.parameters or any(
                param.kind == inspect.Parameter.VAR_KEYWORD
                for param in sig.parameters.values()
            )
        except (TypeError, ValueError):
            pass

        if accepts_allow_redirects:
            resp = _requests.post(
                endpoint,
                headers=headers,
                json=payload,
                timeout=10,  # SEC-Q07
                allow_redirects=False,
            )
        else:
            resp = _requests.post(
                endpoint,
                headers=headers,
                json=payload,
                timeout=10,  # SEC-Q07
            )
        status_code = getattr(resp, "status_code", None)
        if getattr(resp, "is_redirect", None) is True or (
            isinstance(status_code, int) and 300 <= status_code < 400
        ):
            return (
                None,
                "Zedda AI request was blocked due to unsafe HTTP redirect.",
            )
        resp.raise_for_status()
        data = resp.json()
        answer = data["choices"][0]["message"]["content"].strip()
        usage = data.get("usage", {})
        return answer, usage
    except _requests.exceptions.Timeout:
        return None, "Zedda AI timed out. Please try again."
    except _requests.exceptions.RequestException as exc:
        return None, f"Zedda AI is temporarily unavailable. ({type(exc).__name__})"
    except (KeyError, IndexError, ValueError) as exc:
        # FIX L-20: Consolidated JSON parse errors — was separate from the
        # broad `except Exception` below. Now includes the exception type
        # for debugging, and the broad catch only handles truly unexpected
        # errors (e.g., MemoryError, KeyboardInterrupt are NOT caught here
        # since they're BaseException, not Exception).
        return (
            None,
            f"Zedda AI returned an unexpected response ({type(exc).__name__}). Please try again.",
        )
    except Exception as exc:
        return None, f"Zedda AI encountered an error. ({type(exc).__name__})"


# ─────────────────────────────────────────────────────────────────
#  Rich rendering for ask() output
# ─────────────────────────────────────────────────────────────────
def _render_ask_output(
    question: str,
    path: str,
    p: Any,
    answer_text: str,
    mode: str,  # "offline" or a model string
    elapsed_ms: float,
    usage=None,  # Groq usage dict (online mode)
    show_fix_tip: bool = False,
    gradient_rows=None,  # list of (label, value, color) for Pattern A / C
    checklist_rows=None,  # list of (bool, str) for Pattern B
    verdict_yes: bool = True,  # for Pattern B coloring
    group_label: str = "",
    target_label: str = "",
    corr_note: str = "",
) -> None:
    """Print the ask() answer using Rich (or plain text as fallback)."""
    import os as _os

    basename = _os.path.basename(path)
    is_online = mode != "offline"

    from . import __version__

    if not _RICH_AVAILABLE or _console is None:
        # ── Plain-text fallback ───────────────────────────────────
        print(
            f"\nzedda v{__version__}  ·  ask  ·  {'Zedda AI' if is_online else 'offline'}"
        )
        print(f"Question : {question}")
        print(f"Source   : {basename}  ({p.num_rows:,} rows · {p.num_cols} cols)")
        print("-" * 47)
        print(f"\nAnswer:\n{answer_text}\n")
        print("-" * 47)
        if is_online and usage:
            pt = usage.get("prompt_tokens", 0)
            elapsed_s = elapsed_ms / 1000
            print(f"Mode: Zedda AI  ·  context tokens: {pt}  ·  {elapsed_s:.1f}s")
        else:
            print(f"Mode: offline rule engine  ·  {elapsed_ms:.0f} ms")
        if show_fix_tip:
            print(f"Tip: run zd.fix('{basename}') to auto-generate fix code.")
        return

    # ── Rich rendering ────────────────────────────────────────────
    _console.print()

    dot_sym = _safe_symbol("·", "-")

    # Header
    if is_online:
        _console.print(
            f"[bold green]zedda v{__version__}[/bold green]  "
            f"[dim]{dot_sym}[/dim]  [dim]ask mode[/dim]  [dim]{dot_sym}[/dim]  "
            f"[blue]Zedda AI[/blue]"
        )
    else:
        _console.print(
            f"[bold green]zedda v{__version__}[/bold green]  "
            f"[dim]{dot_sym}[/dim]  [dim]ask mode[/dim]  [dim]{dot_sym}[/dim]  "
            f"[dim]offline[/dim]"
        )

    # Metadata
    _console.print(f"  [dim]Question :[/dim]  {rich_escape(question)}")
    if is_online:
        _console.print(
            f"  [dim]Profile  :[/dim]  "
            f"[dim]{p.num_cols} cols {dot_sym} {p.num_rows:,} rows {dot_sym} sent to Zedda AI[/dim]"
        )
    else:
        _console.print(
            f"  [dim]Source   :[/dim]  "
            f"[dim]{rich_escape(basename)}  ({p.num_rows:,} rows {dot_sym} {p.num_cols} cols)[/dim]"
        )

    check_sym = _safe_symbol("✓", "[OK]")
    crit_sym = _safe_symbol("✗", "[X]")
    h_line = _safe_symbol("─", "-")

    _console.print(f"  [dim]{h_line * 47}[/dim]")

    # Answer block
    _console.print("\n  [bold]Answer:[/bold]")
    _console.print()

    if checklist_rows is not None:
        # Pattern B: verdict + checklist
        first_line = answer_text.split("\n")[0]
        rest_lines = answer_text.split("\n")[1:]
        if verdict_yes:
            _console.print(f"  [bold green]{rich_escape(first_line)}[/bold green]")
        else:
            _console.print(f"  [bold red]{rich_escape(first_line)}[/bold red]")
        for ok, text in checklist_rows:
            icon = f"[green]{check_sym}[/green]" if ok else f"[red]{crit_sym}[/red]"
            _console.print(f"    {icon}  [dim]{rich_escape(text)}[/dim]")
        for line in rest_lines:
            stripped = line.strip()
            if stripped:
                _console.print(f"  [dim]{rich_escape(stripped)}[/dim]")
    elif gradient_rows is not None and len(gradient_rows) > 0 and target_label:
        # Pattern C: groupby table with color gradient
        _console.print(
            f"  Mean [cyan]{rich_escape(target_label)}[/cyan] "
            f"by [cyan]{rich_escape(group_label)}[/cyan]:"
        )
        _console.print()
        for label, val, color in gradient_rows:
            _console.print(
                f"    [{color}]{rich_escape(str(label)):>20}[/{color}]  "
                f"[{color}]{val:>10.4g}[/{color}]"
            )
        # Interpretation line (passed explicitly via render_kwargs)
        if corr_note:
            _console.print()
            _console.print(f"  [dim]{rich_escape(corr_note)}[/dim]")
    elif gradient_rows is not None and len(gradient_rows) > 0 and not target_label:
        # Pattern A: null columns with color-coded severity
        for label, val, color in gradient_rows:
            _console.print(f"  [{color}]{rich_escape(label)}[/{color}]")
    elif is_online:
        # Online LLM answer — parse sections for coloring
        for line in answer_text.split("\n"):
            stripped = line.strip()
            if not stripped:
                _console.print()
                continue
            low = stripped.lower()
            if low.startswith("drop immediately"):
                _console.print(f"  [bold red]{rich_escape(stripped)}[/bold red]")
            elif low.startswith("drop or transform") or low.startswith(
                "consider dropping"
            ):
                _console.print(f"  [bold yellow]{rich_escape(stripped)}[/bold yellow]")
            elif low.startswith("keep"):
                _console.print(f"  [bold green]{rich_escape(stripped)}[/bold green]")
            else:
                _console.print(f"  {rich_escape(stripped)}")
    else:
        # Pattern D: plain answer
        for line in answer_text.split("\n"):
            _console.print(f"  {rich_escape(line)}" if line.strip() else "")

    _console.print()
    _console.print(f"  [dim]{h_line * 47}[/dim]")

    # Footer
    if is_online and usage:
        pt = usage.get("prompt_tokens", 0)
        ct = usage.get("completion_tokens", 0)
        elapsed_s = elapsed_ms / 1000
        pricing = _AI_PRICING.get(mode)
        if pricing:
            cost = (pt * pricing["input"] + ct * pricing["output"]) / 1_000_000
            _console.print(
                f"  [dim]Mode: Zedda AI  {dot_sym}  "
                f"context tokens: {pt}  {dot_sym}  {elapsed_s:.1f}s  {dot_sym}  "
                f"~${cost:.4f}[/dim]"
            )
        else:
            _console.print(
                f"  [dim]Mode: Zedda AI  {dot_sym}  "
                f"context tokens: {pt}  {dot_sym}  {elapsed_s:.1f}s[/dim]"
            )
    else:
        _console.print(
            f"  [dim]Mode: offline rule engine  {dot_sym}  {elapsed_ms:.0f} ms[/dim]"
        )

    if show_fix_tip:
        _console.print(
            f'  [dim]Tip: run [cyan]zd.fix("{rich_escape(basename)}")[/cyan] '
            f"to auto-generate fix code.[/dim]"
        )

    _console.print()


# ─────────────────────────────────────────────────────────────────
#  ask() — public entry point
# ─────────────────────────────────────────────────────────────────
def ask(
    path,
    question: str,
    llm: str = "zedda",
    model: str | None = None,
    print_output: bool = True,
) -> Any:
    """
    Ask a plain-English question about a dataset and get an instant answer.

    Combines a fast offline rule engine for common questions (null rates,
    outliers, correlations, domain suitability) with Zedda AI for
    complex analytical questions that the rule engine can't answer.

    Offline patterns (instant, no network):
      - Pattern A: "which columns have more than X% nulls?"
      - Pattern B: "is this dataset good for fraud detection?"
      - Pattern C: "what is the survival rate by class?"
      - Pattern D: row/column counts, quality score, outliers, correlations,
                   skewed columns, binary columns, ID columns, drop suggestions,
                   and per-column stats (mean, min, max, null rate, type).

    Args:
        path (str):
            Path to a ``.csv``, ``.parquet``, ``.arrow``, or ``.feather`` file.
        question (str):
            Your plain-English question about the dataset.
        llm (str, default "zedda"):
            AI backend to use for questions the rule engine cannot answer.
            Currently only ``"zedda"`` is supported.
        model (str, optional):
            Override the default AI model (advanced users only).
        print_output (bool, default True):
            If ``False``, suppress terminal output and only return the answer
            string (useful for programmatic use).

    Returns:
        str: The answer as a plain string (regardless of print_output).

    Examples::

        import zedda as zd

        # Instant offline answers (no API key needed)
        zd.ask("titanic.csv", "which columns have more than 10% nulls?")
        zd.ask("titanic.csv", "is this dataset good for fraud detection?")
        zd.ask("titanic.csv", "what is the survival rate by class?")
        zd.ask("titanic.csv", "how many rows are there?")
        zd.ask("titanic.csv", "what should I drop?")
        zd.ask("titanic.csv", "mean of Age")

        # Zedda AI for complex questions (requires ZEDDA_AI_KEY env var)
        zd.ask("data.csv", "which features should I use for a random forest?")

        # Suppress output, capture the answer as a string
        answer = zd.ask("data.csv", "mean of Fare", print_output=False)
    """
    is_in_memory = False
    resolved_path = None
    try:
        resolved_path, is_in_memory = _resolve_input(path)
        path_display = str(resolved_path) if not is_in_memory else "<DataFrame>"
        # FIX L-19: Use module-level `time` import (was re-imported as _time).
        # ── SEC-Q01/Q02/Q03: Validate path BEFORE exists check ─────
        if not is_in_memory:
            assert isinstance(resolved_path, str)
            _ask_validate_path(resolved_path)

        # ── SEC-Q04: Sanitize question ────────────────────────────
        question = sanitize_question(question)

        # ── Scan the dataset ──────────────────────────────────────
        t0 = time.perf_counter()
        p = _scan_wrapper(
            resolved_path
        )  # reuses existing _scan_wrapper() — no code duplication

        # ── Try offline patterns in priority order ────────────────
        result = _ask_pattern_a(p, question, path_display)
        if result is None:
            result = _ask_pattern_b(p, question)
        if result is None:
            result = _ask_pattern_c(p, question, str(resolved_path))
        if result is None:
            result = _ask_pattern_d(p, question)

        if result is None:
            offline_result = answer_offline(p, question)
            if offline_result:
                result = (
                    str(offline_result),
                    getattr(offline_result, "show_fix_tip", False),
                    getattr(offline_result, "kwargs", {}),
                )

        elapsed_ms = (time.perf_counter() - t0) * 1000

        if result is not None:
            answer_text, show_fix_tip, render_kwargs = result
            if print_output:
                _render_ask_output(
                    question,
                    path_display,
                    p,
                    answer_text,
                    mode="offline",
                    elapsed_ms=elapsed_ms,
                    show_fix_tip=show_fix_tip,
                    **render_kwargs,
                )
            # FIX BUG-8: Always return the answer text, not None.
            return answer_text

        # ── Offline mode explicitly requested ─────────────────────
        if llm == "offline":
            answer_text = (
                "No offline pattern matched your question. "
                "Try asking about: nulls, rows, columns, correlations, or specific column stats."
            )
            if print_output:
                _render_ask_output(
                    question,
                    path_display,
                    p,
                    answer_text,
                    mode="offline",
                    elapsed_ms=elapsed_ms,
                )
            # FIX BUG-8: Always return the answer text.
            return answer_text

        # ── Online fallback: Zedda AI ─────────────────────────────
        effective_model = model or _AI_DEFAULT_MODEL
        context_json = _build_ask_context(p, question)

        t1 = time.perf_counter()
        answer_text, usage = _ask_zedda_ai(context_json, question, effective_model)
        elapsed_ms = (time.perf_counter() - t1) * 1000

        # _ask_zedda_ai returns (None, error_msg) on failure
        if answer_text is None:
            raise ZeddaError(f"{usage} (Requires GROQ_API_KEY or ZEDDA_AI_KEY)")

        # Heuristic: show fix tip if the AI answer mentions dropping or fixing
        online_fix_tip = (
            "drop" in answer_text.lower()
            or "fix" in answer_text.lower()
            or "impute" in answer_text.lower()
        )
        if print_output:
            _render_ask_output(
                question,
                path_display,
                p,
                answer_text,
                mode=effective_model,
                elapsed_ms=elapsed_ms,
                usage=usage,
                show_fix_tip=online_fix_tip,
            )
        # FIX BUG-8: Always return the answer text.
        return answer_text

    except Exception as exc:
        from ._format import redact_secrets

        safe_err = redact_secrets(str(exc))
        if not print_output:
            return f"Error: {safe_err}"
        if isinstance(exc, ZeddaError):
            raise
        if isinstance(exc, FileNotFoundError):
            raise ZeddaError(f"File not found: {safe_err}") from exc
        if isinstance(exc, ValueError):
            raise ZeddaError(f"Invalid input: {safe_err}") from exc
        if isinstance(exc, PermissionError):
            raise ZeddaError(f"Access denied: {safe_err}") from exc
        raise ZeddaError(f"zd.ask() error: {type(exc).__name__}: {safe_err}") from exc
    finally:
        if is_in_memory and resolved_path:
            _cleanup_temp(resolved_path)


def find_column_by_hint(p, hint: str):
    hint = hint.lower()
    for c in p.columns:
        if c.name.lower() == hint:
            return c
    for c in p.columns:
        if hint in c.name.lower():
            return c
    return None


def answer_row_count(p, question: str):
    q_l = question.lower()
    if any(
        kw in q_l for kw in ("how many rows", "row count", "number of rows", "num rows")
    ):
        sampled = " (sampled)" if getattr(p, "is_sampled", False) else ""
        return f"This dataset has {p.num_rows:,} rows{sampled}."
    return None


def answer_col_count(p, question: str):
    q_l = question.lower()
    if any(
        kw in q_l
        for kw in ("how many columns", "column count", "number of columns", "num cols")
    ):
        cols = getattr(p, "columns", [])
        num_cols = getattr(p, "num_cols", len(cols))
        num_numeric = getattr(
            p,
            "num_numeric",
            len([c for c in cols if getattr(c, "type_str", "") in ("int", "float")]),
        )
        num_string = getattr(
            p,
            "num_string",
            len(
                [c for c in cols if getattr(c, "type_str", "") not in ("int", "float")]
            ),
        )
        if cols:
            return f"This dataset has {num_cols} columns ({num_numeric} numeric, {num_string} string)."
        return f"This dataset has {num_cols} columns."
    return None


def answer_null_summary(p, question: str):
    q_l = question.lower()
    if any(
        kw in q_l
        for kw in ("how many nulls", "null summary", "missing values", "null count")
    ):
        cols = getattr(p, "columns", [])
        overall = getattr(p, "overall_null_pct", 0.0)
        high_null = [c for c in cols if getattr(c, "null_pct", 0) > 5]
        if not high_null:
            # FIX BUG-9: Use actual newline, not literal \\n.
            return f"No significant nulls found. Overall missing rate: {overall:.1f}%\n0 column(s) have missing values:"
        lines = [
            f"Overall missing rate: {overall:.1f}%",
            f"{len(high_null)} column(s) have missing values:",
        ]
        for c in high_null:
            null_pct = getattr(c, "null_pct", 0.0)
            lines.append(f"  {c.name}: {null_pct:.1f}% missing")
        # FIX BUG-9: Use actual newline, not literal \\n.
        return "\n".join(lines)
    return None


def answer_correlation_summary(p, question: str):
    q_l = question.lower()
    if any(kw in q_l for kw in ("correlation", "correlations", "correlated")):
        corrs = getattr(p, "correlations", [])
        if not corrs:
            return "No strong correlations (|r| >= 0.5) found."
        lines = [
            f"  '{cr.col_a}' <-> '{cr.col_b}'  r={cr.r:+.2f}  [{cr.strength}]"
            for cr in corrs
        ]
        # FIX BUG-9: Use actual newline, not literal \\n.
        return f"{len(corrs)} correlated pair(s):\n" + "\n".join(lines)
    return None


def answer_single_col_stat(p, question: str):
    q_lower = question.lower()
    for pattern, stat_name in _SINGLE_COL_PATTERNS:
        m = pattern.search(q_lower)
        if m:
            col_hint = m.group(1).strip()
            found = find_column_by_hint(p, col_hint)
            if not found:
                cols = getattr(p, "columns", [])
                avail = ", ".join([f"'{c.name}'" for c in cols])
                return (
                    # FIX BUG-9: Use actual newline, not literal \\n.
                    f"Column '{col_hint}' not found.\nAvailable columns: {avail}",
                    False,
                    {},
                )

            if stat_name == "type_str":
                return (
                    f"Type of '{found.name}': {getattr(found, 'type_str', 'unknown')}",
                    False,
                    {},
                )
            if stat_name == "null_pct":
                null_pct = getattr(found, "null_pct", 0.0)
                return (f"Null rate of '{found.name}': {null_pct:.1f}%", True, {})

            val = getattr(found, stat_name, None)
            type_str = getattr(found, "type_str", "unknown")
            if stat_name == "mean" and type_str not in ("int", "float"):
                return (
                    f"'{found.name}' is a {type_str} column — mean is not applicable.",
                    False,
                    {},
                )
            if stat_name in (
                "val_min",
                "val_max",
                "stddev",
                "skewness",
            ) and type_str not in ("int", "float"):
                return (
                    f"'{found.name}' is a {type_str} column — {stat_name} is not applicable.",
                    False,
                    {},
                )

            return (
                f"{stat_name.replace('_', ' ').title()} of '{found.name}': {val}",
                False,
                {},
            )

    return None


def answer_drop_summary(question: str, p):
    q_l = question.lower()
    if any(kw in q_l for kw in ("drop", "remove", "delete")):
        cols = getattr(p, "columns", [])
        drop_cols = [
            c.name
            for c in cols
            if getattr(c, "null_pct", 0) > 50 or getattr(c, "is_constant", False)
        ]
        if not drop_cols:
            return "No columns immediately recommended for dropping."
        return "Columns recommended for dropping:\n" + "\n".join(
            f"- {c}" for c in drop_cols
        )
    return None


def answer_target_column(question: str, p):
    q_l = question.lower()
    if any(kw in q_l for kw in ("target column", "label column", "target")):
        cols = getattr(p, "columns", [])
        binary_cand = next(
            (
                c.name
                for c in cols
                if getattr(c, "type_str", "") in ("int", "float")
                and getattr(c, "val_min", -1) == 0
                and getattr(c, "val_max", -1) == 1
                and (c_uniq := getattr(c, "unique_approx", None)) is not None
                and c_uniq <= 2
            ),
            None,
        )
        if binary_cand:
            return f"Suggested target column: '{binary_cand}' (binary)"
        return "No obvious target column found."
    return None


def answer_time_series(question: str, p):
    q_l = question.lower()
    if any(kw in q_l for kw in ("time series", "time-series", "temporal")):
        cols = getattr(p, "columns", [])
        time_cols = [
            c.name
            for c in cols
            if getattr(c, "type_str", "") == "datetime"
            or "date" in c.name.lower()
            or "time" in c.name.lower()
        ]
        if time_cols:
            return f"Yes, potential time series columns: {', '.join(time_cols)}"
        return "No time series columns detected."
    return None


class OfflineAnswer(str):
    """String subclass that allows tuple-like indexing for compatibility with older internal tests."""

    show_fix_tip: bool
    kwargs: dict[str, Any]

    def __new__(cls, text: str, show_fix_tip: bool = False, kwargs: dict | None = None):
        obj = super().__new__(cls, text)
        obj.show_fix_tip = show_fix_tip
        obj.kwargs = kwargs or {}
        return obj

    def __getitem__(self, item):
        if isinstance(item, int):
            if item == 0:
                return str(self)
            elif item == 1:
                return self.show_fix_tip
            elif item == 2:
                return self.kwargs
            raise IndexError("Index out of range")
        return super().__getitem__(item)


def answer_offline(first: Any, second: Any) -> OfflineAnswer | None:
    """Try all offline patterns. Accepts either (profile, question) or (question, profile)."""
    if isinstance(first, str):
        question = first
        p = second
    else:
        p = first
        question = second

    result = answer_single_col_stat(p, question)
    if result is not None:
        return OfflineAnswer(result[0], result[1], {})

    ans = answer_row_count(p, question)
    if ans is not None:
        return OfflineAnswer(ans, False, {})

    ans = answer_col_count(p, question)
    if ans is not None:
        return OfflineAnswer(ans, False, {})

    ans = answer_null_summary(p, question)
    if ans is not None:
        return OfflineAnswer(ans, True, {})

    ans = answer_correlation_summary(p, question)
    if ans is not None:
        return OfflineAnswer(ans, False, {})

    ans = answer_drop_summary(question, p)
    if ans is not None:
        return OfflineAnswer(ans, False, {})

    ans = answer_target_column(question, p)
    if ans is not None:
        return OfflineAnswer(ans, False, {})

    ans = answer_time_series(question, p)
    if ans is not None:
        return OfflineAnswer(ans, False, {})

    return None
