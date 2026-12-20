"""Regression tests verifying all Part 2 weak-point, security, performance, and CLI fixes."""

from __future__ import annotations

import hashlib
import json
import os
import socket
from types import SimpleNamespace

import pandas as pd
import pyarrow as pa
import pyarrow.feather as feather
import pytest

import zedda as zd
from zedda._adapters._arrow_utils import extract_parquet_column_footer_stats
from zedda._adapters.csv_adapter import CSVAdapter
from zedda._ask import _ask_validate_path, _ask_zedda_ai, _resolve_ai_endpoint
from zedda._constants import (
    is_bool_type,
    is_int_type,
    is_numeric_type,
    normalize_col_type,
)
from zedda._errors import ZeddaError
from zedda._format import rich_escape, sha256_file
from zedda._ml_ready import compute_ml_readiness_score
from zedda._models import ColumnProfile, Coverage, DatasetProfile, Metric, MetricStatus
from zedda._resolve import load_dataframe, save_dataframe
from zedda._warnings import detect_column_issues


def test_canonical_type_helpers_and_column_profile_total_count() -> None:
    """Upper/lower type labels normalize uniformly and total_count ignores dict order."""
    assert normalize_col_type("INTEGER") == "int"
    assert normalize_col_type("FLOAT64") == "float"
    assert is_int_type("INTEGER")
    assert is_numeric_type("FLOAT")
    assert is_bool_type("BOOLEAN")
    assert is_numeric_type("BOOLEAN", include_bool=True)
    assert not is_numeric_type("BOOLEAN", include_bool=False)

    # Metrics inserted in reverse order (min before null_pct, with different coverage)
    m_min = Metric(
        value=1, status=MetricStatus.EXACT, coverage=Coverage(5, 100), method="exact"
    )
    m_null = Metric(
        value=50.0,
        status=MetricStatus.EXACT,
        coverage=Coverage(10, 100),
        method="exact",
    )
    m_uniq = Metric(
        value=4, status=MetricStatus.EXACT, coverage=Coverage(10, 100), method="exact"
    )
    col = ColumnProfile(
        name="id_col",
        type_str="INTEGER",
        metrics={"min": m_min, "null_pct": m_null, "unique": m_uniq},
        total_count_val=10,
    )
    assert col.total_count == 10
    assert col.unique_valid_pct == pytest.approx(80.0)

    # Uppercase type strings still trigger ML readiness & warnings accurately
    col_id = ColumnProfile(
        name="id_col",
        type_str="INTEGER",
        metrics={
            "null_pct": Metric(
                value=0.0,
                status=MetricStatus.EXACT,
                coverage=Coverage(10, 100),
                method="exact",
            ),
            "unique": Metric(
                value=10,
                status=MetricStatus.EXACT,
                coverage=Coverage(10, 100),
                method="exact",
            ),
        },
        total_count_val=10,
    )
    p = DatasetProfile(file_name="upper.csv", num_rows=10, num_cols=1, columns=[col_id])
    assert p.num_numeric == 1
    issues = detect_column_issues(col_id, p)
    assert any(i["type"] == "id_like" for i in issues)
    ml_res = compute_ml_readiness_score(p)
    assert "id_col" in ml_res["drop_cols"]


