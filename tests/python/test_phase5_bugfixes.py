from __future__ import annotations

import io
from contextlib import redirect_stdout
from types import SimpleNamespace

import pandas as pd
import pytest

import zedda as zd
from zedda._adapters.csv_adapter import CSVAdapter
from zedda._ask import _ask_pattern_a, _ask_pattern_b, _ask_pattern_d
from zedda._compat import legacy_to_profile_result
from zedda._format import format_num, render_shape_descriptor, render_sparkline_text
from zedda._ml_ready import compute_ml_readiness_score
from zedda._models import (
    ColumnProfile,
    Coverage,
    DatasetProfile,
    Metric,
    MetricStatus,
    ValidationStatus,
)
from zedda._warnings import detect_column_issues, get_fix_action
from zedda.report import _render_column_row, _render_warning_html


def test_parquet_datetime_and_categorical_fidelity(tmp_path):
    pq_path = tmp_path / "dt_cat.parquet"
    df = pd.DataFrame(
        {
            "dt": pd.to_datetime(
                ["2024-01-01", "2024-01-02", "2024-01-03", "2024-01-01"]
            ),
            "cat": pd.Categorical(["red", "green", "blue", "red"]),
        }
    )
    df.to_parquet(pq_path)

    prof = zd.scan(str(pq_path), print_output=False)
    dt_col = next(c for c in prof.columns if c.name == "dt")
    cat_col = next(c for c in prof.columns if c.name == "cat")

    assert dt_col.type_str == "datetime"
    assert dt_col.unique_exact == 3
    assert dt_col.min_str_len is None or dt_col.min_str_len == 0

    assert cat_col.type_str == "str"
    assert cat_col.unique_exact == 3
    assert set(cat_col.top_values) == {"red", "green", "blue"}


def test_sampled_overall_null_pct_and_csv_coverage(tmp_path):
    df = pd.DataFrame({"a": [None] * 50 + [1] * 50, "b": [None] * 50 + ["x"] * 50})
    prof = zd.scan(df, sample_size=20, print_output=False)
    assert prof.is_sampled is True
    assert prof.overall_null_pct == 100.0
    assert prof.columns[0].sum_status == MetricStatus.SAMPLED

    csv_p = tmp_path / "sample_cov.csv"
    csv_p.write_text(
        "x\n" + "\n".join(str(i) for i in range(200)) + "\n", encoding="utf-8"
    )
    ad_full = CSVAdapter(str(csv_p), is_sampled=True, sample_size=1000)
    ad_full.open()
    assert ad_full.is_sampled is False
    assert ad_full.coverage().coverage_fraction == pytest.approx(1.0)

    ad_sub = CSVAdapter(str(csv_p), is_sampled=True, sample_size=50)
    ad_sub.open()
    assert ad_sub.is_sampled is True
    assert ad_sub.coverage().row_count == 200
    assert ad_sub.coverage().coverage_fraction == pytest.approx(50 / 200)


def test_csv_trailing_blank_small_corr_and_whitespace_ints(tmp_path):
    trailing_csv = tmp_path / "trailing.csv"
    trailing_csv.write_text("a,b\n1,2\n3,4\n\n", encoding="utf-8")
    prof = zd.scan(str(trailing_csv), print_output=False)
    assert prof.num_rows == 2
    assert all(c.type_mismatch_count == 0 for c in prof.columns)

    small_csv = tmp_path / "small_scale.csv"
    small_csv.write_text(
        "x,y,ws\n1e-7,2e-7, 42\n2e-7,4e-7, 43\n3e-7,6e-7, 44\n", encoding="utf-8"
    )
    prof_small = zd.scan(str(small_csv), correlate=True, print_output=False)
    assert len(prof_small.correlations) >= 1
    assert prof_small.columns[0].top_values == ["1e-07", "2e-07", "3e-07"]
    assert prof_small.columns[2].type_str == "int"
    assert prof_small.columns[2].type_mismatch_count == 0


