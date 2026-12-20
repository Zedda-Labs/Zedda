"""
zedda._resolve — input resolution helpers.

FIX Batch 7: Extracted from __init__.py to reduce module size and
isolate the DataFrame→temp-file path resolution logic.
Internal — not part of the public API.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Any


from ._errors import ZeddaError


def require_pyarrow() -> None:
    try:
        import pyarrow  # noqa: F401
        import pyarrow.parquet  # noqa: F401
    except ImportError as e:
        raise ZeddaError(
            "Parquet/Arrow support requires pyarrow, which is not "
            "installed. Install it with: pip install zedda[parquet]\n"
            "CSV support works without this extra."
        ) from e


def write_temp_arrow(df) -> str:
    """Write a pandas DataFrame to a temporary Parquet file."""
    require_pyarrow()
    import pyarrow as pa
    import pyarrow.parquet as pq

    tmp = tempfile.NamedTemporaryFile(suffix=".parquet", delete=False)
    tmp.close()
    table = pa.Table.from_pandas(df, preserve_index=False)
    pq.write_table(table, tmp.name)
    return tmp.name


def write_temp_arrow_polars(df) -> str:
    """Write a polars DataFrame to a temporary Parquet file."""
    tmp = tempfile.NamedTemporaryFile(suffix=".parquet", delete=False)
    tmp.close()
    df.write_parquet(tmp.name)
    return tmp.name


def resolve_input(data: Any) -> tuple[str, bool]:
    """Resolve input to (file_path_str, is_temp_file) tuple.

    Accepts str/Path (passed through) or pandas/polars DataFrame
    (written to a temp Arrow IPC file).
    """
    if isinstance(data, (str, Path)):
        return str(data), False
    try:
        import pandas as pd
    except ImportError:
        pd = None

    if (pd is not None and isinstance(data, pd.DataFrame)) or (
        type(data).__name__ in ("DataFrame", "SilentDataFrame")
        and "pandas" in getattr(type(data), "__module__", "")
    ):
        try:
            return write_temp_arrow(data), True
        except Exception as e:
            raise ZeddaError(f"Failed to process pandas DataFrame: {e}") from e

    try:
        import polars as pl
    except ImportError:
        pl: Any = None  # type: ignore[no-redef]

    if (pl is not None and isinstance(data, pl.DataFrame)) or (
        type(data).__name__ == "DataFrame"
        and "polars" in getattr(type(data), "__module__", "")
    ):
        try:
            return write_temp_arrow_polars(data), True
        except Exception as e:
            raise ZeddaError(f"Failed to process polars DataFrame: {e}") from e

    raise ZeddaError(
        f"Unsupported input type: {type(data).__name__}. "
        "Expected file path (str/Path) or pandas/polars DataFrame."
    )


def cleanup_temp(path: str) -> None:
    """Silently delete a temporary file."""
    try:
        os.unlink(path)
    except OSError:
        pass


def _detect_text_dialect(path_str: str, ext: str) -> tuple[str, str]:
    """Detect BOM encoding and CSV/TSV delimiter matching CSVAdapter."""
    import csv

    enc = "utf-8"
    try:
        with open(path_str, "rb") as fb:
            raw = fb.read(4)
        if raw.startswith(b"\xef\xbb\xbf"):
            enc = "utf-8-sig"
        elif raw.startswith(b"\xff\xfe") or raw.startswith(b"\xfe\xff"):
            enc = "utf-16"
    except OSError:
        pass

    delim = "\t" if ext == ".tsv" else ","
    for trial_enc in (enc, "cp1252", "latin-1"):
        try:
            with open(path_str, encoding=trial_enc) as ft:
                sample = ft.read(1024 * 10)
            if sample:
                dialect = csv.Sniffer().sniff(sample, delimiters=",\t;|:")
                if dialect.delimiter in (",", "\t", ";", "|", ":"):
                    delim = dialect.delimiter
            enc = trial_enc
            break
        except UnicodeDecodeError:
            continue
        except Exception:
            break
    return delim, enc


def load_dataframe(source: Any, columns: list[str] | None = None):
    """Load a pandas DataFrame from a file path or pandas/polars DataFrame.

    Supports CSV/TXT/TSV, Parquet (.parquet, .pq), Arrow IPC (.arrow, .ipc),
    Feather (.feather), and in-memory pandas/polars DataFrames.
    """
    import pandas as pd

    if hasattr(source, "to_pandas") and not isinstance(source, (str, Path)):
        sliced = (
            source.select(columns)
            if (columns is not None and hasattr(source, "select"))
            else source
        )
        df = sliced.to_pandas()
        return (
            df[columns]
            if (columns is not None and not hasattr(source, "select"))
            else df
        )
    if hasattr(source, "copy") and not isinstance(source, (str, Path)):
        return source[columns].copy() if columns is not None else source.copy()

    resolved_str = str(source)
    ext = Path(resolved_str).suffix.lower()

    if ext in (".csv", ".txt", ".tsv"):
        sep, enc = _detect_text_dialect(resolved_str, ext)
        return pd.read_csv(resolved_str, sep=sep, encoding=enc, usecols=columns)
    if ext in (".parquet", ".pq"):
        return pd.read_parquet(resolved_str, columns=columns)
    if ext in (".arrow", ".ipc"):
        require_pyarrow()
        import pyarrow as pa
        import pyarrow.ipc as ipc

        try:
            with pa.OSFile(resolved_str, "rb") as f:
                table = ipc.open_file(f).read_all()
        except Exception:
            import pyarrow.feather as feather

            table = feather.read_table(resolved_str, columns=columns)
            return table.to_pandas()
        if columns is not None:
            table = table.select(columns)
        return table.to_pandas()
    if ext == ".feather":
        require_pyarrow()
        import pyarrow.feather as feather

        return feather.read_table(resolved_str, columns=columns).to_pandas()

    raise ZeddaError(f"Unsupported format: {ext}")


def save_dataframe(
    df: Any, target: str | Path, *, ext_override: str | None = None, atomic: bool = True
) -> None:
    """Write a pandas DataFrame atomically (by default) matching its target file format."""
    import uuid

    target_path = Path(target)
    ext = (ext_override if ext_override is not None else target_path.suffix).lower()
    supported = (
        ".csv",
        ".txt",
        ".tsv",
        ".parquet",
        ".pq",
        ".arrow",
        ".ipc",
        ".feather",
    )
    if ext not in supported:
        raise ZeddaError(f"Unsupported output format: '{ext}'")

    write_path = (
        str(target_path.with_name(f".{target_path.name}.{uuid.uuid4().hex}.tmp"))
        if atomic
        else str(target_path)
    )
    try:
        if ext in (".csv", ".txt"):
            df.to_csv(write_path, index=False)
        elif ext == ".tsv":
            df.to_csv(write_path, sep="\t", index=False)
        elif ext in (".parquet", ".pq"):
            require_pyarrow()
            df.to_parquet(write_path, index=False)
        elif ext in (".arrow", ".ipc"):
            require_pyarrow()
            import pyarrow as pa
            import pyarrow.ipc as ipc

            table = pa.Table.from_pandas(df, preserve_index=False)
            with (
                pa.OSFile(write_path, "wb") as sink,
                ipc.new_file(sink, table.schema) as writer,
            ):
                writer.write_table(table)
        elif ext == ".feather":
            require_pyarrow()
            import pyarrow as pa
            import pyarrow.feather as feather

            table = pa.Table.from_pandas(df, preserve_index=False)
            feather.write_feather(table, write_path)

        if atomic:
            os.replace(write_path, str(target_path))
    finally:
        if atomic:
            cleanup_temp(write_path)