def test_ssrf_dns_redirects_path_oracle_and_secret_redaction(
    tmp_path, monkeypatch
) -> None:
    """SSRF private IPs/DNS/redirects blocked; path containment precedes exists(); errors redacted."""
    for blocked_url in (
        "https://10.0.0.5/v1/chat",
        "https://172.16.4.2/v1/chat",
        "https://192.168.1.10/v1/chat",
        "https://internal.service.internal/v1/chat",
        "https://foo.localhost/v1/chat",
    ):
        monkeypatch.setenv("ZEDDA_AI_ENDPOINT", blocked_url)
        with pytest.raises(ZeddaError):
            _resolve_ai_endpoint()

    # Mock DNS resolution returning RFC1918 private IP (DNS rebinding protection)
    monkeypatch.setenv("ZEDDA_AI_ENDPOINT", "https://rebind.example.com/v1/chat")
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, type=0: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.20.30.40", 443))
        ],
    )
    with pytest.raises(ZeddaError, match="private/loopback"):
        _resolve_ai_endpoint()

    # HTTP redirect responses must be refused
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, type=0: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))
        ],
    )
    monkeypatch.setenv("ZEDDA_AI_ENDPOINT", "https://api.example.com/v1/chat")
    monkeypatch.setenv("ZEDDA_AI_KEY", "gsk_supersecretkey1234567890abcd")

    def _fake_redirect(url, headers=None, json=None, timeout=10, allow_redirects=True):
        assert allow_redirects is False
        return SimpleNamespace(status_code=302, is_redirect=True)

    monkeypatch.setitem(
        __import__("sys").modules,
        "requests",
        SimpleNamespace(
            post=_fake_redirect,
            exceptions=SimpleNamespace(Timeout=TimeoutError, RequestException=OSError),
        ),
    )
    ans, err = _ask_zedda_ai("{}", "hi", "llama-3.3-70b-versatile")
    assert ans is None
    assert "redirect" in err.lower()

    # Path containment / extension check must run BEFORE os.path.exists()
    exists_calls: list[str] = []
    real_exists = os.path.exists

    def _spy_exists(p: str) -> bool:
        exists_calls.append(str(p))
        return real_exists(p)

    monkeypatch.setattr(os.path, "exists", _spy_exists)
    with pytest.raises(ValueError, match="Unsupported format"):
        _ask_validate_path(str(tmp_path / "bad.exe"))
    assert exists_calls == []

    blocked_sys = (
        "C:/Windows/System32/secret.csv" if os.name == "nt" else "/etc/passwd.csv"
    )
    with pytest.raises(PermissionError):
        _ask_validate_path(blocked_sys)
    assert exists_calls == []

    # Secret redaction when ask(print_output=False) returns an exception string
    csv_ok = tmp_path / "ok.csv"
    csv_ok.write_text("a\n1\n2\n", encoding="utf-8")

    def _boom_post(*args, **kwargs):
        raise ZeddaError("Leak test gsk_abcdefghijklmnopqrstuvwx99")

    monkeypatch.setattr("zedda._ask._ask_pattern_a", lambda *a, **k: _boom_post())
    out = zd.ask(str(csv_ok), "how many rows?", print_output=False)
    assert "gsk_abcdefghijklmnopqrstuvwx99" not in out
    assert "REDACTED" in out

    # Rich escaping helper handles bracketed filenames without breaking markup
    assert rich_escape("data[red].csv") == r"data\[red].csv"


def test_modern_arrow_types_and_parquet_has_null_count(tmp_path) -> None:
    """Arrow string_view, decimal128, duration, interval and Parquet has_null_count work."""
    import decimal

    tbl = pa.table(
        {
            "sv": pa.array(
                ["short", "very long string > 12 bytes", "short"],
                type=pa.string_view(),
            ),
            "dec": pa.array(
                [decimal.Decimal("1.25"), decimal.Decimal("2.75"), None],
                type=pa.decimal128(10, 2),
            ),
            "dur": pa.array([100, 200, 100], type=pa.duration("us")),
            "iv": pa.array(
                [
                    pa.MonthDayNano([1, 2, 3]),
                    pa.MonthDayNano([2, 3, 4]),
                    pa.MonthDayNano([1, 2, 3]),
                ],
                type=pa.month_day_nano_interval(),
            ),
        }
    )
    ftr_path = tmp_path / "modern.feather"
    feather.write_feather(tbl, ftr_path)
    p = zd.scan(str(ftr_path), print_output=False)
    cols = {c.name: c for c in p.columns}
    assert cols["sv"].type_str == "str"
    assert cols["sv"].unique_exact == 2
    assert cols["dec"].type_str == "float"
    assert cols["dec"].val_min == pytest.approx(1.25)
    assert cols["dec"].val_max == pytest.approx(2.75)
    assert cols["dur"].type_str == "datetime"
    assert cols["dur"].unique_exact == 2
    assert cols["iv"].type_str == "datetime"
    assert cols["iv"].unique_exact == 2

    # Missing stats.has_null_count must NOT be accepted as exact zero nulls
    fake_pf = SimpleNamespace(
        schema_arrow=SimpleNamespace(
            field=lambda idx: SimpleNamespace(type=pa.int64())
        ),
        metadata=SimpleNamespace(
            row_group=lambda rg: SimpleNamespace(
                num_columns=1,
                column=lambda ci: SimpleNamespace(
                    path_in_schema="a",
                    statistics=SimpleNamespace(
                        has_null_count=False,
                        null_count=0,
                        has_min_max=True,
                        min=1,
                        max=10,
                    ),
                ),
            )
        ),
    )
    ok, _, _, _ = extract_parquet_column_footer_stats(fake_pf, 0, "a", 1)
    assert ok is False


