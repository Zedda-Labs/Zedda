"""
zedda._clean — canonical dataset cleaning orchestration.

Phase 5.8: Migrated from __init__.py to this canonical module.
Contains the complete clean() public API (presentation + logic).
Helper sub-functions (create_backup, apply_cleaning_fixes,
write_audit_trail, undo_clean) remain here alongside.

Public API: clean(), _clean_undo()
Internal helpers: create_backup, apply_cleaning_fixes, write_audit_trail
"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import time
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
)
from ._models import Change, CleaningPlan

# ── Null-token set: must stay in sync with C++ fast_is_null in parsing_utils.hpp ──
# FIX X-02: pd.read_csv now uses the C++ predicate exposed via bindings (is_null_token).


def generate_plan(p: Any) -> CleaningPlan:
    """Generate a pure, immutable CleaningPlan from a DatasetProfile without side-effects.

    Each proposed Change explicitly cites the concrete Metric justification from the profile.
    """
    from ._warnings import is_outlier_column

    changes: list[Change] = []
    for col in getattr(p, "columns", []):
        col_name = getattr(col, "name", "<col>")
        null_pct = getattr(col, "null_pct", 0.0)
        type_str = getattr(col, "type_str", "unknown")
        unique_pct = getattr(col, "unique_pct", None)
        unique_pct = 0.0 if unique_pct is None else float(unique_pct)
        unique_approx = getattr(col, "unique_approx", None)
        is_constant = getattr(col, "is_constant", False)

        # High nulls -> drop (all column types, matching collect_warnings/clean)
        if null_pct > NULL_HIGH_PCT:
            changes.append(
                Change(
                    column=col_name,
                    operation="drop",
                    rationale=f"High null rate: {null_pct:.1f}% > {int(NULL_HIGH_PCT)}%",
                    reversible=False,
                )
            )
            continue

        # Moderate nulls -> impute (aligned with collect_warnings / clean > 5%)
        if null_pct > NULL_IMPUTE_PCT:
            method_desc = (
                "median for numeric"
                if is_numeric_type(type_str)
                else "mode for categorical"
            )
            changes.append(
                Change(
                    column=col_name,
                    operation="impute",
                    rationale=f"Null rate: {null_pct:.1f}% > {int(NULL_IMPUTE_PCT)}% ({method_desc})",
                    reversible=True,
                )
            )

        is_outlier = is_outlier_column(col)

        # ID-like integer -> drop
        if (
            is_int_type(type_str)
            and unique_pct > ID_UNIQUE_PCT
            and getattr(col, "total_count", 0) > 10
            and not is_outlier
        ):
            changes.append(
                Change(
                    column=col_name,
                    operation="drop",
                    rationale=f"ID-like integer column: {unique_pct:.1f}% unique > {int(ID_UNIQUE_PCT)}%",
                    reversible=False,
                )
            )
            continue

        # ID-like string -> drop (matches collect_warnings/clean)
        if (
            is_text_or_unknown_type(type_str)
            and unique_pct > STR_ID_UNIQUE_PCT
            and getattr(col, "total_count", 0) > 10
        ):
            changes.append(
                Change(
                    column=col_name,
                    operation="drop",
                    rationale=f"ID-like string column: {unique_pct:.1f}% unique > {int(STR_ID_UNIQUE_PCT)}%",
                    reversible=False,
                )
            )
            continue

        # High cardinality string -> encode
        if (
            is_text_or_unknown_type(type_str)
            and unique_approx is not None
            and unique_approx > HIGH_CARDINALITY_UNIQUE_APPROX
        ):
            changes.append(
                Change(
                    column=col_name,
                    operation="encode",
                    rationale=f"High cardinality string: approx {unique_approx} distinct values > {HIGH_CARDINALITY_UNIQUE_APPROX}",
                    reversible=True,
                )
            )
            continue

        # Constant column -> drop
        if is_constant and null_pct <= NULL_HIGH_PCT:
            changes.append(
                Change(
                    column=col_name,
                    operation="drop",
                    rationale="Constant column: 1 unique value across dataset",
                    reversible=False,
                )
            )
            continue

        # Outlier -> clip
        if is_outlier:
            val_max = getattr(col, "val_max", 0.0)
            mean_val = getattr(col, "mean", 0.0)
            mult = 4 if (unique_approx is not None and unique_approx <= 10) else 10
            changes.append(
                Change(
                    column=col_name,
                    operation="clip",
                    rationale=f"Extreme outlier: max {val_max} > {mult}x mean {mean_val}",
                    reversible=True,
                )
            )

    return CleaningPlan(
        proposed_changes=changes,
        generated_from=getattr(p, "file_name", "<profile>"),
        requires_approval=True,
        dry_run=True,
    )


def create_backup(path: str) -> str | None:
    """Create a backup of the file if it doesn't already exist.

    FIX P-H9: Backup path is {path}.zedda-backup. Only creates a backup
    if one doesn't already exist (idempotent — never overwrites the
    original backup).

    Returns the backup path, or None if no backup was created (e.g.,
    input is a temp file).
    """
    backup_path = str(path) + ".zedda-backup"
    if not Path(backup_path).exists():
        shutil.copy2(path, backup_path)
        return backup_path
    return None  # backup already exists — don't overwrite


# Canonical implementation lives in _clean_executor.py (re-exported for backwards compatibility).
from ._clean_executor import apply_cleaning_fixes  # noqa: F401


def write_audit_trail(
    audit_path: str,
    source_file: str,
    output_file: str,
    version: str,
    score_before: int,
    score_after: int,
    rows_before: int,
    rows_after: int,
    cols_before: int,
    cols_after: int,
    actions: list,
) -> None:
    """Write the JSON audit trail for a cleaning operation.

    FIX P-H10: Verifies the audit path is in the same directory as the
    output file (prevents path traversal via user-supplied output paths).
    """
    # Verify audit path is in the same directory as output
    if Path(audit_path).resolve().parent != Path(output_file).resolve().parent:
        raise ValueError("Audit path traversal detected — refusing to write.")

    audit_data = {
        "source_file": source_file,
        "output_file": Path(output_file).name,
        "zedda_version": version,
        "score_before": score_before,
        "score_after": score_after,
        "rows_before": rows_before,
        "rows_after": rows_after,
        "cols_before": cols_before,
        "cols_after": cols_after,
        "actions": actions,
    }
    with open(audit_path, "w", encoding="utf-8") as f:
        json.dump(audit_data, f, indent=2, ensure_ascii=False)


def _assign_masked_value(
    pd_mod: Any, df: Any, col_name: str, mask: Any, value: Any
) -> None:
    """Assign imputed or clipped values while preserving string-column fidelity."""
    if pd_mod.api.types.is_object_dtype(
        df[col_name]
    ) or pd_mod.api.types.is_string_dtype(df[col_name]):
        df.loc[mask, col_name] = str(value)
    else:
        df.loc[mask, col_name] = value


def undo_clean(path: str, force: bool = False) -> None:
    """Restore a file from its zedda backup."""
    _clean_undo(path, force=force)


# ─────────────────────────────────────────────────────────────────
#  clean() — canonical public API
#  Phase 5.8: Migrated from __init__.py into this module.
#  Orchestrates: scan → collect warnings → backup → apply fixes →
#  rescan → score → write audit trail → Rich output.
# ─────────────────────────────────────────────────────────────────
def clean(
    path: Any,
    output: str | None = None,
    sample_size: int | None = None,
    dry_run: bool = True,
    approved: bool = False,
) -> Any:
    """
    Auto-clean a dataset by applying all auto-fixable warnings.

    By default (``dry_run=True, approved=False``), generates and returns a
    ``CleaningPlan`` preview without modifying files. When executed with
    ``dry_run=False, approved=True``, creates a backup, applies fixes
    (impute, drop, encode), and saves the cleaned file with a JSON audit trail
    and rollback manifest.

    Args:
        path (str): Path to a ``.csv``, ``.parquet``, or ``.arrow`` file.
        output (str, optional): Output file path. If None, overwrites
            the original (after creating a backup).
        sample_size (int, optional): Max rows to sample for profiling.
        dry_run (bool, optional): If True, returns a CleaningPlan without modifying files (default: True).
        approved (bool, optional): Explicit approval flag for execution (default: False).

    Returns:
        pandas.DataFrame | CleaningPlan: The cleaned DataFrame or CleaningPlan (if dry_run=True or not approved).

    Example::

        import zedda as zd
        plan = zd.clean("titanic.csv")
        zd.clean("titanic.csv", output="titanic_clean.csv", dry_run=False, approved=True)
        zd.clean.undo("titanic.csv")  # restore from backup
    """
    from ._errors import ZeddaError
    from ._clean_executor import execute_cleaning_transaction

    # ── Rich resolution (matches _warnings.py / _merge.py pattern) ──
    try:
        from rich.console import Console
        from rich.markup import escape as rich_escape

        _console_default = Console()
        _rich_default = True
    except ImportError:
        _console_default = None
        _rich_default = False
        rich_escape = str  # type: ignore[assignment]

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

    # ── Resolve dependencies from zedda module ───────────────────────
    version = (
        getattr(zd_mod, "__version__", "0.4.9.1") if zd_mod is not None else "0.4.9.1"
    )

    from ._engine import scan as _scan_wrapper
    from ._warnings import collect_warnings as _collect_warnings
    from ._profile_print import _quality_score, _render_quality_bar, _quality_label
    from ._format import safe_symbol as _safe_symbol
    from ._resolve import resolve_input as _resolve_input, cleanup_temp as _cleanup_temp

    def _require_pyarrow():
        try:
            import pyarrow  # noqa: F401
            import pyarrow.parquet  # noqa: F401
        except ImportError as e:
            from ._errors import ZeddaError

            raise ZeddaError(
                "Parquet/Arrow support requires pyarrow, which is not "
                "installed. Install it with: pip install zedda[parquet]"
            ) from e

    resolved_path, is_in_memory = _resolve_input(path)

    try:
        import pandas as pd
    except ImportError:
        raise ZeddaError("pandas is required for clean(). Run: pip install pandas")

    try:
        file_name = (
            "<DataFrame>"
            if is_in_memory
            else (Path(path).name if isinstance(path, (str, Path)) else "<DataFrame>")
        )

        crit_sym = _safe_symbol("✗", "[X]")
        warn_sym = _safe_symbol("⚠", "[!]")
        check_sym = _safe_symbol("✓", "[OK]")
        arrow_r = _safe_symbol("→", "->")
        bullet = _safe_symbol("·", "-")

        # ── Profile BEFORE ──────────────────────────────────────────
        p = _scan_wrapper(resolved_path, sample_size=sample_size)
        plan = generate_plan(p)

        # Both dry_run and explicit non-approval are planning-only operations.
        if dry_run or not approved:
            return plan

        # ── Header ──────────────────────────────────────────────────
        _console.print(
            f"\n[bold blue]zedda[/bold blue] [dim]v{version}[/dim]  {bullet}  "
            f"[bold]clean mode[/bold]\n"
        )

        all_warnings = _collect_warnings(p)
        fixable = [w for w in all_warnings if w.get("auto_fixable")]

        score_before = _quality_score(p)
        n_critical = sum(1 for w in all_warnings if w["severity"] == "critical")
        n_warning = sum(1 for w in all_warnings if w["severity"] == "warning")
        n_info = sum(1 for w in all_warnings if w["severity"] == "info")

        bar = _render_quality_bar(score_before)
        color, label = _quality_label(score_before)

        _console.print("[bold]Before[/bold]")
        _console.print(
            f"  Quality score : [{color}]{score_before}/100  {bar}  {label}[/{color}]"
        )
        _console.print(
            f"  Issues found  : {len(all_warnings)}  "
            f"({n_critical} critical {bullet} {n_warning} warning{'s' if n_warning != 1 else ''}"
            f" {bullet} {n_info} info)\n"
        )

        if not fixable:
            _console.print(
                f"  [green]{check_sym}  No auto-fixable issues — data is already clean![/green]\n"
            )
            if output is not None:
                from ._resolve import load_dataframe, save_dataframe

                clean_df = load_dataframe(path if is_in_memory else resolved_path)
                save_dataframe(clean_df, output)
                return clean_df if is_in_memory else None
            if is_in_memory:
                from ._resolve import load_dataframe

                return load_dataframe(path)
            return None

        # ── Load the data ───────────────────────────────────────────
        from ._resolve import _detect_text_dialect, load_dataframe

        ext = Path(str(resolved_path)).suffix.lower()
        if not is_in_memory and ext in (".csv", ".tsv", ".txt"):
            # FIX X-02: Use C++ fast_is_null via bindings and skip_blank_lines=False
            # so whitespace-only rows are preserved and NA sets stay identical to scan().
            try:
                from .fasteda_core import is_null_token
            except (ImportError, AttributeError):
                _NULL_TOKENS = {
                    "",
                    "?",
                    "na",
                    "nan",
                    "n/a",
                    "null",
                    "none",
                    "#n/a",
                }

                def is_null_token(tok: str) -> bool:
                    s = tok.strip()
                    return not s or s.lower() in _NULL_TOKENS

            import numpy as np

            sep, enc = _detect_text_dialect(str(resolved_path), ext)
            df = pd.read_csv(
                resolved_path,
                sep=sep,
                encoding=enc,
                skip_blank_lines=False,
                na_filter=False,
                dtype=str,
            )
            for c in df.columns:
                if pd.api.types.is_object_dtype(df[c]) or pd.api.types.is_string_dtype(
                    df[c]
                ):
                    mask = df[c].apply(
                        lambda x: isinstance(x, str) and is_null_token(x)
                    )
                    df.loc[mask, c] = np.nan
        else:
            df = load_dataframe(path if is_in_memory else resolved_path)

        orig_num_types: dict[str, str] = {
            c.name: c.type_str for c in p.columns if is_numeric_type(c.type_str)
        }

        def _restore_numeric_dtypes(frame: Any) -> Any:
            if not orig_num_types:
                return frame
            out_frame = frame.copy()
            for cname, ctype in orig_num_types.items():
                if cname not in out_frame.columns:
                    continue
                if pd.api.types.is_object_dtype(
                    out_frame[cname]
                ) or pd.api.types.is_string_dtype(out_frame[cname]):
                    coerced_col = pd.to_numeric(out_frame[cname], errors="coerce")
                    if coerced_col.isna().sum() > out_frame[cname].isna().sum():
                        continue
                    if is_int_type(ctype):
                        non_na = coerced_col.dropna()
                        if not non_na.empty and (non_na % 1 == 0).all():
                            try:
                                out_frame[cname] = (
                                    coerced_col.astype("int64")
                                    if coerced_col.isna().sum() == 0
                                    else coerced_col.astype("Int64")
                                )
                                continue
                            except (ValueError, TypeError, OverflowError):
                                pass
                    out_frame[cname] = coerced_col
            return out_frame

        rows_before = len(df)
        cols_before = len(df.columns)
        _scan_row_count = p.num_rows

        # ── Apply fixes ─────────────────────────────────────────────
        _console.print("[bold]Applying Fixes[/bold]")
        audit_actions = []
        dropped_cols = []

        for w in fixable:
            col_name = w["column"]
            action = w["action_type"]
            safe_display = rich_escape(col_name)

            if action == "drop":
                if col_name in df.columns:
                    reason = w["message"]
                    df = df.drop(columns=[col_name])
                    dropped_cols.append(col_name)
                    _console.print(
                        f"  [green]{check_sym}[/green]  {safe_display} {arrow_r} dropped ({reason})"
                        f"      [dim]col removed[/dim]"
                    )
                    audit_actions.append(
                        {
                            "column": col_name,
                            "action": "drop",
                            "reason": w["message"],
                        }
                    )

            elif action == "drop_invalid":
                if col_name in df.columns:
                    col_obj = next((c for c in p.columns if c.name == col_name), None)
                    coerced_count = 0
                    if col_obj and is_numeric_type(col_obj.type_str):
                        before_nulls = int(df[col_name].isnull().sum())
                        coerced_data = pd.to_numeric(df[col_name], errors="coerce")
                        after_nulls = int(coerced_data.isnull().sum())
                        coerced_count = max(0, after_nulls - before_nulls)
                        df[col_name] = coerced_data
                    _console.print(
                        f"  [green]{check_sym}[/green]  {safe_display} {arrow_r} coerced invalid values"
                        f"      [dim]{coerced_count} cells[/dim]"
                    )
                    audit_actions.append(
                        {
                            "column": col_name,
                            "action": "drop_invalid",
                            "cells_coerced": coerced_count,
                        }
                    )

            elif action == "impute":
                if col_name in df.columns:
                    col_data = df[col_name]
                    col_obj = next((c for c in p.columns if c.name == col_name), None)
                    null_count = (
                        int(col_data.isnull().sum())
                        if getattr(p, "is_sampled", False) or not col_obj
                        else int(col_obj.null_count)
                    )
                    if col_obj and is_numeric_type(col_obj.type_str):
                        coerced_data = pd.to_numeric(col_data, errors="coerce")
                        coerced_count = max(
                            0, int(coerced_data.isnull().sum() - null_count)
                        )

                        fill_val = coerced_data.median()
                        expected_fix = null_count + coerced_count
                        if pd.notna(fill_val):
                            before_nas = int(coerced_data.isna().sum())
                            _assign_masked_value(
                                pd, df, col_name, coerced_data.isna(), fill_val
                            )
                            actual_fixed = before_nas - int(df[col_name].isna().sum())
                            if actual_fixed != expected_fix:
                                raise ZeddaError(
                                    f"X-02 cell-count guard: plan claimed {expected_fix} nulls in {col_name}, but actually fixed {actual_fixed}."
                                )

                            _console.print(
                                f"  [green]{check_sym}[/green]  {safe_display}"
                                f" {arrow_r} median imputed ({fill_val:.2f})"
                                f"      [dim]{expected_fix} cells[/dim]"
                            )
                            if coerced_count > 0:
                                _console.print(
                                    f"     [yellow]{warn_sym}[/yellow]  {safe_display} — {coerced_count} values could not be parsed as numbers and were treated as missing before imputation."
                                )
                            audit_actions.append(
                                {
                                    "column": col_name,
                                    "action": "impute",
                                    "fill_value": str(fill_val),
                                    "cells_fixed": expected_fix,
                                }
                            )
                    else:
                        m = col_data.mode()
                        fill_val = m[0] if not m.empty else "Unknown"
                        expected_fix = null_count
                        before_nas = int(col_data.isna().sum())
                        _assign_masked_value(
                            pd, df, col_name, col_data.isna(), fill_val
                        )
                        actual_fixed = before_nas - int(df[col_name].isna().sum())
                        if actual_fixed != expected_fix:
                            raise ZeddaError(
                                f"X-02 cell-count guard: plan claimed {expected_fix} nulls in {col_name}, but actually fixed {actual_fixed}."
                            )
                        _console.print(
                            f"  [green]{check_sym}[/green]  {safe_display}"
                            f" {arrow_r} mode imputed ({fill_val})"
                            f"      [dim]{expected_fix} cells[/dim]"
                        )
                        audit_actions.append(
                            {
                                "column": col_name,
                                "action": "impute",
                                "fill_value": str(fill_val),
                                "cells_fixed": expected_fix,
                            }
                        )

            elif action == "encode":
                if col_name in df.columns:
                    n_unique = df[col_name].nunique()
                    df[col_name] = pd.Categorical(df[col_name]).codes
                    _console.print(
                        f"  [green]{check_sym}[/green]  {safe_display}"
                        f" {arrow_r} label encoded ({n_unique} unique)"
                        f"      [dim]encoded[/dim]"
                    )
                    audit_actions.append(
                        {
                            "column": col_name,
                            "action": "encode",
                            "unique_values": n_unique,
                        }
                    )

            elif action == "clip":
                if col_name in df.columns:
                    # FIX BUG-15: Coerce to numeric before calling .quantile() to
                    # prevent crashes on object dtype columns.
                    numeric_col = pd.to_numeric(df[col_name], errors="coerce")
                    upper = numeric_col.quantile(0.99)
                    if pd.notna(upper):
                        mask = numeric_col > upper
                        clipped = int(mask.sum())
                        if (
                            clipped > 0
                            and pd.api.types.is_integer_dtype(df[col_name])
                            and not float(upper).is_integer()
                        ):
                            df[col_name] = df[col_name].astype(float)
                        _assign_masked_value(pd, df, col_name, mask, upper)
                        _console.print(
                            f"  [green]{check_sym}[/green]  {safe_display}"
                            f" {arrow_r} clipped at p99 ({upper:.2f})"
                            f"      [dim]{clipped} cells[/dim]"
                        )
                        audit_actions.append(
                            {
                                "column": col_name,
                                "action": "clip",
                                "upper_bound": float(upper),
                                "cells_clipped": clipped,
                            }
                        )

        # ── Compute AFTER score ─────────────────────────────────────
        score_after: int | None = None
        tmp_path: str | None = None
        try:
            try:
                _require_pyarrow()
                import pyarrow as pa
                import pyarrow.parquet as pq

                tmp = tempfile.NamedTemporaryFile(suffix=".parquet", delete=False)
                tmp.close()
                tmp_path = tmp.name
                table = pa.Table.from_pandas(df, preserve_index=False)
                pq.write_table(table, tmp_path)
            except (ImportError, ZeddaError):
                # Fallback to CSV rescan when pyarrow is unavailable
                if tmp_path:
                    _cleanup_temp(tmp_path)
                tmp = tempfile.NamedTemporaryFile(suffix=".csv", delete=False)
                tmp.close()
                tmp_path = tmp.name
                df.to_csv(tmp_path, index=False)

            p_after = _scan_wrapper(tmp_path)
            score_after = _quality_score(p_after, original_cols=cols_before)
        except Exception:
            score_after = None
        finally:
            if tmp_path:
                _cleanup_temp(tmp_path)

        if score_after is None:
            score_after = score_before

        improvement = score_after - score_before
        rows_after = len(df)
        cols_after = len(df.columns)

        # FIX X-02: Guard against silent row loss during CSV loading/cleaning.
        if not is_in_memory and ext == ".csv" and rows_after != _scan_row_count:
            raise ZeddaError(
                f"X-02 row-count guard: pandas read {rows_before} rows but "
                f"clean produced {rows_after} rows. This means rows were "
                f"silently dropped during pd.read_csv (e.g. blank-line handling). "
                f"scan() reported {_scan_row_count} rows. "
                f"Aborting to prevent silent data loss."
            )

        bar_a = _render_quality_bar(score_after)
        color_a, label_a = _quality_label(score_after)

        _console.print("\n[bold]After[/bold]")
        sign = "+" if improvement >= 0 else ""
        color_imp = "green" if improvement >= 0 else "red"
        _console.print(
            f"  Quality score : [{color_a}]{score_after}/100  "
            f"{bar_a}  {label_a}[/{color_a}]"
            f"  [{color_imp}]({sign}{improvement} points)[/{color_imp}]"
        )
        n_dropped = len(dropped_cols)
        _console.print(
            f"  Rows : {rows_before:,} {arrow_r} {rows_after:,}   "
            f"Cols : {cols_before} {arrow_r} {cols_after}"
            + (f"  ({n_dropped} dropped)" if n_dropped > 0 else "")
        )

        # ── Transactional Save Output ───────────────────────────────
        t0 = time.perf_counter()
        target_path = (
            None
            if (is_in_memory and not output)
            else (output if output else str(resolved_path))
        )
        typed_df = _restore_numeric_dtypes(df)
        target_ext = Path(target_path).suffix.lower() if target_path else ""
        df_to_write = (
            df
            if target_path is not None and target_ext in (".csv", ".tsv", ".txt")
            else typed_df
        )

        exec_record, out_path, backup_path, manifest_path = (
            execute_cleaning_transaction(
                df=df_to_write,
                plan=plan,
                target_path=target_path,
                audit_actions=audit_actions,
                score_before=score_before,
                score_after=score_after,
                version=version,
                approved_by="user" if approved else "unapproved",
            )
        )
        elapsed = (time.perf_counter() - t0) * 1000

        # Legacy audit trail file compatibility
        audit_path = None
        if out_path is not None:
            audit_path = str(Path(out_path).with_suffix("")) + ".audit.json"
            if Path(audit_path).resolve().parent != Path(out_path).resolve().parent:
                raise ZeddaError("Audit path traversal detected — refusing to write.")
            audit_data = {
                "source_file": file_name,
                "output_file": Path(out_path).name,
                "zedda_version": version,
                "score_before": score_before,
                "score_after": score_after,
                "rows_before": rows_before,
                "rows_after": rows_after,
                "cols_before": cols_before,
                "cols_after": cols_after,
                "actions": audit_actions,
            }
            from ._format import atomic_write_text

            atomic_write_text(
                audit_path,
                json.dumps(audit_data, indent=2, ensure_ascii=False),
            )

        _console.print("\n[bold]Output[/bold]")
        if out_path is not None:
            _console.print(
                f"  [green]{check_sym}[/green]  Clean file  {arrow_r} {Path(out_path).name}"
            )
            if audit_path:
                _console.print(
                    f"  [green]{check_sym}[/green]  Audit trail {arrow_r} {Path(audit_path).name}"
                )
            if manifest_path:
                _console.print(
                    f"  [green]{check_sym}[/green]  Rollback manifest {arrow_r} {Path(manifest_path).name}"
                )
            if backup_path:
                _console.print(
                    f"     Time: {elapsed:.1f}ms  {bullet}  Backup: {Path(backup_path).name}\n"
                )
            else:
                _console.print(f"     Time: {elapsed:.1f}ms\n")
        else:
            _console.print(
                f"  [green]{check_sym}[/green]  Returned cleaned DataFrame "
                "(no file written — input was a DataFrame and `output` was not set)."
            )
            if backup_path:
                _console.print(f"     Backup: {Path(backup_path).name}\n")
            else:
                _console.print()

        return typed_df

    finally:
        if is_in_memory:
            _cleanup_temp(resolved_path)


def _clean_undo(path: Any, force: bool = False) -> None:
    """Restore a file from its zedda backup (with integrity verification)."""
    from ._errors import ZeddaError
    from ._format import safe_symbol

    zd_mod = sys.modules.get("zedda")
    rich_avail = (
        getattr(zd_mod, "_RICH_AVAILABLE", False) if zd_mod is not None else False
    )
    console_obj = getattr(zd_mod, "_console", None) if zd_mod is not None else None
    check_sym = safe_symbol("✓", "[OK]")

    p = Path(path)
    backup_file: Path | None = None
    expected_hash: str | None = None

    # Step 1: Look for rollback manifest written by executor
    manifest_file = p.parent / f"{p.name}.rollback.json"
    if manifest_file.exists():
        try:
            with open(manifest_file, encoding="utf-8") as mf:
                mdata = json.load(mf)
                expected_hash = mdata.get("post_clean_hash")
                bname = mdata.get("backup_file")
                if bname:
                    cand = p.parent / bname
                    if cand.exists():
                        backup_file = cand
        except Exception:
            pass

    # Step 2: Fallback to legacy backup pointer
    if backup_file is None:
        legacy = p.parent / f"{p.name}.zedda-backup"
        if legacy.exists():
            backup_file = legacy

    # Step 3: Fallback to latest versioned backup matching pattern
    if backup_file is None:
        versioned = sorted(
            p.parent.glob(f"{p.name}.backup_*"),
            key=lambda x: x.stat().st_mtime,
            reverse=True,
        )
        if versioned:
            backup_file = versioned[0]

    if backup_file is None or not backup_file.exists():
        legacy_backup_name = str(path) + ".zedda-backup"
        raise ZeddaError(
            f"No backup found: '{legacy_backup_name}'\n"
            "Tip: zd.clean() creates a backup before modifying files."
        )

    # Hash verification (prevent clobbering post-clean edits or unverified backups)
    if expected_hash is None:
        if not force:
            raise ZeddaError(
                f"Cannot verify integrity: backup '{backup_file.name}' lacks a cryptographic hash.\n"
                "To restore this legacy backup, call clean.undo(..., force=True)."
            )
        import warnings

        warnings.warn(
            f"Restoring backup '{backup_file.name}' without integrity verification.",
            UserWarning,
            stacklevel=2,
        )
    elif p.exists() and not force:
        import hashlib

        current_hash = hashlib.sha256(p.read_bytes()).hexdigest()
        if current_hash != expected_hash:
            raise ZeddaError(
                f"File '{p.name}' has been modified since it was cleaned!\n"
                "To silently overwrite user edits, call clean.undo(..., force=True)."
            )

    shutil.copy2(str(backup_file), str(path))
    # Remove backups & manifest to prevent accidental double-undo
    if backup_file.exists():
        backup_file.unlink()
    if manifest_file.exists():
        manifest_file.unlink()
    legacy = p.parent / f"{p.name}.zedda-backup"
    if legacy.exists():
        legacy.unlink()

    if rich_avail and console_obj is not None:
        console_obj.print(
            f"\n[green]{check_sym}[/green]  Restored [cyan]{Path(path).name}[/cyan] "
            f"from backup.\n"
        )
    else:
        print(f"Restored {path} from backup.")


clean.undo = _clean_undo  # type: ignore[attr-defined]
clean.generate_plan = generate_plan  # type: ignore[attr-defined]