def test_dataframe_int_columns_and_csv_dialect_cache_isolation(tmp_path):
    df_non_str = pd.DataFrame([[1, 2], [3, 4]])
    prof_df = zd.scan(df_non_str, print_output=False)
    assert [c.name for c in prof_df.columns] == ["0", "1"]

    semi = tmp_path / "semi.csv"
    semi.write_text("a;b\n1;2\n3;4\n", encoding="utf-8")
    p1 = zd.scan(str(semi), delimiter=";", print_output=False)
    p2 = zd.scan(str(semi), print_output=False)
    assert p1.num_cols == 2 and p2.num_cols == 2


def test_compat_no_dummy_numeric_metrics_on_strings():
    fake_col = SimpleNamespace(
        name="label",
        type_str="str",
        null_count=0,
        valid_count=5,
        invalid_count=0,
        parse_error_count=0,
        mean=0.0,
        val_min=0.0,
        val_max=0.0,
        stddev=0.0,
        min_str_len=2,
        max_str_len=5,
        mean_str_len=3.5,
        unique_exact=3,
        unique_approx=3,
        exact_unique_valid=True,
    )
    fake_prof = SimpleNamespace(
        file_name="x.csv",
        num_rows=5,
        num_cols=1,
        is_sampled=False,
        columns=[fake_col],
    )
    prof = legacy_to_profile_result(fake_prof)
    col = prof.columns[0]
    assert col.mean is None and col.val_min is None and col.val_max is None


def test_compare_constant_vs_varying_and_eval_cdf_point_mass():
    df_a = pd.DataFrame({"x": [42.0] * 6})
    df_b = pd.DataFrame({"x": [10.0, 20.0, 30.0, 10.0, 20.0, 30.0]})
    res = zd.compare(df_a, df_b, print_output=False)
    shift = res["distribution_shift"][0]
    assert shift["ks_stat"] == pytest.approx(1.0)
    assert shift["wasserstein"] > 10.0


def test_clean_csv_preserves_parquet_dtypes_and_nan_audit_guard(tmp_path):
    csv_in = tmp_path / "nums.csv"
    pq_out = tmp_path / "nums_clean.parquet"
    csv_in.write_text(
        "a,b\n1,x\n2,x\n3,x\n4,x\n5,x\n6,x\n7,x\n8,x\n,x\n10,x\n",
        encoding="utf-8",
    )
    ret_df = zd.clean(str(csv_in), output=str(pq_out), dry_run=False, approved=True)
    assert pq_out.exists()
    written = pd.read_parquet(pq_out)
    assert pd.api.types.is_integer_dtype(written["a"])
    assert pd.api.types.is_integer_dtype(ret_df["a"])


def test_merge_empty_intersection_raises_and_validate_sampled_int64():
    df1 = pd.DataFrame({"a": [1, 2]})
    df2 = pd.DataFrame({"b": [3, 4]})
    with pytest.raises(zd.ZeddaError, match="No common columns"):
        zd.merge([df1, df2], policy="intersection")

    # Sampled profile must not PASS regex/allowed_values
    cov = Coverage(rows_examined=100, rows_total=100)
    big_col = ColumnProfile(
        name="big_id",
        type_str="int",
        metrics={
            "null_pct": Metric(
                value=0.0, status=MetricStatus.EXACT, coverage=cov, method="test"
            ),
            "valid_count": Metric(
                value=100, status=MetricStatus.EXACT, coverage=cov, method="test"
            ),
            "min": Metric(
                value=9007199254740993,
                status=MetricStatus.EXACT,
                coverage=cov,
                method="test",
            ),
            "max": Metric(
                value=9007199254740995,
                status=MetricStatus.EXACT,
                coverage=cov,
                method="test",
            ),
            "unique": Metric(
                value=100, status=MetricStatus.EXACT, coverage=cov, method="test"
            ),
        },
        is_pure_int64_val=True,
        exact_int_min_val=9007199254740993,
        exact_int_max_val=9007199254740995,
    )
    p_big = DatasetProfile(
        file_name="big.csv", num_rows=100, num_cols=1, columns=[big_col]
    )
    rep = zd.validate(None, rules={"big_id": {"max": 9007199254740994}}, profile=p_big)
    assert rep.columns[0].rule_results["max"].status == ValidationStatus.FAIL

    sampled_cov = Coverage(rows_examined=10, rows_total=100)
    s_col = ColumnProfile(
        name="flag",
        type_str="str",
        metrics={
            "null_pct": Metric(
                value=0.0,
                status=MetricStatus.SAMPLED,
                coverage=sampled_cov,
                method="test",
            ),
            "valid_count": Metric(
                value=10,
                status=MetricStatus.SAMPLED,
                coverage=sampled_cov,
                method="test",
            ),
            "unique": Metric(
                value=2,
                status=MetricStatus.SAMPLED,
                coverage=sampled_cov,
                method="test",
            ),
        },
        distinct_values_val=["A", "B"],
    )
    p_samp = DatasetProfile(
        file_name="s.csv", num_rows=100, num_cols=1, columns=[s_col]
    )
    rep_samp = zd.validate(
        None, rules={"flag": {"allowed_values": ["A", "B"]}}, profile=p_samp
    )
    assert (
        rep_samp.columns[0].rule_results["allowed_values"].status
        == ValidationStatus.INDETERMINATE
    )


