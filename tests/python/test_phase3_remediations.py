"""Regression tests for Phase 3 audit remediations."""

from __future__ import annotations

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

import zedda as zd
from zedda import fasteda_core as fc
from zedda._ask import _ask_pattern_b, _ask_pattern_d, answer_target_column
from zedda._models import ColumnProfile, Coverage, DatasetProfile, Metric, MetricStatus
from zedda._warnings import is_outlier_column


def test_all_null_numeric_parquet_no_typeerror(tmp_path):
    """BUG-01: All-null numeric Parquet columns must not crash warnings/profile/ml_ready/compare/report."""
    df_a = pd.DataFrame(
        {
            "id": [1, 2, 3, 4],
            "empty_int": pd.array([None, None, None, None], dtype="Int64"),
            "empty_flt": pd.array([None, None, None, None], dtype="Float64"),
        }
    )
    df_b = pd.DataFrame(
        {
            "id": [1, 2, 3, 4],
            "empty_int": pd.array([None, None, None, None], dtype="Int64"),
            "empty_flt": pd.array([None, None, None, None], dtype="Float64"),
        }
    )
    pq_a = tmp_path / "a.parquet"
    pq_b = tmp_path / "b.parquet"
    pq.write_table(pa.Table.from_pandas(df_a), pq_a)
    pq.write_table(pa.Table.from_pandas(df_b), pq_b)

    w = zd.warnings(str(pq_a), print_output=False)
    assert any(item["column"] == "empty_int" for item in w)
    zd.profile(str(pq_a))
    score, _ = zd.ml_ready(str(pq_a), print_output=False)
    assert 0 <= score <= 100
    cmp_res = zd.compare(str(pq_a), str(pq_b), print_output=False)
    assert cmp_res is not None
    html_path = zd.report(str(pq_a), output=str(tmp_path / "report.html"))
    assert (tmp_path / "report.html").exists() and html_path


def test_none_metrics_safe_in_warnings_and_ask():
    """BUG-01: Unavailable/None metrics in canonical ColumnProfile never raise TypeError."""
    cov = Coverage(rows_examined=10, rows_total=10)
    col = ColumnProfile(
        name="u",
        type_str="int",
        metrics={
            "mean": Metric(None, MetricStatus.UNSUPPORTED, cov, "test"),
            "skewness": Metric(None, MetricStatus.UNSUPPORTED, cov, "test"),
            "unique": Metric(None, MetricStatus.UNSUPPORTED, cov, "test"),
            "min": Metric(0, MetricStatus.EXACT, cov, "test"),
            "max": Metric(1, MetricStatus.EXACT, cov, "test"),
        },
        skewness_val=None,
    )
    prof = DatasetProfile(
        file_name="x.csv",
        num_rows=10,
        num_cols=1,
        columns=[col],
        overall_metrics={
            "overall_null_pct": Metric(0.0, MetricStatus.EXACT, cov, "test")
        },
    )
    assert is_outlier_column(col) is False
    assert _ask_pattern_b(prof, "is this dataset good for fraud") is not None
    assert _ask_pattern_d(prof, "which columns are skewed?") is not None
    assert _ask_pattern_d(prof, "binary columns") is not None
    assert _ask_pattern_d(prof, "high cardinality") is not None
    assert (
        answer_target_column("target column", prof) == "No obvious target column found."
    )


def test_sampled_parquet_int64_prefers_exact_footer_min_max(tmp_path):
    """BUG-03: Sampled Parquet int64 columns must surface exact footer min/max over partial sample extremes."""
    t0 = pa.table({"x": pa.array(list(range(100, 110)), type=pa.int64())})
    t1 = pa.table({"x": pa.array(list(range(0, 10)), type=pa.int64())})
    t2 = pa.table({"x": pa.array(list(range(500, 510)), type=pa.int64())})
    pq_path = tmp_path / "sampled_int.parquet"
    with pq.ParquetWriter(pq_path, t0.schema) as w:
        w.write_table(t0)
        w.write_table(t1)
        w.write_table(t2)

    p = zd.scan(str(pq_path), sample_size=10)
    col = p.columns[0]
    assert p.is_sampled is True
    assert col.val_min == 0
    assert col.val_max == 509
    assert col.min == 0
    assert col.max == 509

    # Even when sampled row group is all-null while another row group holds values
    n0 = pa.table({"x": pa.array([None] * 10, type=pa.int64())})
    n1 = pa.table({"x": pa.array([7, 42], type=pa.int64())})
    pq_null_sample = tmp_path / "sampled_null_first.parquet"
    with pq.ParquetWriter(pq_null_sample, n0.schema) as w:
        w.write_table(n0)
        w.write_table(n1)
    p2 = zd.scan(str(pq_null_sample), sample_size=5)
    c2 = p2.columns[0]
    assert c2.val_min == 7
    assert c2.val_max == 42


