"""
zedda._ml_ready — ML readiness scoring logic.

FIX Batch 28 / P-M1: Extracted from __init__.py to reduce module size.
Contains the pure scoring logic — no Rich console dependency.
The presentation layer (Rich rendering) stays in __init__.py.

Internal — not part of the public API.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ._constants import (
    HIGH_CARDINALITY_UNIQUE_APPROX,
    ID_UNIQUE_PCT,
    NULL_HIGH_PCT,
    NULL_IMPUTE_PCT,
    STR_ID_UNIQUE_PCT,
    is_int_type,
    is_numeric_type,
    is_text_or_unknown_type,
    normalize_col_type,
)
from ._warnings import is_outlier_column


# FIX M-35: Extract magic numbers as named constants.
LOOKS_GOOD_MAX_UNIQUE_INT = 15
LOOKS_GOOD_MAX_UNIQUE_STR = 20
LOOKS_GOOD_MAX_NULL_PCT = NULL_IMPUTE_PCT


def compute_ml_readiness_score(p: Any, target: str | None = None) -> dict:
    """Compute an ML readiness score (0-100) and issue list.

    Returns a dict with:
        score: int (0-100)
        issues: list of dicts, each with:
            column: str
            severity: "critical" | "warning" | "info"
            message: str
            fix_code: str
            is_good: bool — True if column is "looks good"
            good_message: str — reason it's good
        drop_cols: list of str — columns recommended for dropping
        recommended_feature_count: int — candidate feature cols minus drop_cols
    """
    score = 100
    issues = []
    drop_cols = []
    target_matched = False

    if not getattr(p, "columns", None):
        return {
            "score": 0,
            "issues": [
                {
                    "column": "<dataset>",
                    "severity": "critical",
                    "message": "Dataset has 0 columns — cannot train ML model",
                    "fix_code": "",
                    "is_good": False,
                }
            ],
            "drop_cols": [],
            "recommended_feature_count": 0,
        }

    for col in p.columns:
        if target and col.name == target:
            target_matched = True
            if col.is_constant:
                issues.append(
                    {
                        "column": col.name,
                        "severity": "critical",
                        "message": "Target column has constant value (zero variance)",
                        "fix_code": "",
                        "is_good": False,
                    }
                )
                score -= 20
            elif col.null_pct > 50:
                issues.append(
                    {
                        "column": col.name,
                        "severity": "critical",
                        "message": f"Target column has {col.null_pct:.1f}% nulls",
                        "fix_code": "",
                        "is_good": False,
                    }
                )
                score -= 15
            else:
                issues.append(
                    {
                        "column": col.name,
                        "is_good": True,
                        "good_message": "Target / label column",
                    }
                )
            continue

        col_has_issue = False

        # High nulls = critical (drop)
        if col.null_pct > NULL_HIGH_PCT:
            issues.append(
                {
                    "column": col.name,
                    "severity": "critical",
                    "message": f"{col.null_pct:.1f}% nulls, too sparse to trust imputation",
                    "fix_code": f"df = df.drop(columns=[{col.name!r}])",
                    "is_good": False,
                }
            )
            drop_cols.append(col.name)
            score -= 15
            continue

        not_single_const = not getattr(col, "is_constant", False)

        # ID-like integer column = warning (drop)
        if (
            not_single_const
            and is_int_type(col.type_str)
            and (col.unique_pct or 0.0) > ID_UNIQUE_PCT
            and not is_outlier_column(col)
        ):
            issues.append(
                {
                    "column": col.name,
                    "severity": "warning",
                    "message": f"{col.unique_approx} unique values (ID-like)",
                    "fix_code": f"df = df.drop(columns=[{col.name!r}])",
                    "is_good": False,
                }
            )
            drop_cols.append(col.name)
            score -= 5
            continue

        # ID-like string = warning (drop)
        if (
            not_single_const
            and is_text_or_unknown_type(col.type_str)
            and (col.unique_pct or 0.0) > STR_ID_UNIQUE_PCT
        ):
            issues.append(
                {
                    "column": col.name,
                    "severity": "warning",
                    "message": f"{int(col.unique_approx or 0):,} unique values, ID-like string",
                    "fix_code": f"df = df.drop(columns=[{col.name!r}])",
                    "is_good": False,
                }
            )
            drop_cols.append(col.name)
            score -= 5
            continue

        # Constant column = info (drop)
        if col.is_constant:
            issues.append(
                {
                    "column": col.name,
                    "severity": "info",
                    "message": "Constant value",
                    "fix_code": f"df = df.drop(columns=[{col.name!r}])",
                    "is_good": False,
                }
            )
            drop_cols.append(col.name)
            score -= 2
            continue

        # Moderate nulls = critical (impute)
        if col.null_pct > NULL_IMPUTE_PCT:
            if is_numeric_type(col.type_str):
                fix = (
                    f"df[{col.name!r}] = pd.to_numeric(df[{col.name!r}], errors='coerce'); "
                    f"df[{col.name!r}] = df[{col.name!r}].fillna(df[{col.name!r}].median())"
                )
            else:
                fix = f"df[{col.name!r}] = df[{col.name!r}].fillna(df[{col.name!r}].mode()[0])"
            issues.append(
                {
                    "column": col.name,
                    "severity": "critical",
                    "message": f"{col.null_pct:.1f}% nulls",
                    "fix_code": fix,
                    "is_good": False,
                }
            )
            score -= 10
            col_has_issue = True

        # High cardinality string = warning (encode)
        if (
            is_text_or_unknown_type(col.type_str)
            and (col.unique_approx or 0) > HIGH_CARDINALITY_UNIQUE_APPROX
        ):
            issues.append(
                {
                    "column": col.name,
                    "severity": "warning",
                    "message": f"{int(col.unique_approx or 0):,} unique values, high cardinality",
                    "fix_code": f"df[{col.name!r}] = pd.Categorical(df[{col.name!r}]).codes",
                    "is_good": False,
                }
            )
            score -= 3
            col_has_issue = True

        # Outlier = info (clip)
        if is_outlier_column(col):
            mult_label = (
                4 if (col.unique_approx is not None and col.unique_approx <= 10) else 10
            )
            issues.append(
                {
                    "column": col.name,
                    "severity": "info",
                    "message": f"Extreme outliers (max {col.val_max:.1f} > {mult_label}x mean)",
                    "fix_code": (
                        f"upper = df[{col.name!r}].quantile(0.99); "
                        f"df[{col.name!r}] = df[{col.name!r}].clip(upper=upper)"
                    ),
                    "is_good": False,
                }
            )
            score -= 2
            col_has_issue = True

        if col_has_issue:
            continue

        # "Looks good" — no issues
        msg = _looks_good_message(col)
        issues.append(
            {
                "column": col.name,
                "is_good": True,
                "good_message": msg,
            }
        )

    if target and not target_matched:
        issues.append(
            {
                "column": target,
                "severity": "critical",
                "message": f"Target column '{target}' not found in dataset",
                "fix_code": "",
                "is_good": False,
            }
        )
        score -= 30

    score = max(0, min(100, score))
    feature_total = p.num_cols - (1 if target_matched else 0)
    recommended_feature_count = max(0, feature_total - len(set(drop_cols)))

    return {
        "score": score,
        "issues": issues,
        "drop_cols": list(dict.fromkeys(drop_cols)),  # dedupe, preserve order
        "recommended_feature_count": recommended_feature_count,
    }


def _looks_good_message(col) -> str:
    """Generate a 'looks good' message for a healthy column."""
    unique_approx = getattr(col, "unique_approx", None)
    # Binary target
    if (
        is_numeric_type(col.type_str)
        and col.val_min == 0
        and col.val_max == 1
        and unique_approx is not None
        and unique_approx <= 2
    ):
        return "binary (0/1), good ML target"

    # Low-cardinality categorical
    if (
        is_int_type(col.type_str)
        and unique_approx is not None
        and unique_approx <= LOOKS_GOOD_MAX_UNIQUE_INT
    ):
        return f"{unique_approx} unique values, good categorical feature"

    if (
        normalize_col_type(col.type_str) == "str"
        and unique_approx is not None
        and unique_approx <= LOOKS_GOOD_MAX_UNIQUE_STR
    ):
        return f"{unique_approx} unique values, good categorical feature"

    # Clean numeric
    if is_numeric_type(col.type_str) and col.null_pct < LOOKS_GOOD_MAX_NULL_PCT:
        return f"clean numeric (nulls={col.null_pct:.1f}%)"

    return "no issues detected"


def ml_ready(
    path: Any,
    target: str | None = None,
    sample_size: int | None = None,
    correlate: bool = False,
    print_output: bool = True,
) -> tuple[int, dict]:
    """
    Check if a dataset is ready for Machine Learning.

    Provides a score (0-100) with a visual progress bar, Target Column section,
    and Feature Verdict Table with plain-English action recommendations.

    Args:
        path (str): Path to a ``.csv``, ``.parquet``, or ``.arrow`` file.
        target (str, optional): Target/label column name.
        sample_size (int, optional): Max rows to sample.
        correlate (bool, optional): Whether to compute correlation matrix.

    Example::

        import zedda as zd
        zd.ml_ready("data.csv", target="churn")
    """
    from ._engine import scan
    from ._errors import ZeddaError
    from ._format import safe_symbol, section_header, render_quality_bar, quality_label
    from ._warnings import detect_column_issues, get_fix_action, is_outlier_column
    import time
    from pathlib import Path

    try:
        from rich.console import Console
        from rich.table import Table
        from rich import box
        from rich.markup import escape as rich_escape

        _console_default = Console()
        _rich_default = True
    except ImportError:
        _console_default = None
        _rich_default = False

    import sys

    zd_mod = sys.modules.get("zedda")
    rich_avail = (
        getattr(zd_mod, "_RICH_AVAILABLE", _rich_default)
        if zd_mod is not None
        else _rich_default
    )
    console_obj = (
        getattr(zd_mod, "_console", _console_default)
        if zd_mod is not None
        else _console_default
    )

    if not rich_avail or console_obj is None:
        raise ZeddaError(
            "Rich is required for terminal output. Install with: pip install rich"
        )
    _console = console_obj

    t0 = time.perf_counter()
    if (
        hasattr(path, "columns")
        and not hasattr(path, "to_pandas")
        and not hasattr(path, "iloc")
    ):
        p = path
    else:
        p = scan(path, sample_size=sample_size, correlate=correlate)
    total_ms = (time.perf_counter() - t0) * 1000

    readiness_data = compute_ml_readiness_score(p, target=target)
    report = dict(readiness_data)
    report["issues"] = [
        i for i in readiness_data.get("issues", []) if not i.get("is_good")
    ]
    report["all_verdicts"] = readiness_data.get("issues", [])

    if not print_output:
        return readiness_data["score"], report
    total_ms = (time.perf_counter() - t0) * 1000

    file_name = getattr(p, "file_name", str(path))
    safe_file_name = rich_escape(str(file_name))
    scan_str = (
        f"{total_ms / 1000:.1f} sec" if total_ms >= 10_000 else f"{total_ms:.0f} ms"
    )

    crit_sym = safe_symbol("✗", "[X]")
    warn_sym = safe_symbol("⚠", "[!]")
    check_sym = safe_symbol("✓", "[OK]")
    bullet = safe_symbol("·", "-")

    from . import __version__

    # Header
    _console.print(
        f"\n[bold blue]zedda[/bold blue] [dim]v{__version__}[/dim]  {bullet}  "
        f"[bold]ml_ready mode[/bold]\n"
    )
    _console.print(
        f"[dim]Scanning[/dim]   [cyan]{safe_file_name}[/cyan]   ...  {scan_str}\n"
    )

    # ML Readiness Score
    score = readiness_data["score"]

    # Base quality score (reuse canonical quality heuristic)
    from ._profile_print import _quality_score

    base_score = _quality_score(p)

    bar = render_quality_bar(score)
    color, label = quality_label(score)

    _console.print(section_header("ML Readiness Score"))
    _console.print(f"  Base Data Quality score : {base_score} / 100")
    score_diff = score - base_score
    diff_str = f"({score_diff:+} pts from base)" if score_diff != 0 else ""
    _console.print(
        f"  [{color}]ML Readiness score      : {score} / 100  {bar}  {label}  {diff_str}[/{color}]\n"
    )

    # Target Column
    _console.print(section_header("Target Column"))
    detected_target = None
    if target:
        target_col = next((c for c in p.columns if c.name == target), None)
        if target_col:
            detected_target = target_col.name
            _console.print(
                f"  Target       : [bold cyan]'{rich_escape(target)}'[/bold cyan] (using specified target)"
            )
        else:
            _console.print(
                f"  Target       : [bold yellow]'{rich_escape(target)}'[/bold yellow] (specified target not found)"
            )
    else:
        # Candidate binary column detection without silent authoritative assignment
        binary_cand = next(
            (
                c
                for c in p.columns
                if c.type_str in ("int", "float")
                and c.val_min == 0
                and c.val_max == 1
                and (
                    c.unique_exact == 2
                    or (c.unique_approx is not None and c.unique_approx <= 2)
                )
            ),
            None,
        )
        if binary_cand:
            _console.print(
                f"  Target       : [dim]None specified — '{rich_escape(binary_cand.name)}' is a candidate binary column (unconfirmed)[/dim]"
            )
        else:
            _console.print(
                "  Target       : [dim]None specified (unsupervised / feature audit mode)[/dim]"
            )
    _console.print()

    # Feature Verdict Table
    _console.print(section_header("Feature Verdict Table (heuristic suggestions)"))
    table_verdict = Table(
        show_header=True,
        header_style="bold white on blue",
        border_style="dim",
        box=box.SIMPLE_HEAVY,
        padding=(0, 1),
    )
    table_verdict.add_column("Feature", style="bold cyan", min_width=12)
    table_verdict.add_column("Recommendation", min_width=14)
    table_verdict.add_column("Reason (evidence-based)", min_width=25)
    table_verdict.add_column("Action", min_width=20)

    drop_cols = []
    keep_cols = []

    for col in p.columns:
        if detected_target and col.name == detected_target:
            table_verdict.add_row(
                rich_escape(col.name),
                "[bold green]TARGET[/bold green]",
                "Target / label column",
                "Keep as target",
            )
            continue

        issues_found = detect_column_issues(col, p)
        if not issues_found:
            table_verdict.add_row(
                rich_escape(col.name),
                "[bold green]KEEP as-is[/bold green]",
                "Clean distribution",
                "Keep as-is",
            )
            keep_cols.append(col.name)
        else:
            drop_issue = next(
                (i for i in issues_found if i.get("action") == "drop"), None
            )
            issue = drop_issue or issues_found[0]
            action = get_fix_action(col, issue)
            if action["action_type"] == "drop":
                table_verdict.add_row(
                    rich_escape(col.name),
                    "[bold red]DROP[/bold red]",
                    action["message"],
                    "Drop column",
                )
                drop_cols.append(col.name)
            else:
                atype = action["action_type"]
                if atype == "impute":
                    act_desc = (
                        "Impute median"
                        if col.type_str in ("int", "float")
                        else "Impute mode"
                    )
                elif atype == "encode":
                    act_desc = "Label encode"
                elif atype == "clip":
                    act_desc = "Clip p99"
                elif atype == "drop_invalid":
                    act_desc = "Coerce invalid"
                else:
                    act_desc = "Fix issue"
                table_verdict.add_row(
                    rich_escape(col.name),
                    "[bold yellow]KEEP after fix[/bold yellow]",
                    action["message"],
                    act_desc,
                )
                keep_cols.append(col.name)

    _console.print(table_verdict)
    _console.print()

    # Footer
    recommended = len(keep_cols)
    _console.print(
        f"  [dim]Recommended features for training: {recommended} of {p.num_cols} candidate columns.[/dim]"
    )
    _console.print(
        f'  [dim]Run zd.fix("{safe_file_name}") to generate executable pipeline code.[/dim]\n'
    )
    return readiness_data["score"], report


def persist_encoding_mapping(
    mapping: dict[str, dict[Any, int]], output_path: str | Path
) -> str:
    """Persist categorical encoding mapping as a versioned JSON artifact."""
    import json

    path = Path(output_path)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(mapping, f, indent=2, default=str)
    return str(path)