def test_ask_direction_allnull_and_pattern_b_gates():
    df_ask = pd.DataFrame(
        {
            "mostly_clean": [1, 2, 3, 4, 5, 6, 7, 8, 9, 10],
            "half_null": [None] * 5 + [1] * 5,
        }
    )
    ans_less = zd.ask(
        df_ask, "which columns have less than 10% nulls?", print_output=False
    )
    assert "mostly_clean" in ans_less and "half_null" not in ans_less

    df_nullnum = pd.DataFrame(
        {"empty_num": pd.Series([None, None], dtype="float64"), "b": [1, 2]}
    )
    ans_num = zd.ask(df_nullnum, "what are the numeric columns?", print_output=False)
    assert "empty_num" in ans_num and "mean=N/A" in ans_num and "1.5000" in ans_num

    p_null_df = zd.scan(
        pd.DataFrame(
            {
                "transaction_id": list(range(10)),
                "amount": [1.0] * 10,
                "timestamp": ["2024-01-01"] * 10,
                "sparse": [None] * 9 + [1],
            }
        ),
        print_output=False,
    )
    ans_b, _, kw_b = _ask_pattern_b(p_null_df, "is this dataset good for fraud?")
    assert kw_b["verdict_yes"] is False and ans_b.startswith("No")
    assert _ask_pattern_a(p_null_df, "columns less than 5% nulls", "<df>") is not None
    assert _ask_pattern_d(p_null_df, "what type of dataset is this?") is None