def test_cpp_profile_builder_utf16_direct(tmp_path):
    """BUG-04: fasteda_core.profile() must decode UTF-16 inputs before parallel scanning."""
    u16_path = tmp_path / "direct_u16.csv"
    u16_path.write_text("name,age\nAlice,30\nBob,25\n", encoding="utf-16")
    p = fc.profile(str(u16_path))
    assert p.num_rows == 2
    assert p.columns[0].name == "name"
    assert p.columns[1].name == "age"
    assert p.columns[1].type_str == "int"
    assert abs(p.columns[1].mean - 27.5) < 1e-6


def test_clean_and_merge_preserve_binary_and_tsv_formats(tmp_path):
    """BUG-02: clean() and merge() must preserve .feather, .ipc, .pq, and .tsv formats."""
    import pyarrow.feather as feather
    import pyarrow.ipc as ipc

    df_dirty = pd.DataFrame({"a": [1.0, 2.0, None, 4.0, 1.0], "c": [7, 7, 7, 7, 7]})

    f_path = tmp_path / "dirty.feather"
    feather.write_feather(pa.Table.from_pandas(df_dirty), f_path)
    zd.clean(str(f_path), dry_run=False, approved=True)
    rt_feather = feather.read_table(f_path).to_pandas()
    assert list(rt_feather.columns) == ["a"] and rt_feather["a"].isna().sum() == 0

    ipc_path = tmp_path / "dirty.ipc"
    tbl = pa.Table.from_pandas(df_dirty)
    with (
        pa.OSFile(str(ipc_path), "wb") as sink,
        ipc.new_file(sink, tbl.schema) as writer,
    ):
        writer.write_table(tbl)
    zd.clean(str(ipc_path), dry_run=False, approved=True)
    with pa.OSFile(str(ipc_path), "rb") as src:
        rt_ipc = ipc.open_file(src).read_all().to_pandas()
    assert list(rt_ipc.columns) == ["a"] and rt_ipc["a"].isna().sum() == 0

    pq2_path = tmp_path / "dirty.pq"
    df_dirty.to_parquet(pq2_path, index=False)
    zd.clean(str(pq2_path), dry_run=False, approved=True)
    rt_pq = pq.read_table(pq2_path).to_pandas()
    assert list(rt_pq.columns) == ["a"]

    tsv_dirty = pd.DataFrame({"a": [1.0, 2.0, None, 4.0], "b": ["x", "y", "x", "z"]})
    tsv_path = tmp_path / "dirty.tsv"
    tsv_dirty.to_csv(tsv_path, sep="\t", index=False)
    zd.clean(str(tsv_path), dry_run=False, approved=True)
    rt_tsv = pd.read_csv(tsv_path, sep="\t")
    assert list(rt_tsv.columns) == ["a", "b"] and rt_tsv["a"].isna().sum() == 0

    df1 = pd.DataFrame({"x": [1, 2], "y": ["a", "b"]})
    df2 = pd.DataFrame({"x": [3, 4], "y": ["c", "d"]})
    m_ipc = tmp_path / "m.ipc"
    m_pq = tmp_path / "m.pq"
    m_tsv = tmp_path / "m.tsv"
    zd.merge([df1, df2], output=str(m_ipc))
    zd.merge([df1, df2], output=str(m_pq))
    zd.merge([df1, df2], output=str(m_tsv))
    with pa.OSFile(str(m_ipc), "rb") as src:
        assert ipc.open_file(src).read_all().num_rows == 4
    assert pq.read_table(m_pq).num_rows == 4
    assert len(pd.read_csv(m_tsv, sep="\t")) == 4


