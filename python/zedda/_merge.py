"""
zedda._merge — dataset merge logic.

FIX Batch 31 / P-M1: Extracted from __init__.py to reduce module size.
Contains the pure merge logic — no Rich console dependency.
The presentation layer (Rich rendering) stays in __init__.py.

Internal — not part of the public API.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any


def compute_overlap_count(dataframes: list, common_cols: list) -> int:
    """Count duplicate rows across all DataFrames (based on common columns).

    FIX P-H7: Replaces the O(N²) pair-wise merge approach with a single
    O(N) pass: concat all DataFrames, then count duplicates.

    Returns the number of duplicate rows found.
    """
    if len(dataframes) < 2 or not common_cols:
        return 0
    import pandas as pd

    combined = pd.concat(dataframes, ignore_index=True)
    # Count duplicates (excluding the first occurrence)
    return int(combined.duplicated(subset=common_cols, keep="first").sum())


def compute_schema_mismatches(
    dataframes: list,
    file_names: list,
) -> list:
    """Check schema consistency across DataFrames.

    Returns a list of dicts, each with:
        file: str — file name with the mismatch
        missing: list of str — columns missing vs the reference (file 0)
        extra: list of str — extra columns vs the reference
    """
    if len(dataframes) < 2:
        return []

    ref_cols = set(dataframes[0].columns)
    mismatches = []
    for i, df in enumerate(dataframes[1:], 1):
        this_cols = set(df.columns)
        missing = sorted(ref_cols - this_cols)
        extra = sorted(this_cols - ref_cols)
        if missing or extra:
            mismatches.append(
                {
                    "file": file_names[i],
                    "missing": missing,
                    "extra": extra,
                }
            )
    return mismatches


def combine_dataframes(
    dataframes: list,
    common_cols: list,
    file_names: list,
) -> Any:
    """Combine DataFrames with dedup and source tracking.

    FIX P-H8: Dedup uses common_cols as subset (not ALL columns).
    Adds a 'zedda_source_file' column for tracking provenance.

    Returns the combined DataFrame.
    """
    import pandas as pd

    # Add source tracking column
    for df, name in zip(dataframes, file_names, strict=False):
        df["zedda_source_file"] = name

    combined = pd.concat(dataframes, ignore_index=True)

    # Dedup on common columns (not ALL columns — FIX P-H8)
    if common_cols:
        before = len(combined)
        combined = combined.drop_duplicates(subset=common_cols, keep="first")
        deduped = before - len(combined)
    else:
        deduped = 0

    return combined, deduped


def merge(
    paths: list,
    output: str | None = "combined.csv",
    sample_size: int | None = None,
    policy: str = "union",
    dedup: bool = True,
    strict: bool = False,
    track_source: bool = False,
) -> Any:
    """
    Concatenate and deduplicate multiple CSV/Parquet files with schema checks.

    **Important — this is concatenation (row-stacking), not a relational join.**
    ``zd.merge()`` stacks rows from multiple sources that share the same schema,
    removes cross-source duplicates, and writes a unified output file. It does
    **not** support join keys (``on=``), join directions (``how=``), or any
    other pandas-style ``DataFrame.merge()`` arguments. Passing those keyword
    arguments will raise ``TypeError``.

    If you need a key-based join (e.g. ``on="customer_id", how="left"``), use
    ``pandas.merge()`` directly.

    Performs schema validation, duplicate detection, distribution
    shift analysis, and adds a ``_source`` tracking column.

    Duplicate detection uses one global pass over the common columns. Exact
    per-file overlap reporting can still be quadratic when the same row occurs
    in many files; this is intentional to preserve the diagnostic output.

    Args:
        paths (list): List of file paths or DataFrames to concatenate.
        output (str): Output file path (default: ``"combined.csv"``).
        sample_size (int, optional): Max rows to sample per file.
        policy (str, optional): Schema reconciliation policy —
            ``"union"`` (keep all columns, fill missing with NaN),
            ``"intersection"`` (keep only columns present in every file),
            or ``"strict"`` (fail on any schema mismatch).
        dedup (bool, optional): Whether to remove duplicate rows across sources.
        strict (bool, optional): If True, fails on schema mismatches or
            unreadable inputs.

    Returns:
        pandas.DataFrame: The concatenated and (optionally) deduplicated DataFrame.

    Example::

        import zedda as zd
        # Stack three monthly exports and deduplicate
        zd.merge(["jan.csv", "feb.csv", "mar.csv"], output="combined.csv")

        # NOT supported — use pandas.merge() for key-based joins:
        # zd.merge(df1, df2, on="id")  # raises TypeError
    """

    from ._errors import ZeddaError

    if not isinstance(output, str):
        import pandas as pd

        if isinstance(output, pd.DataFrame):
            raise TypeError(
                "merge() takes a single list of files/dataframes. "
                "Did you mean: zd.merge([df1, df2])?"
            )

    if not isinstance(paths, (list, tuple)) or len(paths) < 2:
        raise ZeddaError("merge() requires a list of at least 2 file paths.")

    if policy not in ("union", "intersection", "strict"):
        raise ZeddaError(
            f"Invalid merge policy: '{policy}'. Expected 'union', 'intersection', or 'strict'."
        )

    from ._engine import scan
    from ._format import safe_symbol
    import time

    try:
        import pandas as pd
    except ImportError as e:
        raise ZeddaError(
            "pandas is required for merge(). Run: pip install pandas"
        ) from e

    from ._format import rich_escape

    try:
        from rich.console import Console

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

    from . import __version__

    n_files = len(paths)

    # ── Header ──────────────────────────────────────────────────
    _console.print(
        f"\n[bold blue]zedda[/bold blue] [dim]v{__version__}[/dim]  ·  "
        f"[bold]merge mode[/bold]  ·  [dim]{n_files} files[/dim]\n"
    )

    check_sym = safe_symbol("✓", "[OK]")
    crit_sym = safe_symbol("✗", "[X]")
    warn_sym = safe_symbol("⚠", "[!]")

    # ── Profile each file ───────────────────────────────────────
    profiles = []
    dataframes = []
    file_names: list[str] = []

    def _raw_label(fp: Any, idx: int) -> str:
        return Path(fp).name if isinstance(fp, (str, Path)) else f"df_{idx}"

    # Precompute collision-aware display names for path inputs sharing a basename
    base_counts: dict[str, int] = {}
    for idx, fp in enumerate(paths):
        lbl = _raw_label(fp, idx)
        base_counts[lbl] = base_counts.get(lbl, 0) + 1

    def _display_label(fp: Any, idx: int) -> str:
        lbl = _raw_label(fp, idx)
        if isinstance(fp, (str, Path)) and base_counts.get(lbl, 0) > 1:
            p_obj = Path(fp)
            parent = p_obj.parent.name
            candidate = f"{parent}/{p_obj.name}" if parent else str(p_obj)
            # Fall back to full path if parent/name also collides
            same_cand = sum(
                1
                for other in paths
                if isinstance(other, (str, Path))
                and (
                    f"{Path(other).parent.name}/{Path(other).name}"
                    if Path(other).parent.name
                    else str(other)
                )
                == candidate
            )
            return str(p_obj) if same_cand > 1 else candidate
        return lbl

    for src_idx, file_path in enumerate(paths):
        name = _display_label(file_path, len(file_names))
        try:
            try:
                p = scan(file_path, sample_size=sample_size)
            except Exception as e:
                if strict:
                    raise ZeddaError(f"Failed to scan input '{name}': {e}") from e
                _console.print(
                    f"  [red]{crit_sym}[/red] {rich_escape(name)}  [dim]skipped: {rich_escape(e)}[/dim]"
                )
                continue

            from ._resolve import load_dataframe

            df = load_dataframe(file_path)
            profiles.append(p)
            file_names.append(name)
            dataframes.append(df)

            _console.print(
                f"  [green]{check_sym}[/green] {rich_escape(name)}  "
                f"[dim]{p.num_rows:,} rows · {p.num_cols} cols · "
                f"{p.overall_null_pct:.1f}% nulls[/dim]"
            )
        except ZeddaError:
            if strict:
                raise
            continue
        except Exception as e:
            if strict:
                name = (
                    Path(file_path).name
                    if isinstance(file_path, (str, Path))
                    else "<DataFrame>"
                )
                raise ZeddaError(f"Failed to load input '{name}': {e}") from e
            continue

    _console.print()

    if not dataframes:
        raise ZeddaError("All input files failed to load during merge().")

    # ── Schema Check ────────────────────────────────────────────
    _console.print("[bold]Schema Check[/bold]")
    ref_cols = set(dataframes[0].columns)
    ref_n = len(ref_cols)
    schema_ok = True

    for i, df in enumerate(dataframes[1:], 1):
        this_cols = set(df.columns)
        if this_cols != ref_cols:
            missing = ref_cols - this_cols
            extra = this_cols - ref_cols
            schema_ok = False
            if missing:
                _console.print(
                    f"  [red]{crit_sym}[/red]  {rich_escape(file_names[i])}: missing columns "
                    f"[red]{rich_escape(', '.join(sorted(map(str, missing))))}[/red]"
                )
            if extra:
                _console.print(
                    f"  [yellow]{warn_sym}[/yellow]  {rich_escape(file_names[i])}: extra columns "
                    f"[yellow]{rich_escape(', '.join(sorted(map(str, extra))))}[/yellow]"
                )
        # FIX BUG-25: In strict mode, also compare dtypes between DataFrames.
        elif policy == "strict" or strict:
            ref_dtypes = {col: str(dataframes[0][col].dtype) for col in ref_cols}
            this_dtypes = {col: str(df[col].dtype) for col in this_cols}
            dtype_mismatches = {
                col for col in ref_cols if ref_dtypes.get(col) != this_dtypes.get(col)
            }
            if dtype_mismatches:
                schema_ok = False
                _console.print(
                    f"  [yellow]{warn_sym}[/yellow]  {rich_escape(file_names[i])}: dtype mismatches in "
                    f"[yellow]{rich_escape(', '.join(sorted(map(str, dtype_mismatches))))}[/yellow]"
                )

    if not schema_ok and (policy == "strict" or strict):
        raise ZeddaError(
            "Schema mismatch across merged inputs in strict mode. "
            "Use policy='union' or policy='intersection' to reconcile."
        )

    if schema_ok:
        _console.print(
            f"  [green]{check_sym}[/green]  {ref_n}/{ref_n} columns match "
            f"across all {n_files} files"
        )
    _console.print()

    # ── Overlap / Duplicate Check ───────────────────────────────
    _console.print("[bold]Overlap Check[/bold]")
    total_dupes_removed = 0
    common_cols = list(ref_cols.intersection(*[set(df.columns) for df in dataframes]))

    if common_cols and len(dataframes) >= 2:
        unified_dfs = []
        for i, df in enumerate(dataframes):
            try:
                sub = df[common_cols].drop_duplicates()
                # Track exact dataset index rather than display name so
                # equal labels never collide during overlap attribution.
                sub = sub.assign(_zedda_file_idx=i)
                unified_dfs.append(sub)
            except Exception as e:
                _console.print(
                    f"     [dim]Merge subset failed for {file_names[i]}: {e}[/dim]"
                )

        if unified_dfs:
            import pandas as pd

            unified = pd.concat(unified_dfs, ignore_index=True)
            # Find rows that appear in more than one file
            dupes = unified[unified.duplicated(subset=common_cols, keep=False)]

            if not dupes.empty:
                from collections import defaultdict

                overlap_counts: dict[tuple[int, int], int] = defaultdict(int)

                # Group by the common columns and get the list of dataset indices
                grouped = dupes.groupby(common_cols, dropna=False)[
                    "_zedda_file_idx"
                ].apply(list)

                for idx_list in grouped:
                    sorted_idxs = sorted(set(idx_list))
                    for a in range(len(sorted_idxs)):
                        for b in range(a + 1, len(sorted_idxs)):
                            overlap_counts[(sorted_idxs[a], sorted_idxs[b])] += 1

                unique_dup_extra = sum(
                    max(0, len(set(idx_list)) - 1) for idx_list in grouped
                )

                # Print in the original i < j order
                for i in range(len(file_names)):
                    for j in range(i + 1, len(file_names)):
                        count = overlap_counts.get((i, j), 0)
                        if count > 0:
                            f1, f2 = (
                                rich_escape(file_names[i]),
                                rich_escape(file_names[j]),
                            )
                            _console.print(
                                f"  [yellow]{warn_sym}[/yellow]  {count} duplicate rows found "
                                f"between {f1} and {f2}"
                            )
                            if dedup and all(
                                set(df.columns) == ref_cols for df in dataframes[1:]
                            ):
                                _console.print(
                                    f"     [dim]Keeping first occurrence, removing from "
                                    f"{f2}.[/dim]"
                                )
                            elif dedup:
                                _console.print(
                                    "     [dim]Note: full-row dedup applies across all union columns.[/dim]"
                                )
                            else:
                                _console.print(
                                    "     [dim]Keeping all occurrences (dedup=False).[/dim]"
                                )
                total_dupes_removed += unique_dup_extra

    if total_dupes_removed == 0:
        _console.print(f"  [green]{check_sym}[/green]  No duplicate rows found")
    _console.print()

    # ── Distribution Check ──────────────────────────────────────
    _console.print("[bold]Distribution Check[/bold]")
    has_shift = False
    if profiles:
        ref_profile = profiles[0]
        for col in ref_profile.columns:
            if col.type_str not in ("int", "float"):
                continue
            if (col.type_str == "int" and (col.unique_pct or 0.0) > 95) or (
                col.unique_approx is not None and col.unique_approx <= 2
            ):
                continue
            for i, other_p in enumerate(profiles[1:], 1):
                other_col = next(
                    (c for c in other_p.columns if c.name == col.name), None
                )
                if other_col is None or other_col.type_str not in ("int", "float"):
                    continue
                if col.mean is not None and other_col.mean is not None:
                    if abs(col.mean) > 1e-10:
                        shift_pct = (other_col.mean - col.mean) / abs(col.mean) * 100
                        if abs(shift_pct) > 15:
                            has_shift = True
                            _console.print(
                                f"  [yellow]{warn_sym}[/yellow]  '{rich_escape(col.name)}' — "
                                f"{rich_escape(file_names[i])} is {shift_pct:+.0f}% "
                                f"{'above' if shift_pct > 0 else 'below'} "
                                f"{rich_escape(file_names[0])} mean, worth investigating"
                            )
                    elif abs(other_col.mean - col.mean) > 1e-10:
                        std_scale = float(
                            getattr(col, "std", None)
                            or getattr(col, "stddev", None)
                            or 0.0
                        )
                        z_shift = (
                            abs(other_col.mean - col.mean) / std_scale
                            if std_scale > 1e-10
                            else float("inf")
                        )
                        if z_shift > 0.25:
                            has_shift = True
                            _console.print(
                                f"  [yellow]{warn_sym}[/yellow]  '{rich_escape(col.name)}' — "
                                f"{rich_escape(file_names[i])} shifted from {col.mean:.4g} to "
                                f"{other_col.mean:.4g}, worth investigating"
                            )

    if not has_shift:
        _console.print(
            f"  [green]{check_sym}[/green]  No significant distribution shifts"
        )
    _console.print()

    # ── Merging ─────────────────────────────────────────────────
    _console.print("[bold]Merging[/bold]")
    t0 = time.perf_counter()

    if policy == "intersection" and not common_cols:
        raise ZeddaError(
            "No common columns found across inputs for policy='intersection'."
        )

    # Apply schema policy
    has_file_inputs = any(isinstance(p, (str, Path)) for p in paths)
    should_track_provenance = track_source or has_file_inputs

    prepared_dfs = []
    for i, df in enumerate(dataframes):
        cur = df[common_cols].copy() if policy == "intersection" else df.copy()
        if track_source:
            cur["_source"] = file_names[i]
        if should_track_provenance:
            cur["zedda_source_file"] = file_names[i]
        prepared_dfs.append(cur)

    combined = pd.concat(prepared_dfs, ignore_index=True)

    if dedup:
        cols_for_dedup = [
            c for c in combined.columns if c not in ("_source", "zedda_source_file")
        ]
        before_dedup = len(combined)
        combined = combined.drop_duplicates(subset=cols_for_dedup, keep="first")
        actual_dupes = before_dedup - len(combined)
    else:
        actual_dupes = 0

    elapsed_ms = (time.perf_counter() - t0) * 1000

    _console.print(
        f"  [green]{check_sym}[/green]  {len(combined):,} rows combined"
        + (f" ({actual_dupes} duplicates removed)" if actual_dupes > 0 else "")
    )
    if track_source:
        _console.print(f"  [green]{check_sym}[/green]  Source column added: '_source'")
    _console.print()

    # ── Save output ─────────────────────────────────────────────
    if output:
        from ._resolve import save_dataframe

        save_dataframe(combined, output)

        _console.print("[bold]Output[/bold]")
        _console.print(
            f"  [green]{check_sym}[/green]  {Path(output).name} saved · "
            f"{len(combined):,} rows · {len(combined.columns)} cols · "
            f"{elapsed_ms:.0f} ms"
        )
        _console.print(
            f'\n  [dim]Run zd.profile("{Path(output).name}") '
            f"to profile the merged dataset.[/dim]\n"
        )

    return combined
