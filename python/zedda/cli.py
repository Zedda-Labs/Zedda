"""
zedda CLI — EDA in one command
=================================

Usage::

    zedda run data.csv
    zedda run data.csv --ai
    zedda compare old.csv new.csv
    zedda info data.csv
"""

import os
import sys
from pathlib import Path
from typing import Optional

if sys.platform == "win32" and hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        # Best-effort attempt to set UTF-8 encoding on Windows standard output; ignore if unsupported.
        pass

import typer
from rich.console import Console
from rich.panel import Panel

from ._format import rich_escape

# SEC-P07: removed sys.path.insert to prevent shadowing stdlib modules in production

app = typer.Typer(
    name="zedda",
    help="⚡ EDA in one command — blazing fast, C++ powered",
    add_completion=False,
    rich_markup_mode="rich",
)
console = Console()


@app.callback(invoke_without_command=True)
def main_callback(ctx: typer.Context):
    """
    zedda CLI — EDA in one command
    """
    if ctx.invoked_subcommand is None:
        import zedda

        banner = r"""
███████╗███████╗██████╗ ██████╗  █████╗
╚══███╔╝██╔════╝██╔══██╗██╔══██╗██╔══██╗
  ███╔╝ █████╗  ██║  ██║██║  ██║███████║
 ███╔╝  ██╔══╝  ██║  ██║██║  ██║██╔══██║
███████╗███████╗██████╔╝██████╔╝██║  ██║
╚══════╝╚══════╝╚═════╝ ╚═════╝ ╚═╝  ╚═╝
"""
        import sys

        if sys.platform == "win32":
            try:
                sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
            except Exception:
                pass
        console.print(f"[bold #E79C65]{banner}[/bold #E79C65]")
        console.print(
            f"        Version       : [#E79C65]v{zedda.__version__}[/#E79C65]\n"
        )
        console.print(
            "    Type [#E79C65]zedda --help[/#E79C65] to see available commands.\n"
        )
        raise typer.Exit()


# ─────────────────────────────────────────────────────────────────
#  run — main command
#
#  zedda run data.csv
#  zedda run data.csv --ai
#  zedda run data.csv --cols age,salary
# ─────────────────────────────────────────────────────────────────
@app.command()
def run(
    path: str = typer.Argument(..., help="Path to CSV, Parquet, or Arrow file"),
    ai: bool = typer.Option(
        False, "--ai", help="Add AI-generated insights (requires ZEDDA_AI_KEY)"
    ),
    cols: str | None = typer.Option(
        None, "--cols", help="Comma-separated columns to profile"
    ),
    out: str | None = typer.Option(None, "--out", help="Save report to HTML file"),
):
    """
    [bold green]Profile a data file[/bold green] and show EDA report.

    Examples::

        zedda run titanic.csv
        zedda run sales.parquet --ai
        zedda run data.csv --out report.html
    """
    # Validate file exists
    if not Path(path).exists():
        console.print(f"[red]Error:[/red] File not found: {rich_escape(path)}")
        raise typer.Exit(1)

    # Import here so CLI starts fast even if core is loading
    try:
        import zedda as zd
    except ImportError as e:
        console.print("[red]Error:[/red] zedda not installed correctly.")
        console.print("Run: [cyan]pip install zedda[/cyan]")
        raise typer.Exit(1) from e

    # Run profile
    try:
        if cols is not None and cols.strip():
            import dataclasses
            from zedda._models import Metric
            from zedda._profile_print import _print_report

            requested_cols = [c.strip() for c in cols.split(",") if c.strip()]
            requested_set = set(requested_cols)
            full_result = zd.scan(path)
            existing_names = {c.name for c in full_result.columns}
            missing_cols = [c for c in requested_cols if c not in existing_names]
            if missing_cols:
                console.print(
                    f"[yellow]Warning:[/yellow] Column(s) not found: "
                    f"{rich_escape(', '.join(missing_cols))}"
                )
            filtered_cols = [c for c in full_result.columns if c.name in requested_set]
            if not filtered_cols:
                console.print(
                    "[red]Error:[/red] None of the specified columns exist in the dataset."
                )
                raise typer.Exit(1)

            filtered_corrs = [
                cr
                for cr in full_result.correlations
                if cr.col_a in requested_set and cr.col_b in requested_set
            ]
            overall_metrics = dict(full_result.overall_metrics)
            total_cells = full_result.num_rows * len(filtered_cols)
            null_cells = sum(c.null_count for c in filtered_cols)
            if "null_pct" in overall_metrics:
                old_metric = overall_metrics["null_pct"]
                overall_metrics["null_pct"] = Metric(
                    value=(null_cells / total_cells * 100.0)
                    if total_cells > 0
                    else 0.0,
                    status=old_metric.status,
                    coverage=old_metric.coverage,
                    method=old_metric.method,
                )
            result = dataclasses.replace(
                full_result,
                columns=filtered_cols,
                num_cols=len(filtered_cols),
                overall_metrics=overall_metrics,
                correlations_val=filtered_corrs,
            )
            _print_report(result)
        else:
            result = zd.profile(path)
    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error:[/red] {rich_escape(e)}")
        raise typer.Exit(1) from e

    # AI insights
    if ai:
        _add_ai_insights(result)

    # Save HTML report
    if out:
        if not _save_html(result, out):
            raise typer.Exit(1)
        file_uri = Path(out).resolve().as_uri()
        console.print(
            f"\n[green]Report saved:[/green] [link={file_uri}]{rich_escape(out)}[/link] (Ctrl/Cmd + Click to open)"
        )