def test_fix_apply_encodes_str_drops_constant_and_returns_clean_df():
    """BUG-05: apply_fixes_to_dataframe drops constant & encodes strings; clean drops id_like_string."""
    df = pd.DataFrame(
        {
            "id_str": [f"ID_{i:04d}" for i in range(60)],
            "const_col": ["same"] * 60,
            "val": [i % 5 for i in range(60)],
        }
    )
    out = zd.fix(df, apply=True)
    assert isinstance(out, pd.DataFrame)
    assert "const_col" not in out.columns
    assert "id_str" in out.columns and out["id_str"].dtype.kind in ("i", "u")

    cleaned_df = zd.clean(df, dry_run=False, approved=True)
    assert isinstance(cleaned_df, pd.DataFrame)
    assert list(cleaned_df.columns) == ["val"]

    clean_df = pd.DataFrame({"a": [1, 1, 2, 2], "b": [10, 20, 10, 20]})
    fixed_clean = zd.fix(clean_df, apply=True)
    cleaned_clean = zd.clean(clean_df, dry_run=False, approved=True)
    assert isinstance(fixed_clean, pd.DataFrame) and fixed_clean.equals(clean_df)
    assert isinstance(cleaned_clean, pd.DataFrame) and cleaned_clean.equals(clean_df)


def test_merge_basename_collision_and_dedup_false_message(tmp_path):
    """BUG-06: merge() disambiguates colliding basenames and does not claim removal when dedup=False."""
    import io
    from rich.console import Console

    d1 = tmp_path / "dir1"
    d2 = tmp_path / "dir2"
    d1.mkdir()
    d2.mkdir()
    p1 = d1 / "part.csv"
    p2 = d2 / "part.csv"
    pd.DataFrame({"x": [1, 2], "y": ["a", "b"]}).to_csv(p1, index=False)
    pd.DataFrame({"x": [2, 3], "y": ["b", "c"]}).to_csv(p2, index=False)

    buf = io.StringIO()
    old_con = zd._console
    zd._console = Console(file=buf, force_terminal=False)
    try:
        merged = zd.merge([str(p1), str(p2)], dedup=False)
    finally:
        zd._console = old_con

    text = buf.getvalue()
    assert len(merged) == 4
    assert "dir1/part.csv" in text and "dir2/part.csv" in text
    assert "removing from" not in text
    assert "dedup=False" in text


def test_to_json_scientific_precision_and_quoted_trailing(tmp_path):
    """BUG-07: to_json preserves tiny floats without truncating to 0.000000 and strips trailing close-quote."""
    import json

    tiny_csv = tmp_path / "tiny.csv"
    tiny_csv.write_text(
        'small,q,v\n1e-9,"hello" extra,10\n2e-9,"ok",20\n', encoding="utf-8"
    )
    raw_p = fc.profile(str(tiny_csv))
    parsed = json.loads(raw_p.to_json())
    col0 = parsed["columns"][0]
    assert col0["mean"] is not None and abs(col0["mean"] - 1.5e-9) < 1e-15
    assert abs(col0["val_min"] - 1e-9) < 1e-15
    col1 = raw_p.columns[1]
    assert "hello extra" in col1.top_values


def test_ask_ai_endpoint_resolution_and_correlation_threshold(tmp_path, monkeypatch):
    """BUG-08: ask() validates dynamic ZEDDA_AI_ENDPOINT and reports |r| >= 0.5 threshold."""
    from types import SimpleNamespace
    import sys

    from zedda._ask import _ask_zedda_ai, _resolve_ai_endpoint, answer_offline
    from zedda._errors import ZeddaError

    csv_path = tmp_path / "nocorr.csv"
    csv_path.write_text("a,b\n1,10\n2,10\n", encoding="utf-8")
    p = zd.scan(str(csv_path), correlate=True)
    ans = answer_offline("show any correlations", p)
    assert "|r| >= 0.5" in ans
    assert "0.7" not in ans

    # Blocked or non-HTTPS endpoints must fail validation
    for bad in [
        "http://api.groq.com/v1/chat/completions",
        "https://localhost/v1/chat",
        "https://127.0.0.1/v1/chat",
        "https://169.254.169.254/latest/meta-data/",
        "https://metadata.google.internal/computeMetadata/v1/",
    ]:
        monkeypatch.setenv("ZEDDA_AI_ENDPOINT", bad)
        with pytest.raises(ZeddaError):
            _resolve_ai_endpoint()

    # Valid custom HTTPS endpoint must be forwarded to requests.post
    custom = "https://llm-gateway.example.com/v1/chat/completions"
    monkeypatch.setenv("ZEDDA_AI_ENDPOINT", custom)
    monkeypatch.setenv("ZEDDA_AI_KEY", "test-key")
    called = {}

    class _FakeResp:
        def raise_for_status(self):
            return None

        def json(self):
            return {"choices": [{"message": {"content": "custom ok"}}], "usage": {}}

    def _fake_post(url, headers=None, json=None, timeout=None):
        called["url"] = url
        return _FakeResp()

    fake_requests = SimpleNamespace(
        post=_fake_post,
        exceptions=SimpleNamespace(Timeout=TimeoutError, RequestException=OSError),
    )
    monkeypatch.setitem(sys.modules, "requests", fake_requests)
    text, _usage = _ask_zedda_ai("{}", "hi", "test-model")
    assert text == "custom ok"
    assert called["url"] == custom


