"""Regression tests for data truthfulness, cross-module alignment, and edge cases."""

from __future__ import annotations

import io
import json
import re
from pathlib import Path

import pandas as pd
import pytest
from rich.console import Console
from typer.testing import CliRunner

import zedda as zd
from zedda._clean_executor import apply_cleaning_fixes
from zedda._format import render_shape_descriptor
from zedda._models import MetricStatus, ValidationStatus
from zedda.cli import app


def test_int64_sum_overflow_never_claims_exact():
    df = pd.DataFrame({"big": [2**62, 2**62]})
    p = zd.scan(df)
    col = p.columns[0]
    assert col.is_pure_int64 is True
    assert col.exact_int_sum_overflowed_val is True
    assert col.exact_int_sum is None
    assert col.sum_status != MetricStatus.EXACT
    assert col.sum != 2**62


def test_exact_null_count_preserved_without_rounding_drift():
    df = pd.DataFrame({"x": [1.0] * 99_999 + [None]})
    p = zd.scan(df)
    col = p.columns[0]
    assert col.null_count == 1
    assert col.non_null_count == 99_999


def test_clean_string_column_with_rounded_null_pct_does_not_crash(tmp_path: Path):
    rows = 50_000
    nulls = 2_506
    csv_path = tmp_path / "str_round.csv"
    with open(csv_path, "w", encoding="utf-8") as f:
        f.write("s,b\n")
        for i in range(rows):
            s_val = "" if i < nulls else f"cat_{i % 5}"
            f.write(f"{s_val},{i % 3}\n")

    out_path = tmp_path / "out.csv"
    df_out = zd.clean(str(csv_path), output=str(out_path), dry_run=False, approved=True)
    assert len(df_out) == rows
    assert int(df_out["s"].isna().sum()) == 0


def test_clean_plan_and_executor_agree_with_warnings_on_id_like_string():
    df = pd.DataFrame(
        {
            "uid": [f"user_{i:04d}" for i in range(100)],
            "val": [i % 3 for i in range(100)],
        }
    )
    p = zd.scan(df)
    w_actions = {w["column"]: w["action_type"] for w in zd.collect_warnings(p)}
    plan_ops = {
        c.column: c.operation for c in zd.clean.generate_plan(p).proposed_changes
    }
    _, exec_actions, dropped = apply_cleaning_fixes(df.copy(), p, 2)

    assert w_actions["uid"] == "drop"
    assert plan_ops["uid"] == "drop"
    assert "uid" in dropped
    assert any(a["column"] == "uid" and a["action"] == "drop" for a in exec_actions)


def test_clean_computes_score_after_without_pyarrow(tmp_path: Path, monkeypatch):
    src = tmp_path / "dirty.csv"
    src.write_text(
        "id,val\n"
        + "\n".join(f"{i}," if i % 4 == 0 else f"{i},{i}" for i in range(40)),
        encoding="utf-8",
    )
    out = tmp_path / "clean.csv"

    import zedda._resolve as resolve_mod

    def _no_pyarrow():
        raise zd.ZeddaError("pyarrow disabled for test")

    monkeypatch.setattr(resolve_mod, "require_pyarrow", _no_pyarrow)
    zd.clean(str(src), output=str(out), dry_run=False, approved=True)

    audit = json.loads((tmp_path / "clean.audit.json").read_text(encoding="utf-8"))
    assert audit["score_after"] > audit["score_before"]


def test_render_shape_descriptor_no_hardcoded_binary_labels_for_non_01():
    p = zd.scan(pd.DataFrame({"score": [1, 4]}))
    shape = render_shape_descriptor(p.columns[0], p.num_rows)
    assert "0:" not in shape
    assert "1:" not in shape


def test_profile_and_report_preserve_fractional_int_mean(tmp_path: Path):
    csv_p = tmp_path / "mean_test.csv"
    html_p = tmp_path / "mean_test.html"
    pd.DataFrame({"score": [1, 4], "name": ["a", "b"]}).to_csv(csv_p, index=False)

    buf = io.StringIO()
    orig = zd._profile_print._console
    zd._profile_print._console = Console(file=buf, force_terminal=False, width=120)
    try:
        zd.profile(str(csv_p))
    finally:
        zd._profile_print._console = orig
    assert "2.5" in buf.getvalue()

    zd.report(str(csv_p), output=str(html_p))
    html = html_p.read_text(encoding="utf-8")
    means = re.findall(r'<td class="col-mean">(.*?)</td>', html)
    assert means[0] == "2.50"