# ─────────────────────────────────────────────────────────────────
#  compare — diff two datasets
#
#  zedda compare train.csv test.csv
# ─────────────────────────────────────────────────────────────────
@app.command()
def compare(
    path_a: str = typer.Argument(..., help="First file"),
    path_b: str = typer.Argument(..., help="Second file"),
):
    """
    [bold green]Compare two datasets[/bold green] side by side.

    Shows schema diffs, null rate changes, and distribution shifts.

    Example::

        zedda compare train.csv test.csv
    """
    for p in [path_a, path_b]:
        if not Path(p).exists():
            console.print(f"[red]Error:[/red] File not found: {rich_escape(p)}")
            raise typer.Exit(1)

    import zedda as zd

    try:
        zd.compare(path_a, path_b)
    except Exception as e:
        console.print(f"[red]Error:[/red] {rich_escape(e)}")
        raise typer.Exit(1) from e


# ─────────────────────────────────────────────────────────────────
#  info — quick one-liner dataset info (no full EDA)
#
#  zedda info data.csv
# ─────────────────────────────────────────────────────────────────
@app.command()
def info(
    path: str = typer.Argument(..., help="Path to data file"),
):
    """
    [bold green]Quick info[/bold green] about a file — rows, cols, size.

    Faster than [cyan]run[/cyan] — no full stats computed.

    Example::

        zedda info data.csv
    """
    if not Path(path).exists():
        console.print(f"[red]Error:[/red] File not found: {rich_escape(path)}")
        raise typer.Exit(1)

    p = Path(path)
    size_mb = p.stat().st_size / (1024 * 1024)

    console.print(
        Panel(
            f"[bold]File:[/bold]  {rich_escape(p.name)}\n"
            f"[bold]Size:[/bold]  {size_mb:.2f} MB\n"
            f"[bold]Path:[/bold]  {rich_escape(p.resolve())}",
            title="[bold blue]File Info[/bold blue]",
            border_style="blue",
        )
    )

    # Quick row count — dispatch by format instead of counting '\n' bytes in binary files
    console.print("[dim]Counting rows...[/dim]", end="\r")
    try:
        ext = p.suffix.lower()
        rows: int | None = None
        if ext in (".parquet", ".pq"):
            try:
                import pyarrow.parquet as pq

                rows = pq.ParquetFile(path).metadata.num_rows
            except ImportError as exc:
                console.print(
                    "[red]Row count requires pyarrow for Parquet files (pip install zedda[parquet]).[/red]"
                )
                raise typer.Exit(1) from exc
        elif ext in (".arrow", ".ipc"):
            try:
                import pyarrow as pa
                import pyarrow.ipc as ipc

                with pa.OSFile(path, "rb") as f:
                    reader = ipc.open_file(f)
                    rows = (
                        sum(
                            reader.get_batch(i).num_rows
                            for i in range(reader.num_record_batches)
                        )
                        if reader.num_record_batches == 0
                        else None
                    )
                if rows is None:
                    try:
                        import pyarrow.dataset as ds

                        rows = ds.dataset(path, format="ipc").count_rows()
                    except Exception:
                        import pyarrow.feather as feather

                        rows = feather.read_table(path, columns=[]).num_rows
            except ImportError as exc:
                console.print(
                    "[red]Row count requires pyarrow for Arrow IPC files (pip install zedda[parquet]).[/red]"
                )
                raise typer.Exit(1) from exc
        elif ext == ".feather":
            try:
                import pyarrow.feather as feather

                rows = feather.read_table(path, columns=[]).num_rows
            except ImportError as exc:
                console.print(
                    "[red]Row count requires pyarrow for Feather files (pip install zedda[parquet]).[/red]"
                )
                raise typer.Exit(1) from exc
        else:
            from zedda._scan import count_lines

            line_count = count_lines(path)
            if line_count is not None:
                rows = max(0, line_count - 1)  # subtract header

        if rows is not None:
            console.print(f"[bold]Rows:[/bold]  [green]{rows:,}[/green]          ")
    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[dim]Row count failed: {rich_escape(e)}[/dim]")