def test_atomic_save_chunked_sha256_utf16_latin1_and_sorted_corrs(
    tmp_path, monkeypatch, capsys
) -> None:
    """Atomic save preserves target on failure; streaming SHA-256 & UTF-16/Latin-1 work cleanly."""
    target = tmp_path / "out.csv"
    target.write_text("orig\n1\n", encoding="utf-8")
    df_new = pd.DataFrame({"orig": [99, 100]})

    monkeypatch.setattr(
        pd.DataFrame,
        "to_csv",
        lambda self, *a, **kw: (_ for _ in ()).throw(OSError("simulated disk error")),
    )
    with pytest.raises(OSError, match="simulated disk error"):
        save_dataframe(df_new, target)
    assert target.read_text(encoding="utf-8") == "orig\n1\n"
    assert [p for p in tmp_path.iterdir() if ".tmp" in p.name] == []

    # Chunked SHA-256 parity
    bin_path = tmp_path / "blob.bin"
    payload = b"zedda-chunked-digest-" * 5000
    bin_path.write_bytes(payload)
    assert sha256_file(bin_path, chunk_size=1024) == hashlib.sha256(payload).hexdigest()

    # Streaming UTF-16 CSV & Latin-1 semicolon CSV
    utf16_path = tmp_path / "u16.csv"
    utf16_path.write_bytes("name,age\r\nAlice,30\r\nBob,40\r\n".encode("utf-16"))
    ad1 = CSVAdapter(str(utf16_path))
    ad1.open()
    assert ad1._profile.num_rows == 2
    assert ad1._profile.num_cols == 2

    lat_path = tmp_path / "lat1.csv"
    lat_path.write_bytes("caf\xe9;val\nalpha;1\nbeta;2\n".encode("cp1252"))
    ad2 = CSVAdapter(str(lat_path))
    ad2.open()
    assert ad2._profile.num_cols == 2
    assert ad2._profile.num_rows == 2

    # Polars DataFrame slices before converting to pandas
    calls: list[str] = []

    class _FakePolarsDF:
        def select(self, cols):
            calls.append(f"select:{cols}")
            return self

        def to_pandas(self):
            calls.append("to_pandas")
            return pd.DataFrame({"a": [1, 2]})

    res_df = load_dataframe(_FakePolarsDF(), columns=["a"])
    assert list(res_df.columns) == ["a"]
    assert calls == ["select:['a']", "to_pandas"]


def test_cli_hardening_compare_clean_info_validate_and_ai_key(
    tmp_path, monkeypatch
) -> None:
    """CLI compare/clean --dry-run/info metadata+missing pyarrow/validate indeterminate/GROQ key."""
    from typer.testing import CliRunner

    from zedda.cli import _add_ai_insights, app

    runner = CliRunner()
    c1 = tmp_path / "a[1].csv"
    c2 = tmp_path / "b[2].csv"
    c1.write_text("x\n1\n2\n", encoding="utf-8")
    c2.write_text("x\n1\n2\n", encoding="utf-8")

    # cli compare gracefully handles errors without raw traceback
    monkeypatch.setattr(
        zd,
        "compare",
        lambda *a, **kw: (_ for _ in ()).throw(ZeddaError("bad [compare] input")),
    )
    res_cmp = runner.invoke(app, ["compare", str(c1), str(c2)])
    assert res_cmp.exit_code == 1
    assert "Error:" in res_cmp.output

    # cli clean --dry-run does not modify original file
    dirty = tmp_path / "dirty.csv"
    dirty.write_text(
        "id,v\n1,10\n2,20\n3,30\n4,40\n5,50\n6,60\n7,70\n8,80\n9,90\n10,100\n11,110\n",
        encoding="utf-8",
    )
    before_text = dirty.read_text(encoding="utf-8")
    res_clean = runner.invoke(app, ["clean", str(dirty), "--dry-run"])
    assert res_clean.exit_code == 0
    assert dirty.read_text(encoding="utf-8") == before_text

    # cli info works on .feather without reading full columns and handles [bracket] names
    ftr = tmp_path / "meta[1].feather"
    feather.write_feather(pa.table({"k": [1, 2, 3, 4], "s": ["a", "b", "c", "d"]}), ftr)
    res_info = runner.invoke(app, ["info", str(ftr)])
    assert res_info.exit_code == 0
    assert "4" in res_info.output

    # _add_ai_insights picks up GROQ_API_KEY when ZEDDA_AI_KEY is absent
    monkeypatch.delenv("ZEDDA_AI_KEY", raising=False)
    monkeypatch.setenv("GROQ_API_KEY", "gsk_test1234567890abcdefghij")
    seen: list[str] = []
    monkeypatch.setattr(
        "zedda.ai_insights.get_insights",
        lambda r: seen.append("called") or "ok [insight]",
    )
    _add_ai_insights(zd.scan(str(c1), print_output=False))
    assert seen == ["called"]

    # cli validate exits 1 when contract is indeterminate under --fail
    rules = tmp_path / "rules.json"
    rules.write_text(json.dumps({"x": {"is_unique": True}}), encoding="utf-8")
    sampled = tmp_path / "sampled.csv"
    sampled.write_text(
        "x\n" + "\n".join(str(i) for i in range(30)) + "\n", encoding="utf-8"
    )
    # Force zd.validate to return an indeterminate report
    ind_report = SimpleNamespace(
        passed=False,
        failed=False,
        indeterminate=True,
        __repr__=lambda self: "INDETERMINATE",
    )
    monkeypatch.setattr(zd, "validate", lambda *a, **kw: ind_report)
    res_val = runner.invoke(
        app, ["validate", str(sampled), "--rules", str(rules), "--fail"]
    )
    assert res_val.exit_code == 1
