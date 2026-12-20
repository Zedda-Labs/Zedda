from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class MetricStatus(str, Enum):
    EXACT = "EXACT"
    APPROXIMATE = "APPROXIMATE"
    SAMPLED = "SAMPLED"
    UNSUPPORTED = "UNSUPPORTED"
    ERROR = "ERROR"


import json


@dataclass(frozen=True)
class Coverage:
    rows_examined: int
    rows_total: int | None  # None means UNKNOWN

    def to_dict(self) -> dict[str, Any]:
        return {
            "rows_examined": self.rows_examined,
            "rows_total": self.rows_total,
        }


@dataclass(frozen=True)
class Metric:
    value: Any
    status: MetricStatus
    coverage: Coverage
    method: str
    confidence: float | None = None
    sample_size: int | None = None
    parse_errors: int = 0
    unsupported_fields: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "value": self.value,
            "status": self.status.value
            if isinstance(self.status, Enum)
            else str(self.status),
            "coverage": self.coverage.to_dict() if self.coverage else None,
            "method": self.method,
            "confidence": self.confidence,
            "sample_size": self.sample_size,
            "parse_errors": self.parse_errors,
            "unsupported_fields": self.unsupported_fields,
        }


from ._constants import (
    DISPLAY_HIGH_NULL_PCT,
    is_float_type,
    is_int_type,
    is_numeric_type,
    is_string_like_type,
)