# ─────────────────────────────────────────────────────────────────
#  version
# ─────────────────────────────────────────────────────────────────
@app.command()
def version():
    """Show zedda version."""
    import zedda

    console.print(f"zedda [bold cyan]{zedda.__version__}[/bold cyan]")


# ─────────────────────────────────────────────────────────────────
#  scan — fast dataset scan
# ─────────────────────────────────────────────────────────────────
@app.command()
def scan(
    path: str = typer.Argument(..., help="Path to CSV or Parquet file"),
    as_json: bool = typer.Option(
        False, "--json", "-j", help="Output metadata as raw JSON"
    ),
):
    """
    [bold green]Fast dataset scan[/bold green].
    """
    if not Path(path).exists():
        console.print(f"[red]Error:[/red] File not found: {path}")
        raise typer.Exit(1)

    import zedda as zd

    try:
        res = zd.scan(path)
        if as_json:
            print(res.to_json(indent=2))
        else:
            # FIX BUG-29: Provide default terminal output when --json is not set.
            console.print(
                f"\n[bold blue]zedda scan[/bold blue]  ·  {rich_escape(Path(path).name)}\n"
            )
            console.print(f"  [bold]Rows:[/bold]    {getattr(res, 'num_rows', '?'):,}")
            console.print(f"  [bold]Columns:[/bold] {getattr(res, 'num_cols', '?'):,}")
            scan_ms = getattr(res, "scan_time_ms", None)
            if scan_ms is not None:
                console.print(f"  [bold]Time:[/bold]    {scan_ms:.0f} ms")
            cols = getattr(res, "columns", [])
            if cols:
                console.print("\n  [bold]Column Summary:[/bold]")
                for c in cols:
                    type_str = getattr(c, "type_str", "?")
                    null_pct = getattr(c, "null_pct", 0.0)
                    console.print(
                        f"    {rich_escape(c.name):30s}  {rich_escape(type_str):8s}  null={null_pct:.1f}%"
                    )
            console.print()
    except Exception as e:
        console.print(f"[red]Error:[/red] {rich_escape(e)}")
        raise typer.Exit(1) from e


# ─────────────────────────────────────────────────────────────────
#  profile — generate EDA report
# ─────────────────────────────────────────────────────────────────
@app.command()
def profile(
    path: str = typer.Argument(..., help="Path to CSV or Parquet file"),
):
    """
    [bold green]Generate EDA report[/bold green].
    """
    if not Path(path).exists():
        console.print(f"[red]Error:[/red] File not found: {path}")
        raise typer.Exit(1)

    import zedda as zd

    try:
        zd.profile(path)
    except Exception as e:
        console.print(f"[red]Error:[/red] {e}")
        raise typer.Exit(1) from e


# ─────────────────────────────────────────────────────────────────
#  fix — generate fix suggestions
# ─────────────────────────────────────────────────────────────────
@app.command()
def fix(
    path: str = typer.Argument(..., help="Path to CSV or Parquet file"),
):
    """
    [bold green]Generate fix suggestions[/bold green].
    """
    if not Path(path).exists():
        console.print(f"[red]Error:[/red] File not found: {path}")
        raise typer.Exit(1)

    import zedda as zd

    try:
        zd.fix(path)
    except Exception as e:
        console.print(f"[red]Error:[/red] {e}")
        raise typer.Exit(1) from e


