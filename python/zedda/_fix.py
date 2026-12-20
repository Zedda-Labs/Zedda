"""
zedda._fix — fix code generation logic.

FIX Batch 29 / P-M1: Extracted from __init__.py to reduce module size.
Contains the pure fix-generation logic — no Rich console dependency.
The presentation layer (Rich rendering) stays in __init__.py.

Internal — not part of the public API.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from ._constants import (
    HIGH_CARDINALITY_UNIQUE_APPROX,
    ID_UNIQUE_PCT,
    NULL_HIGH_PCT,
    is_int_type,
    is_numeric_type,
    is_text_or_unknown_type,
)
from ._warnings import is_outlier_column, detect_column_issues, get_fix_action
from ._format import safe_col_name


def generate_fix_code(p: Any) -> dict:
    """Generate copy-paste-ready pandas fix code for all detected issues.

    Returns a dict with:
        null_fixes: list of (display_line, code_line) tuples
        outlier_fixes: list of (display_line, code_line) tuples
        id_fixes: list of (display_line, code_line) tuples
        cardinality_fixes: list of (display_line, code_line) tuples
        constant_fixes: list of (display_line, code_line) tuples
        all_code: list of str — all fix code lines for the copy-paste block
        n_issues: int — total number of issues found
    """
    null_fixes = []
    outlier_fixes = []
    id_fixes = []
    cardinality_fixes = []
    constant_fixes = []
    all_code = []

    # Priority order: drop > impute > clip > encode
    action_priority = {
        "drop": 1,
        "drop_invalid": 2,
        "impute": 3,
        "clip": 4,
        "encode": 5,
    }

    for col in p.columns:
        issues = detect_column_issues(col, p)
        if not issues:
            continue

        best_issue = None
        best_action = None
        best_pri = 99

        for issue in issues:
            action = get_fix_action(col, issue)
            if not action.get("fix_code"):
                continue
            pri = action_priority.get(action.get("action_type", ""), 99)
            if pri < best_pri:
                best_pri = pri
                best_issue = issue
                best_action = action

        if not best_action or best_issue is None:
            continue

        display_line = best_action.get("message", "")
        code_line = best_action.get("fix_code", "")
        itype = best_issue["type"]

        if itype in ("high_nulls", "moderate_nulls", "type_mismatch"):
            null_fixes.append((display_line, code_line))
        elif itype == "outlier":
            outlier_fixes.append((display_line, code_line))
        elif itype in ("id_like", "id_like_string"):
            id_fixes.append((display_line, code_line))
        elif itype == "high_cardinality":
            cardinality_fixes.append((display_line, code_line))
        elif itype == "constant":
            constant_fixes.append((display_line, code_line))

        all_code.append(code_line)

    n_issues = (
        len(null_fixes)
        + len(outlier_fixes)
        + len(id_fixes)
        + len(cardinality_fixes)
        + len(constant_fixes)
    )

    return {
        "null_fixes": null_fixes,
        "outlier_fixes": outlier_fixes,
        "id_fixes": id_fixes,
        "cardinality_fixes": cardinality_fixes,
        "constant_fixes": constant_fixes,
        "all_code": all_code,
        "n_issues": n_issues,
    }


def apply_fixes_to_dataframe(df: Any, p: Any) -> Any:
    """Apply all detected fixes to a pandas DataFrame in-place.

    FIX P-C2: Uses clip-at-99th-percentile for outliers (not log1p).
    FIX P-C3: Guards mode() against empty Series.
    FIX P-M27: Reuses _is_outlier_column predicate.

    Returns the modified DataFrame.
    """
    import pandas as pd

    # Apply null fixes
    for col in p.columns:
        if col.null_pct > 1 and col.name in df.columns:
            if col.null_pct > NULL_HIGH_PCT:
                df = df.drop(columns=[col.name], errors="ignore")
            elif is_numeric_type(col.type_str):
                coerced = pd.to_numeric(df[col.name], errors="coerce")
                median_val = coerced.median()
                df[col.name] = (
                    coerced.fillna(median_val) if pd.notna(median_val) else coerced
                )
            elif is_text_or_unknown_type(col.type_str):
                m = df[col.name].mode()
                if not m.empty:
                    df[col.name] = df[col.name].fillna(m[0]).infer_objects()

    # Apply outlier fixes (clip, not log1p — FIX P-C2)
    for col in p.columns:
        if is_outlier_column(col) and col.name in df.columns:
            upper = (
                pd.to_numeric(df[col.name], errors="coerce")
                .astype(float)
                .quantile(0.99)
            )
            if pd.notna(upper):
                df[col.name] = (
                    pd.to_numeric(df[col.name], errors="coerce")
                    .astype(float)
                    .clip(upper=upper)
                )

    # Apply ID integer and constant drops (matching detect_column_issues null_pct <= 50)
    drop_cols: list[str] = []
    for col in p.columns:
        if col.name not in df.columns:
            continue
        unique_pct = float(getattr(col, "unique_pct", 0.0) or 0.0)
        is_const = bool(getattr(col, "is_constant", False))
        null_pct = float(getattr(col, "null_pct", 0.0) or 0.0)
        if (
            is_int_type(col.type_str)
            and unique_pct > ID_UNIQUE_PCT
            and not is_outlier_column(col)
        ) or (is_const and null_pct <= 1.0):
            drop_cols.append(col.name)
    if drop_cols:
        df = df.drop(columns=drop_cols, errors="ignore")

    # Apply encoding fixes for high-cardinality string columns (impute missing first)
    for col in p.columns:
        if (
            is_text_or_unknown_type(col.type_str)
            and col.name in df.columns
            and col.unique_approx is not None
            and col.unique_approx > HIGH_CARDINALITY_UNIQUE_APPROX
        ):
            if df[col.name].isna().any():
                m = df[col.name].mode()
                fill_s = m[0] if not m.empty else "Unknown"
                df[col.name] = df[col.name].fillna(fill_s)
            df[col.name] = pd.Categorical(df[col.name]).codes

    return df


def fix(
    path: Any,
    apply: bool = False,
    sample_size: int | None = None,
    correlate: bool = False,
) -> Any:
    """
    Scan a dataset and generate copy-paste-ready pandas fix code.

    Automatically detects the most common data quality problems and
    prints grouped, actionable pandas snippets you can paste directly
    into your data preparation notebook or script.
    """
    from ._engine import scan
    from ._errors import ZeddaError
    from ._format import safe_symbol
    from pathlib import Path

    def _plain_escape(val: str) -> str:
        return str(val)

    rich_escape: Callable[[str], str]

    try:
        from rich.console import Console
        from rich.markup import escape as _rich_escape
        from rich.panel import Panel

        _console_default = Console()
        _rich_default = True
        rich_escape = _rich_escape
    except ImportError:
        _console_default = None
        _rich_default = False
        rich_escape = _plain_escape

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

    p = scan(path, sample_size=sample_size, correlate=correlate)

    null_fixes = []
    outlier_fixes = []
    id_col_fixes = []
    encoding_fixes = []

    # Priority order: drop > impute > clip > encode > drop_invalid
    action_priority = {
        "drop": 1,
        "impute": 2,
        "clip": 3,
        "encode": 4,
        "drop_invalid": 5,
    }

    for col in p.columns:
        issues = detect_column_issues(col, p)
        if not issues:
            continue

        best_issue = None
        best_action = None
        best_pri = 99

        for issue in issues:
            action = get_fix_action(col, issue)
            if not action.get("fix_code"):
                continue
            pri = action_priority.get(action.get("action_type", ""), 99)
            if pri < best_pri:
                best_pri = pri
                best_issue = issue
                best_action = action

        if not best_action or best_issue is None:
            continue

        arrow_r = safe_symbol("→", "->")
        safe_comment = rich_escape(str(best_action["comment"]))
        safe_action_desc = rich_escape(
            best_action["fix_action"].split("—")[0].strip(" .").lower()
        )
        display_line = (
            f"  [cyan]{best_action['display']}[/cyan]  "
            f"[dim]{arrow_r} {safe_comment} {arrow_r} {safe_action_desc}[/dim]"
        )
        code_line = f"{best_action['fix_code']}  # {best_action['comment']}"

        if (
            best_action["action_type"] == "drop"
            and best_issue["type"] == "high_nulls"
            or best_action["action_type"] in ("impute", "drop_invalid")
        ):
            null_fixes.append((display_line, code_line))
        elif best_action["action_type"] == "clip":
            outlier_fixes.append((display_line, code_line))
        elif (
            best_action["action_type"] == "drop" and best_issue["type"] != "high_nulls"
        ):
            id_col_fixes.append((display_line, code_line))
        elif best_action["action_type"] == "encode":
            encoding_fixes.append((display_line, code_line))

    all_fixes = null_fixes + outlier_fixes + id_col_fixes + encoding_fixes
    if not all_fixes:
        _console.print(
            Panel(
                "[green]No fixes needed![/green]  "
                "Your dataset looks clean and ML-ready.",
                title="[bold green]zd.fix() - All Clear[/bold green]",
                border_style="green",
                expand=False,
            )
        )
        if apply:
            try:
                from ._resolve import load_dataframe

                return load_dataframe(path)
            except Exception:
                return None
        return None

    n_issues = len(all_fixes)
    summary = (
        f"[bold]{n_issues} issue{'s' if n_issues > 1 else ''} found[/bold] "
        f"across [cyan]{p.num_cols}[/cyan] columns.\n"
        f"[dim]Scroll down for the full copy-paste block.[/dim]"
    )
    file_name = getattr(p, "file_name", str(path))
    safe_file_name = rich_escape(str(file_name))
    _console.print(
        Panel(
            summary,
            title=f"[bold yellow]zd.fix() - {safe_file_name}[/bold yellow]",
            border_style="yellow",
            expand=False,
        )
    )

    sq_icon = safe_symbol("◼", "[*]")
    if null_fixes:
        _console.print(
            f"\n[bold red]{sq_icon}  MISSING VALUES[/bold red]  "
            "[dim](fills nulls with median / mode)[/dim]"
        )
        for display, _ in null_fixes:
            _console.print(display)

    if outlier_fixes:
        _console.print(
            f"\n[bold magenta]{sq_icon}  OUTLIERS[/bold magenta]  "
            # FIX BUG-20: Heading now correctly says "clip" to match the actual code.
            "[dim](clips extreme values at the 99th percentile)[/dim]"
        )
        for display, _ in outlier_fixes:
            _console.print(display)

    if id_col_fixes:
        _console.print(
            f"\n[bold blue]{sq_icon}  ID COLUMNS[/bold blue]  "
            "[dim](high-uniqueness integers - useless for ML)[/dim]"
        )
        for display, _ in id_col_fixes:
            _console.print(display)

    if encoding_fixes:
        _console.print(
            f"\n[bold cyan]{sq_icon}  ENCODING[/bold cyan]  "
            "[dim](high-cardinality strings -> numeric codes)[/dim]"
        )
        for display, _ in encoding_fixes:
            _console.print(display)

    _console.print(
        "\n[bold]Copy-Paste Block:[/bold]  "
        "[dim](paste this into your notebook or script)[/dim]"
    )

    needs_pandas = bool(encoding_fixes) or any("pd." in code for _, code in all_fixes)
    if needs_pandas:
        _console.print("[dim]import pandas as pd[/dim]")

    for _, code in all_fixes:
        _console.print(f"  [cyan]{rich_escape(code)}[/cyan]")
    _console.print()

    if apply:
        try:
            import numpy as np
            import pandas as pd
        except ImportError:
            _console.print(
                "[red]pandas / numpy not installed - cannot apply fixes.[/red]\n"
                "Run: pip install pandas numpy"
            )
            return None

        from ._resolve import load_dataframe

        df = load_dataframe(path)

        return apply_fixes_to_dataframe(df, p)

    return None