@dataclass(frozen=True)
class ColumnProfile:
    name: str
    type_str: str
    metrics: dict[str, Metric] = field(default_factory=dict)
    top_values: list[Any] = field(default_factory=list)
    histogram_bins_val: list[int] = field(default_factory=list, repr=False)
    skewness_val: float = field(default=0.0, repr=False)
    kurtosis_val: float = field(default=0.0, repr=False)
    exact_numeric_overflowed_val: bool = field(default=False, repr=False)
    distinct_overflowed_val: bool = field(default=False, repr=False)
    distinct_values_val: list[Any] = field(default_factory=list, repr=False)
    unsupported_types_val: list[str] = field(default_factory=list, repr=False)
    is_pure_int64_val: bool = field(default=False, repr=False)
    exact_int_min_val: int = field(default=0, repr=False)
    exact_int_max_val: int = field(default=0, repr=False)
    exact_int_sum_val: int = field(default=0, repr=False)
    exact_int_sum_overflowed_val: bool = field(default=False, repr=False)
    null_count_val: int | None = field(default=None, repr=False)
    mean_str_len_val: float = field(default=0.0, repr=False)
    total_count_val: int | None = field(default=None, repr=False)

    @property
    def is_pure_int64(self) -> bool:
        return self.is_pure_int64_val

    @property
    def exact_int_min(self) -> int | None:
        if not self.is_pure_int64:
            return None
        return self.exact_int_min_val

    @property
    def exact_int_max(self) -> int | None:
        if not self.is_pure_int64:
            return None
        return self.exact_int_max_val

    @property
    def exact_int_sum(self) -> int | None:
        if not self.is_pure_int64 or getattr(
            self, "exact_int_sum_overflowed_val", False
        ):
            return None
        return self.exact_int_sum_val

    @property
    def unsupported_types(self) -> list[str]:
        return self.unsupported_types_val

    @property
    def distinct_values(self) -> list[Any]:
        return self.distinct_values_val

    @property
    def type(self) -> str:
        return self.type_str

    def _resolve_extreme(self, metric_key: str, exact_val: Any) -> Any:
        if not is_numeric_type(self.type_str, include_bool=True):
            return None
        m = self.metrics.get(metric_key)
        valid_m = self.metrics.get("valid_count")
        footer_exact_over_sample = (
            m is not None
            and m.value is not None
            and m.status == MetricStatus.EXACT
            and m.method == "parquet_footer"
            and (
                self.valid_count == 0
                or (
                    m.coverage is not None
                    and m.coverage.rows_examined > self.valid_count
                )
                or (valid_m is not None and valid_m.status == MetricStatus.SAMPLED)
            )
        )
        if self.valid_count == 0 and not footer_exact_over_sample:
            return None
        if (
            self.is_pure_int64
            and exact_val is not None
            and not footer_exact_over_sample
        ):
            return exact_val
        if m and m.value is not None:
            if is_int_type(self.type_str):
                if isinstance(m.value, int) and not isinstance(m.value, bool):
                    return m.value
                if isinstance(m.value, float) and m.value.is_integer():
                    return int(m.value)
            return m.value
        return None

    @property
    def val_min(self) -> Any:
        return self._resolve_extreme("min", self.exact_int_min)

    @property
    def min(self) -> Any:
        return self.val_min

    @property
    def val_max(self) -> Any:
        return self._resolve_extreme("max", self.exact_int_max)

    @property
    def max(self) -> Any:
        return self.val_max

    @property
    def mean(self) -> Any:
        if (
            not is_numeric_type(self.type_str, include_bool=True)
            or self.valid_count == 0
        ):
            return None
        m = self.metrics.get("mean")
        return m.value if m else None

    @property
    def std(self) -> Any:
        if (
            not is_numeric_type(self.type_str, include_bool=True)
            or self.valid_count == 0
        ):
            return None
        m = self.metrics.get("std")
        return m.value if m else None

    @property
    def sum(self) -> Any:
        if self.is_pure_int64 and self.exact_int_sum is not None:
            return self.exact_int_sum
        m = self.metrics.get("sum")
        if m and m.value is not None:
            return m.value
        if self.mean is not None and self.valid_count is not None:
            return self.mean * self.valid_count
        return None

    @property
    def sum_status(self) -> MetricStatus:
        m = self.metrics.get("sum")
        if m is not None:
            return m.status
        valid_m = self.metrics.get("valid_count")
        if valid_m is not None and valid_m.status == MetricStatus.SAMPLED:
            return MetricStatus.SAMPLED
        if is_int_type(self.type_str):
            if (
                self.is_pure_int64
                and not getattr(self, "exact_int_sum_overflowed_val", False)
                and self.exact_int_sum is not None
            ):
                return MetricStatus.EXACT
            return MetricStatus.APPROXIMATE
        elif is_float_type(self.type_str):
            return MetricStatus.APPROXIMATE
        return MetricStatus.UNSUPPORTED

    @property
    def type_mismatch_count(self) -> int:
        m = self.metrics.get("null_pct")
        return m.parse_errors if m else 0

    @property
    def type_mismatch_pct(self) -> float:
        m = self.metrics.get("null_pct")
        if not m or not m.coverage or not m.coverage.rows_total:
            return 0.0
        return (m.parse_errors / m.coverage.rows_total) * 100.0

    @property
    def min_str_len(self) -> Any:
        if not is_string_like_type(self.type_str) or self.valid_count == 0:
            return None
        m = self.metrics.get("min_len")
        return m.value if m else None

    @property
    def max_str_len(self) -> Any:
        if not is_string_like_type(self.type_str) or self.valid_count == 0:
            return None
        m = self.metrics.get("max_len")
        return m.value if m else None

    @property
    def null_pct(self) -> float:
        m = self.metrics.get("null_pct")
        return m.value if m else 0.0

    @property
    def unique_approx(self) -> Any:
        m = self.metrics.get("unique")
        return m.value if m else None

    @property
    def unique_exact(self) -> Any:
        m = self.metrics.get("unique")
        if m and m.status == MetricStatus.EXACT:
            return m.value
        return -1

    @property
    def exact_unique_valid(self) -> bool:
        m = self.metrics.get("unique")
        return m is not None and m.status == MetricStatus.EXACT

    @property
    def total_count(self) -> int:
        if self.total_count_val is not None:
            return int(self.total_count_val)
        null_pct_m = self.metrics.get("null_pct")
        if null_pct_m and null_pct_m.coverage:
            return null_pct_m.coverage.rows_examined
        valid_m = self.metrics.get("valid_count")
        if valid_m and valid_m.coverage:
            return valid_m.coverage.rows_examined
        if self.metrics:
            return next(iter(self.metrics.values())).coverage.rows_examined
        return 0

    @property
    def null_count(self) -> int:
        m = self.metrics.get("null_count")
        if m is not None and m.value is not None:
            return int(m.value)
        if self.null_count_val is not None:
            return int(self.null_count_val)
        return (
            int(round(self.null_pct / 100.0 * self.total_count))
            if self.total_count > 0
            else 0
        )

    @property
    def non_null_count(self) -> int:
        return max(0, self.total_count - self.null_count)

    @property
    def stddev(self) -> Any:
        return self.std

    @property
    def mean_str_len(self) -> Any:
        if not is_string_like_type(self.type_str) or self.valid_count == 0:
            return None
        m = self.metrics.get("mean_len")
        return m.value if m else self.mean_str_len_val

    @property
    def skewness(self) -> float:
        return self.skewness_val

    @property
    def kurtosis(self) -> float:
        return self.kurtosis_val

    @property
    def histogram_bins(self) -> list[int]:
        return self.histogram_bins_val

    @property
    def exact_numeric_overflowed(self) -> bool:
        return self.exact_numeric_overflowed_val

    @property
    def distinct_overflowed(self) -> bool:
        return self.distinct_overflowed_val

    @property
    def has_high_nulls(self) -> bool:
        return self.null_pct > DISPLAY_HIGH_NULL_PCT

    @property
    def is_constant(self) -> bool:
        if self.valid_count == 0:
            return False
        return bool(self.unique_exact == 1 or self.unique_approx == 1)

    @property
    def unique_pct(self) -> float:
        uniq = self.unique_approx
        if uniq is None:
            return 0.0
        if "valid_count" in self.metrics and self.valid_count <= 0:
            return 0.0
        unique_metric = self.metrics.get("unique")
        rows_examined = (
            unique_metric.coverage.rows_examined
            if unique_metric and unique_metric.coverage
            else self.total_count
        )
        if rows_examined > 0:
            return float((float(uniq) / rows_examined) * 100.0)
        return 0.0

    @property
    def unique_valid_pct(self) -> float:
        uniq = self.unique_approx
        valid = self.valid_count
        if uniq is None or valid <= 0:
            return 0.0
        return float(min(100.0, (float(uniq) / valid) * 100.0))

    @property
    def valid_count(self) -> int:
        metric = self.metrics.get("valid_count")
        return int(metric.value) if metric else self.non_null_count

    @property
    def invalid_count(self) -> int:
        metric = self.metrics.get("invalid_count")
        return int(metric.value) if metric else 0

    @property
    def is_high_cardinality(self) -> bool:
        return self.unique_pct > 90.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "type": self.type_str,
            "metrics": {k: m.to_dict() for k, m in self.metrics.items()},
            "top_values": self.top_values,
            "distinct_values": self.distinct_values,
            "distinct_overflowed": self.distinct_overflowed_val,
        }


