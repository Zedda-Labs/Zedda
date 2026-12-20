import collections
import csv
import os
import tempfile
import threading
from collections.abc import Iterator
from typing import Any

from .. import fasteda_core as _core
from .._models import InputMeta
from .._schema import ColumnSchema, DatasetSchema, DataType, LogicalRecord
from . import InputAdapter


class CSVAdapter(InputAdapter):
    """
    CSV InputAdapter — C++-kernel-delegation pattern.

    This adapter does NOT yield Python-level LogicalRecords.
    Instead, it delegates ALL data movement (parsing, chunking, boundary detection,
    and stat accumulation) to the C++ ``ProfileBuilder`` for throughput reasons.

    The C++ engine handles: BOM detection, quote-aware boundary detection,
    multi-threaded mmap-backed scanning, and SIMD-accelerated parsing.
    Routing CSV rows up to Python LogicalRecord objects would cause a ~100x
    throughput regression and memory bloat proportional to file size.

    Delegation contract:
    - ``open()``     → delegates profiling to ``fasteda_core.profile()``
    - ``schema()``   → extracts column types from C++ ProfileResult
    - ``coverage()`` → returns InputMeta from C++ ProfileResult
    - ``records()``  → raises ``NotImplementedError`` (kernel-delegation pattern;
                        see InputAdapter docstring for the two valid patterns)
    - ``close()``    → resets C++ profile reference
    """

    supported_types = ["csv", "txt", "tsv"]
    unsupported_types = []
    _MAX_DIALECT_CACHE = 512
    _dialect_cache: collections.OrderedDict = collections.OrderedDict()
    _dialect_lock = threading.Lock()

    def __init__(
        self,
        path: str,
        is_sampled: bool = False,
        sample_size: int = 1000000,
        correlate: bool = False,
        delimiter: str | None = None,
        quotechar: str | None = None,
        escapechar: str | None = None,
        encoding: str | None = None,
        quote_char: str | None = None,
        **kwargs,
    ):
        self.path = path
        self.is_sampled = is_sampled
        self.sample_size = sample_size
        self.correlate = correlate
        self._profile: Any = None
        self._encoding = "utf-8"
        self._delimiter = ","
        self._quotechar = '"'
        self._escapechar = "\0"
        self._requested_delimiter = delimiter
        if quotechar is not None and quote_char is not None and quotechar != quote_char:
            raise ValueError("quotechar and quote_char specify different values")
        self._requested_quotechar = quotechar if quotechar is not None else quote_char
        self._requested_escapechar = escapechar
        self._requested_encoding = encoding
        self._row_count = 0
        self._col_count = 0

    def open(self) -> None:
        if not os.path.exists(self.path):
            raise FileNotFoundError(f"File not found: {self.path}")

        def _validate_char(value: str | None, name: str) -> str | None:
            if value is not None and len(value) != 1:
                raise ValueError(f"{name} must be exactly one character")
            return value

        _validate_char(self._requested_delimiter, "delimiter")
        _validate_char(self._requested_quotechar, "quotechar")
        _validate_char(self._requested_escapechar, "escapechar")
        if self._requested_encoding not in (
            None,
            "auto",
            "utf-8",
            "utf-8-sig",
            "utf-16",
            "utf-16-le",
            "utf-16-be",
        ):
            raise ValueError(
                "encoding must be one of auto, utf-8, utf-8-sig, utf-16, "
                "utf-16-le, or utf-16-be"
            )

        # BN-8: Cache CSV dialect sniffing to avoid re-sniffing on every open()
        stat = os.stat(self.path)
        norm_path = os.path.abspath(self.path)
        mtime = getattr(stat, "st_mtime_ns", stat.st_mtime)
        cache_key = (norm_path, mtime, stat.st_size, self._requested_encoding)

        cached_val = None
        with self.__class__._dialect_lock:
            if cache_key in self.__class__._dialect_cache:
                cached_val = self.__class__._dialect_cache[cache_key]
                self.__class__._dialect_cache.move_to_end(cache_key)

        if cached_val is not None:
            self._encoding, self._delimiter, self._quotechar, self._escapechar = (
                cached_val
            )
        else:
            # Detect BOM and encoding. Native parsing also receives the result.
            with open(self.path, "rb") as fb:
                raw = fb.read(4)
                if raw.startswith(b"\xef\xbb\xbf"):
                    self._encoding = "utf-8-sig"
                elif raw.startswith(b"\xff\xfe") or raw.startswith(b"\xfe\xff"):
                    self._encoding = "utf-16"
            if self._requested_encoding not in (None, "auto"):
                self._encoding = self._requested_encoding

            # Sniff delimiter and quotechar (with cp1252/latin-1 fallback on non-UTF-8 samples)
            sniff_encodings = (
                (self._encoding,)
                if self._encoding != "utf-8"
                else ("utf-8", "cp1252", "latin-1")
            )
            for trial_enc in sniff_encodings:
                try:
                    with open(self.path, encoding=trial_enc) as ft:
                        sample = ft.read(1024 * 10)
                    sniffer = csv.Sniffer()
                    if sample:
                        dialect = sniffer.sniff(sample, delimiters=",\t;|:")
                        if dialect.delimiter in (",", "\t", ";", "|", ":"):
                            self._delimiter = dialect.delimiter
                        if dialect.quotechar:
                            self._quotechar = dialect.quotechar
                        self._escapechar = dialect.escapechar or "\0"
                    break
                except UnicodeDecodeError:
                    continue
                except Exception:
                    break  # fallback to defaults

            with self.__class__._dialect_lock:
                self.__class__._dialect_cache[cache_key] = (
                    self._encoding,
                    self._delimiter,
                    self._quotechar,
                    self._escapechar,
                )
                if (
                    len(self.__class__._dialect_cache)
                    > self.__class__._MAX_DIALECT_CACHE
                ):
                    self.__class__._dialect_cache.popitem(last=False)

        if self._requested_delimiter is not None:
            self._delimiter = self._requested_delimiter
        if self._requested_quotechar is not None:
            self._quotechar = self._requested_quotechar
        if self._requested_escapechar is not None:
            self._escapechar = self._requested_escapechar

        # The native parser is byte-oriented. Normalize UTF-16 into a private
        # UTF-8 file before delegation; ordinary UTF-8 keeps the mmap fast path.
        profile_path = self.path

        temp_dir_obj = None
        try:
            if self._encoding in ("utf-16", "utf-16-le", "utf-16-be"):
                temp_dir_obj = tempfile.TemporaryDirectory()
                temp_path = os.path.join(temp_dir_obj.name, "normalized.csv")
                with (
                    open(temp_path, "w", encoding="utf-8", newline="") as output,
                    open(self.path, encoding=self._encoding, newline="") as source,
                ):
                    while True:
                        chunk = source.read(262144)
                        if not chunk:
                            break
                        output.write(chunk)

                profile_path = temp_path

            # We delegate actual profiling to the C++ core because doing it in
            # Python row-by-row is too slow.
            try:
                self._profile = _core.profile(
                    profile_path,
                    False,
                    self.is_sampled,
                    self.sample_size,
                    self.correlate,
                    ord(self._delimiter),
                    ord(self._quotechar),
                    ord(self._escapechar) if self._escapechar != "\0" else 0,
                    "utf-8" if profile_path != self.path else self._encoding,
                )
            except RuntimeError as e:
                from .._errors import ZeddaError

                raise ZeddaError(str(e))
        finally:
            if temp_dir_obj is not None:
                temp_dir_obj.cleanup()

        self._profile.file_name = os.path.basename(self.path)
        self._profile.file_path = self.path
        self._row_count = self._profile.num_rows
        self._col_count = self._profile.num_cols
        self.is_sampled = bool(getattr(self._profile, "is_sampled", False))

    def schema(self) -> DatasetSchema:
        if not self._profile:
            self.open()

        cols = []
        for c in self._profile.columns:
            # Map C++ type string to DataType enum
            cols.append(
                ColumnSchema(name=c.name, type=DataType.from_string(c.type_str))
            )
        return DatasetSchema(columns=cols)

    def coverage(self) -> InputMeta:
        if not self._profile:
            self.open()

        total_rows = self._row_count
        is_sampled_profile = bool(getattr(self._profile, "is_sampled", self.is_sampled))
        if is_sampled_profile:
            from .._scan import count_lines

            line_count = count_lines(self.path)
            if line_count is not None and line_count > 1:
                total_rows = max(self._row_count, line_count - 1)
            coverage_fraction = min(1.0, self._row_count / max(1, total_rows))
        else:
            coverage_fraction = 1.0

        return InputMeta(
            source_path=self.path,
            source_type="file",
            format="csv",
            row_count=total_rows,
            column_count=self._col_count,
            coverage_fraction=coverage_fraction,
            unsupported_types=sorted(
                {
                    unsupported
                    for column in self._profile.columns
                    for unsupported in getattr(column, "unsupported_types", [])
                }
            ),
        )

    def records(self) -> Iterator[LogicalRecord]:
        """
        C++-kernel-delegation pattern — NOT implemented for CSV.

        CSV profiling is fully delegated to the C++ ProfileBuilder in open().
        Calling this method intentionally raises NotImplementedError.

        This is the documented, tested behavior for kernel-delegating adapters.
        See InputAdapter class docstring for the two valid adapter patterns.

        Raises:
            NotImplementedError: Always. Use schema() and coverage() to obtain
                results after open(). The C++ kernel has already computed all
                statistics during open().
        """
        raise NotImplementedError(
            "CSVAdapter delegates profiling to the C++ kernel (fasteda_core.profile). "
            "Row-level iteration is not available; use schema() and coverage() to obtain "
            "results. See InputAdapter docstring for the kernel-delegation contract."
        )

    def close(self) -> None:
        self._profile = None