def test_models_string_len_gating_and_unique_pct():
    """BUG-09: numeric/all-null columns hide string lengths; unique_pct uses valid_count."""
    from zedda._models import ColumnProfile, Coverage, Metric, MetricStatus

    cov = Coverage(rows_examined=100, rows_total=100)
    num_col = ColumnProfile(
        name="age",
        type_str="int",
        metrics={
            "valid_count": Metric(100, MetricStatus.EXACT, cov, "test"),
            "min_len": Metric(1, MetricStatus.EXACT, cov, "test"),
            "max_len": Metric(3, MetricStatus.EXACT, cov, "test"),
            "mean_len": Metric(2.0, MetricStatus.EXACT, cov, "test"),
        },
        mean_str_len_val=2.0,
    )
    assert num_col.min_str_len is None
    assert num_col.max_str_len is None
    assert num_col.mean_str_len is None

    empty_str = ColumnProfile(
        name="empty_s",
        type_str="str",
        metrics={
            "valid_count": Metric(0, MetricStatus.EXACT, cov, "test"),
            "unique": Metric(0, MetricStatus.EXACT, cov, "test"),
            "min_len": Metric(0, MetricStatus.EXACT, cov, "test"),
        },
        mean_str_len_val=0.0,
    )
    assert empty_str.min_str_len is None
    assert empty_str.mean_str_len is None
    assert empty_str.unique_pct == 0.0
    assert empty_str.unique_valid_pct == 0.0

    half_null_str = ColumnProfile(
        name="code",
        type_str="str",
        metrics={
            "valid_count": Metric(50, MetricStatus.EXACT, cov, "test"),
            "unique": Metric(50, MetricStatus.EXACT, cov, "test"),
            "min_len": Metric(4, MetricStatus.EXACT, cov, "test"),
        },
    )
    assert half_null_str.min_str_len == 4
    assert half_null_str.unique_pct == pytest.approx(50.0)
    assert half_null_str.unique_valid_pct == pytest.approx(100.0)


def test_ml_ready_target_awareness_and_none_unique(tmp_path):
    """ML-01: ml_ready respects explicit target column and guards unique_approx=None."""
    from zedda._ml_ready import _looks_good_message, compute_ml_readiness_score
    from zedda._models import (
        ColumnProfile,
        Coverage,
        DatasetProfile,
        Metric,
        MetricStatus,
    )

    cov = Coverage(rows_examined=100, rows_total=100)
    none_unique_col = ColumnProfile(
        name="label_x",
        type_str="int",
        metrics={"valid_count": Metric(100, MetricStatus.EXACT, cov, "test")},
    )
    assert isinstance(_looks_good_message(none_unique_col), str)

    df = pd.DataFrame(
        {
            "target_id": [f"item_{i}" for i in range(60)],
            "f1": [float(i) for i in range(60)],
            "f2": [i % 3 for i in range(60)],
        }
    )
    csv_path = tmp_path / "ml_target.csv"
    df.to_csv(csv_path, index=False)

    p = zd.scan(str(csv_path))
    without_target = compute_ml_readiness_score(p)
    assert "target_id" in without_target["drop_cols"]

    score, report = zd.ml_ready(str(csv_path), target="target_id", print_output=False)
    assert "target_id" not in report["drop_cols"]
    assert report["recommended_feature_count"] == 2
    assert isinstance(score, int)