@dataclass(frozen=True)
class DatasetProfile:
    file_name: str
    num_rows: int
    num_cols: int
    columns: list[ColumnProfile] = field(default_factory=list)
    overall_metrics: dict[str, Metric] = field(default_factory=dict)
    correlations_val: list = field(default_factory=list, repr=False)

    def __post_init__(self):
        if "\\" in self.file_name:
            object.__setattr__(self, "file_name", self.file_name.replace("\\", "/"))

    def to_dict(self) -> dict[str, Any]:
        serialized_corrs: list[Any] = []
        for cr in self.correlations:
            if isinstance(cr, dict):
                serialized_corrs.append(cr)
            elif hasattr(cr, "col_a") and hasattr(cr, "col_b") and hasattr(cr, "r"):
                serialized_corrs.append(
                    {
                        "col_a": cr.col_a,
                        "col_b": cr.col_b,
                        "r": cr.r,
                        "direction": getattr(cr, "direction", ""),
                        "strength": getattr(cr, "strength", ""),
                    }
                )
            else:
                serialized_corrs.append(str(cr))
        return {
            "file_name": self.file_name,
            "num_rows": self.num_rows,
            "num_cols": self.num_cols,
            "overall_metrics": {
                k: m.to_dict() for k, m in self.overall_metrics.items()
            },
            "columns": [c.to_dict() for c in self.columns],
            "correlations": serialized_corrs,
        }

    def to_json(self, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent, default=str)

    @property
    def file_path(self) -> str:
        return self.file_name

    @property
    def total_null_cells(self) -> int:
        return sum(c.null_count for c in self.columns)

    @property
    def num_numeric(self) -> int:
        return len(
            [c for c in self.columns if is_numeric_type(c.type_str, include_bool=True)]
        )

    @property
    def num_string(self) -> int:
        return len(
            [
                c
                for c in self.columns
                if not is_numeric_type(c.type_str, include_bool=True)
            ]
        )

    @property
    def is_sampled(self) -> bool:
        return any(
            m.status == MetricStatus.SAMPLED for m in self.overall_metrics.values()
        ) or any(
            any(m.status == MetricStatus.SAMPLED for m in c.metrics.values())
            for c in self.columns
        )

    @property
    def correlations(self) -> list:
        return self.correlations_val

    @property
    def scan_time_ms(self) -> float:
        m = self.overall_metrics.get("scan_time_ms")
        return float(m.value) if m and m.value is not None else 0.0

    @property
    def overall_null_pct(self) -> float:
        m = self.overall_metrics.get("null_pct")
        return m.value if m else 0.0

    @property
    def columns_dict(self) -> dict[str, ColumnProfile]:
        return {c.name: c for c in self.columns}