def test_validate_str_len_on_numeric_and_all_null_is_indeterminate(tmp_path: Path):
    df = pd.DataFrame({"age": [10, 20, 30]})
    vr_num = zd.validate(df, rules={"age": {"min_str_len": 3, "max_str_len": 5}})
    assert (
        vr_num.columns[0].rule_results["min_str_len"].status
        == ValidationStatus.INDETERMINATE
    )
    assert (
        vr_num.columns[0].rule_results["max_str_len"].status
        == ValidationStatus.INDETERMINATE
    )

    csv_an = tmp_path / "allnull.csv"
    csv_an.write_text("empty,ok\n,1\n,2\n,3\n", encoding="utf-8")
    vr_an = zd.validate(
        str(csv_an), rules={"empty": {"min_str_len": 3, "max_str_len": 5}}
    )
    assert (
        vr_an.columns[0].rule_results["min_str_len"].status
        == ValidationStatus.INDETERMINATE
    )
    assert (
        vr_an.columns[0].rule_results["max_str_len"].status
        == ValidationStatus.INDETERMINATE
    )


def test_validate_sampled_profile_is_indeterminate_when_sample_passes_but_fail_if_breached():
    df = pd.DataFrame({"a": list(range(1000)) + [999999]})
    p_samp = zd.scan(df, sample_size=100)

    vr_pass_sample = zd.validate(
        None, profile=p_samp, rules={"a": {"max": 200, "max_null_pct": 0.0}}
    )
    assert vr_pass_sample.indeterminate
    assert not vr_pass_sample.passed
    assert (
        vr_pass_sample.columns[0].rule_results["max"].status
        == ValidationStatus.INDETERMINATE
    )
    assert (
        vr_pass_sample.columns[0].rule_results["max_null_pct"].status
        == ValidationStatus.INDETERMINATE
    )

    vr_fail_sample = zd.validate(None, profile=p_samp, rules={"a": {"max": 50}})
    assert vr_fail_sample.failed
    assert vr_fail_sample.columns[0].rule_results["max"].status == ValidationStatus.FAIL


def test_to_json_serializes_structured_correlations():
    df = pd.DataFrame({"x": [1, 2, 3, 4, 5], "y": [2, 4, 6, 8, 10]})
    p = zd.scan(df, correlate=True)
    parsed = json.loads(p.to_json())
    assert len(parsed["correlations"]) == 1
    corr = parsed["correlations"][0]
    assert isinstance(corr, dict)
    assert corr["col_a"] == "x"
    assert corr["col_b"] == "y"
    assert corr["r"] == pytest.approx(1.0)


def test_cli_info_on_parquet_uses_metadata_row_count(tmp_path: Path):
    pq_p = tmp_path / "sample.parquet"
    pd.DataFrame({"a": [1, 2, 3], "b": ["x", "y", "z"]}).to_parquet(pq_p, index=False)
    runner = CliRunner()
    res = runner.invoke(app, ["info", str(pq_p)])
    assert res.exit_code == 0
    assert "3" in res.stdout


def test_cpp_all_null_is_constant_false_and_csv_top_values_capped(tmp_path: Path):
    csv_p = tmp_path / "edge.csv"
    lines = ["empty,cat\n"] + [f",val_{i}\n" for i in range(150)]
    csv_p.write_text("".join(lines), encoding="utf-8")

    cpp_prof = zd.fasteda_core.profile(
        str(csv_p), False, False, 1000, False, ord(","), ord('"'), 0, "auto"
    )
    empty_col = cpp_prof.columns[0]
    cat_col = cpp_prof.columns[1]
    assert empty_col.is_constant is False
    assert len(cat_col.top_values) == 100
    assert cat_col.distinct_overflowed is True


def test_sampled_parquet_null_count_uses_footer_override(tmp_path: Path):
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")

    pq_p = tmp_path / "sampled_footer.parquet"
    df = pd.DataFrame({"a": [1.0, None] * 1000})
    pq.write_table(pa.Table.from_pandas(df), pq_p, row_group_size=100)

    p = zd.scan(str(pq_p), sample_size=200)
    col = p.columns[0]
    assert p.is_sampled is True
    assert col.null_pct == pytest.approx(50.0)
    assert col.null_count == 1000
    assert col.non_null_count == 1000