# ─────────────────────────────────────────────────────────────────
#  ml-ready — check ML readiness
# ─────────────────────────────────────────────────────────────────
@app.command(name="ml-ready")
def ml_ready(
    path: str = typer.Argument(..., help="Path to CSV or Parquet file"),
):
    """
    [bold green]Check ML readiness[/bold green].
    """
    if not Path(path).exists():
        console.print(f"[red]Error:[/red] File not found: {path}")
        raise typer.Exit(1)

    import zedda as zd

    try:
        zd.ml_ready(path)
    except Exception as e:
        console.print(f"[red]Error:[/red] {e}")
        raise typer.Exit(1) from e


# ─────────────────────────────────────────────────────────────────
#  report — export HTML report
# ─────────────────────────────────────────────────────────────────
@app.command()
def report(
    path: str = typer.Argument(..., help="Path to CSV or Parquet file"),
    output: str = typer.Option(
        "report.html", "-o", "--output", help="Output HTML file path"
    ),
):
    """
    [bold green]Export HTML report[/bold green].
    """
    if not Path(path).exists():
        console.print(f"[red]Error:[/red] File not found: {path}")
        raise typer.Exit(1)

    import zedda as zd

    try:
        zd.report(path, output=output)
    except Exception as e:
        console.print(f"[red]Error:[/red] {e}")
        raise typer.Exit(1) from e


# ─────────────────────────────────────────────────────────────────
#  clean — auto-fix dataset
#
#  zedda clean data.csv -o clean_data.csv
# ─────────────────────────────────────────────────────────────────
@app.command()
def clean(
    path: str = typer.Argument(..., help="Path to CSV or Parquet file"),
    output: str | None = typer.Option(
        None, "-o", "--output", help="Output file path (default: overwrites original)"
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Preview cleaning plan without modifying files"
    ),
):
    """
    [bold green]Auto-clean a dataset[/bold green] with backup and audit trail.

    Detects and fixes nulls, ID columns, high-cardinality strings, and outliers.

    Example::

        zedda clean titanic.csv -o titanic_clean.csv
    """
    if not Path(path).exists():
        console.print(f"[red]Error:[/red] File not found: {rich_escape(path)}")
        raise typer.Exit(1)

    import zedda as zd

    try:
        if dry_run:
            zd.clean(path, output=output, dry_run=True)
        else:
            zd.clean(path, output=output, dry_run=False, approved=True)
    except Exception as e:
        console.print(f"[red]Error:[/red] {rich_escape(e)}")
        raise typer.Exit(1) from e


# ─────────────────────────────────────────────────────────────────
#  merge — merge multiple files
#
#  zedda merge jan.csv feb.csv mar.csv -o combined.csv
# ─────────────────────────────────────────────────────────────────
@app.command()
def merge(
    paths: list[str] = typer.Argument(..., help="Files to merge (at least 2)"),
    output: str = typer.Option(
        "combined.csv", "-o", "--output", help="Output file path"
    ),
):
    """
    [bold green]Merge multiple files[/bold green] with schema check and dedup.

    Validates schemas, detects duplicates, checks distribution shifts,
    and adds a source tracking column.

    Example::

        zedda merge jan.csv feb.csv mar.csv -o combined.csv
    """
    for p in paths:
        if not Path(p).exists():
            console.print(f"[red]Error:[/red] File not found: {p}")
            raise typer.Exit(1)

    import zedda as zd

    try:
        zd.merge(paths, output=output)
    except Exception as e:
        console.print(f"[red]Error:[/red] {e}")
        raise typer.Exit(1) from e


# ─────────────────────────────────────────────────────────────────
#  warnings — show smart warnings
#
#  zedda warnings data.csv
# ─────────────────────────────────────────────────────────────────
@app.command()
def warnings(
    path: str = typer.Argument(..., help="Path to data file"),
):
    """
    [bold green]Show smart warnings[/bold green] for a dataset.

    Lists missing values, high cardinality, skewness, and outliers.
    """
    if not Path(path).exists():
        console.print(f"[red]Error:[/red] File not found: {path}")
        raise typer.Exit(1)

    import zedda as zd

    try:
        zd.warnings(path)
    except Exception as e:
        console.print(f"[red]Error:[/red] {e}")
        raise typer.Exit(1) from e