def test_print_format_warnings_ml_ready_report_and_cli(tmp_path, monkeypatch):
    assert render_sparkline_text([1, 100, 0, 0, 0, 0, 0, 0])[0] != " "
    assert format_num(float("nan"), True) == "N/A"
    assert (
        render_shape_descriptor(
            SimpleNamespace(
                type_str="float",
                valid_count=0,
                unique_exact=0,
                unique_approx=0,
                null_pct=100.0,
            ),
            10,
        )
        == "All-Null"
    )

    # 4x multiplier outlier text & 1-row no duplicate id_like + constant drop
    out_col = SimpleNamespace(
        name="x",
        type_str="int",
        mean=10.0,
        val_min=1,
        val_max=600,
        unique_approx=5,
        null_pct=0.0,
        unique_pct=50.0,
        is_constant=False,
        total_count=5,
    )
    issues = detect_column_issues(out_col, None)
    action = get_fix_action(out_col, issues[0])
    assert "4x mean" in action["message"]

    one_row_col = SimpleNamespace(
        name="x1",
        type_str="int",
        mean=1.0,
        val_min=1,
        val_max=1,
        unique_approx=1,
        null_pct=0.0,
        unique_pct=100.0,
        is_constant=True,
        total_count=1,
    )
    one_row_issues = detect_column_issues(one_row_col, None)
    assert [i["type"] for i in one_row_issues] == ["constant"]

    # Missing target should penalize ml_ready
    clean_p = zd.scan(
        pd.DataFrame({"a": [1, 2, 3, 4], "b": [5, 6, 7, 8]}), print_output=False
    )
    ml_res = compute_ml_readiness_score(clean_p, target="nonexistent")
    assert ml_res["score"] < 100

    # report.py null_pct=None & modern warning categories
    html_warn = _render_warning_html(
        {"category": "high_nulls", "column": "col_a", "message": "75.0% nulls"}
    )
    assert "col_a" in html_warn
    row_html = _render_column_row(
        0,
        SimpleNamespace(
            name="c1",
            type_str="str",
            null_pct=None,
            mean=None,
            histogram_bins=[],
            is_constant=False,
            unique_approx=2,
            valid_count=0,
            total_count=0,
            top_values=[],
        ),
    )
    assert "N/A" in row_html

    # _profile_print must not show -1 on approximate/sampled numeric columns
    buf = io.StringIO()
    approx_cov = Coverage(rows_examined=50, rows_total=100)
    approx_col = ColumnProfile(
        name="num_approx",
        type_str="int",
        metrics={
            "null_pct": Metric(
                value=0.0,
                status=MetricStatus.SAMPLED,
                coverage=approx_cov,
                method="test",
            ),
            "valid_count": Metric(
                value=50,
                status=MetricStatus.SAMPLED,
                coverage=approx_cov,
                method="test",
            ),
            "unique": Metric(
                value=40,
                status=MetricStatus.APPROXIMATE,
                coverage=approx_cov,
                method="test",
            ),
            "mean": Metric(
                value=25.0,
                status=MetricStatus.SAMPLED,
                coverage=approx_cov,
                method="test",
            ),
            "min": Metric(
                value=1,
                status=MetricStatus.SAMPLED,
                coverage=approx_cov,
                method="test",
            ),
            "max": Metric(
                value=50,
                status=MetricStatus.SAMPLED,
                coverage=approx_cov,
                method="test",
            ),
            "std": Metric(
                value=10.0,
                status=MetricStatus.SAMPLED,
                coverage=approx_cov,
                method="test",
            ),
        },
    )
    approx_prof = DatasetProfile(
        file_name="s.csv",
        num_rows=100,
        num_cols=1,
        columns=[approx_col],
        overall_metrics={
            "null_pct": Metric(
                value=0.0,
                status=MetricStatus.SAMPLED,
                coverage=approx_cov,
                method="test",
            )
        },
    )
    from rich.console import Console
    import zedda._profile_print as pp_mod

    monkeypatch.setattr(pp_mod, "_console", Console(file=buf, force_terminal=False))
    with redirect_stdout(buf):
        pp_mod._print_report(approx_prof)
    printed = buf.getvalue()
    assert "-1" not in printed
    assert "40" in printed

    # cli.py --help lists run and failed --out exits 1
    from typer.testing import CliRunner
    from zedda.cli import app

    runner = CliRunner()
    help_res = runner.invoke(app, ["--help"])
    assert help_res.exit_code == 0
    assert "run" in help_res.output

    csv_p = tmp_path / "c.csv"
    csv_p.write_text("a,b\n1,2\n", encoding="utf-8")
    fail_out = runner.invoke(
        app, ["run", str(csv_p), "--out", str(tmp_path / "missing_dir" / "out.html")]
    )
    assert fail_out.exit_code == 1
    assert "Report saved" not in fail_out.output


def test_csv_adapter_explicit_encoding_override(tmp_path):
    from zedda._adapters.csv_adapter import CSVAdapter

    csv_bom = tmp_path / "bom.csv"
    csv_bom.write_bytes(b"\xef\xbb\xbfa,b\n1,2\n3,4\n")
    adapter = CSVAdapter(str(csv_bom), encoding="utf-8-sig")
    adapter.open()
    meta = adapter.coverage()
    assert meta.row_count == 2
    assert adapter._encoding == "utf-8-sig"