class ValidationStatus(str, Enum):
    PASS = "PASS"
    FAIL = "FAIL"
    INDETERMINATE = "INDETERMINATE"


@dataclass(frozen=True)
class RuleResult:
    evaluated: bool
    status: ValidationStatus
    reason: str | None = None
    violating_row_sample: list[Any] | None = None
    violating_row_count: int | None = None

    def __post_init__(self):
        if not self.evaluated and self.status != ValidationStatus.INDETERMINATE:
            # We use object.__setattr__ because the class is frozen
            object.__setattr__(self, "status", ValidationStatus.INDETERMINATE)
            if self.reason is None:
                object.__setattr__(self, "reason", "Rule was not evaluated")


@dataclass(frozen=True)
class Change:
    column: str
    operation: str
    rationale: str
    reversible: bool


@dataclass(frozen=True)
class CleaningPlan:
    proposed_changes: list[Change]
    generated_from: str  # ID or reference to the ProfileResult
    requires_approval: bool = True
    dry_run: bool = True


class CleanExecutionStatus(str, Enum):
    PENDING = "PENDING"
    COMPLETE = "COMPLETE"
    ROLLED_BACK = "ROLLED_BACK"
    FAILED = "FAILED"


@dataclass(frozen=True)
class CleanExecution:
    plan_id: str
    approved_by: str
    steps: list[str] = field(
        default_factory=lambda: [
            "write_temp_output",
            "post_write_validate",
            "fsync",
            "atomic_replace",
            "write_versioned_backup",
            "write_rollback_manifest",
        ]
    )
    status: CleanExecutionStatus = CleanExecutionStatus.PENDING


@dataclass(frozen=True)
class InputMeta:
    source_path: str
    source_type: str
    format: str
    row_count: int | None
    column_count: int
    coverage_fraction: float
    unsupported_types: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)