# ─────────────────────────────────────────────────────────────────
#  ask — natural language query
#
#  zedda ask data.csv "what is the mean of age?"
# ─────────────────────────────────────────────────────────────────
@app.command()
def ask(
    path: str = typer.Argument(..., help="Path to data file"),
    question: str = typer.Argument(..., help="Your question in plain English"),
):
    """
    [bold green]Ask questions[/bold green] about your dataset in plain English.
    """
    if not Path(path).exists():
        console.print(f"[red]Error:[/red] File not found: {path}")
        raise typer.Exit(1)

    import zedda as zd

    try:
        zd.ask(path, question)
    except Exception as e:
        console.print(f"[red]Error:[/red] {e}")
        raise typer.Exit(1) from e


# ─────────────────────────────────────────────────────────────────
#  validate — declarative data contract validation (CI/CD)
#
#  zedda validate data.csv --rules contract.json
# ─────────────────────────────────────────────────────────────────
@app.command()
def validate(
    path: str = typer.Argument(..., help="Path to data file"),
    rules: str = typer.Option(
        ...,
        "--rules",
        "-r",
        help="Path to JSON or YAML data contract rules file",
    ),
    fail_on_error: bool = typer.Option(
        True,
        "--fail/--no-fail",
        help="Exit with non-zero status code if rules fail",
    ),
):
    """
    [bold green]Validate data contract[/bold green] rules for CI/CD and data pipelines.
    """
    if not Path(path).exists():
        console.print(f"[red]Error:[/red] File not found: {path}")
        raise typer.Exit(1)

    rules_path = Path(rules)
    if not rules_path.exists():
        console.print(f"[red]Error:[/red] Rules file not found: {rules}")
        raise typer.Exit(1)

    import json
    import zedda as zd

    try:
        if rules_path.suffix.lower() in (".yaml", ".yml"):
            try:
                import yaml

                with open(rules_path, encoding="utf-8") as f:
                    rules_dict = yaml.safe_load(f)
            except ImportError:
                console.print(
                    "[red]PyYAML is required for YAML rule files. Run: pip install pyyaml[/red]"
                )
                raise typer.Exit(1)
        else:
            with open(rules_path, encoding="utf-8") as f:
                rules_dict = json.load(f)
    except Exception as e:
        console.print(f"[red]Error reading rules file:[/red] {e}")
        raise typer.Exit(1) from e

    try:
        report = zd.validate(path, rules=rules_dict)
        print(repr(report))
        if fail_on_error and not report.passed:
            raise typer.Exit(1)
    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error during validation:[/red] {e}")
        raise typer.Exit(1) from e


# ─────────────────────────────────────────────────────────────────
#  Internal helpers
# ─────────────────────────────────────────────────────────────────
def _add_ai_insights(result) -> None:
    """Call LLM API for dataset insights."""
    api_key = os.environ.get("ZEDDA_AI_KEY") or os.environ.get("GROQ_API_KEY", "")
    if not api_key:
        console.print(
            "\n[yellow]Tip:[/yellow] Set ZEDDA_AI_KEY or GROQ_API_KEY for AI insights."
        )
        return

    try:
        from zedda.ai_insights import get_insights

        insights = get_insights(result)
        console.print(
            Panel(
                rich_escape(insights),
                title="[bold magenta]AI Insights[/bold magenta]",
                border_style="magenta",
            )
        )
    except Exception as e:
        from zedda._format import redact_secrets

        # SEC-P04: Redact API key & token patterns to prevent leaking secrets in terminal output
        error_msg = rich_escape(redact_secrets(str(e)))
        console.print(f"[yellow]AI insights unavailable:[/yellow] {error_msg}")


def _save_html(result, out_path: str) -> bool:
    """Save HTML report to file atomically. Returns True on success."""
    try:
        from zedda._format import atomic_write_text
        from zedda.report import render_html

        # Phase 4: Validate output directory exists
        out_dir = Path(out_path).parent
        if not out_dir.exists():
            console.print(
                f"[red]Error:[/red] Output directory does not exist: {rich_escape(out_dir)}"
            )
            return False

        html = render_html(result)
        atomic_write_text(out_path, html)
        return True
    except Exception as e:
        console.print(f"[yellow]HTML export unavailable:[/yellow] {rich_escape(e)}")
        return False


# ─────────────────────────────────────────────────────────────────
#  Entry point
# ─────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    app()
