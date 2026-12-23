"""Rate limits are waited out, and a throttled run replaces nothing."""
import sys

import pandas as pd
import pytest
import requests

from swp_planner.funddata import get_funds_data as D

URL = f"{D.MFAPI_BASE}/118617"


class Clock:
    def __init__(self):
        self.now, self.slept = 1000.0, []

    def monotonic(self):
        return self.now

    def sleep(self, s):
        self.slept.append(s)
        self.now += s


def _response(status, headers=None):
    r = requests.Response()
    r.status_code, r.url = status, URL
    r.headers.update(headers or {})
    return r


@pytest.fixture
def web(monkeypatch):
    clock, script, calls = Clock(), [], []
    monkeypatch.setattr(D, "time", clock)
    monkeypatch.setattr(D, "_mfapi_pacer", D._Pacer(D.MFAPI_INTERVAL))

    def get(url, timeout=None):
        calls.append(clock.now)
        out = script.pop(0) if len(script) > 1 else script[0]
        if isinstance(out, Exception):
            raise out
        return out
    monkeypatch.setattr(D._session, "get", get)
    return clock, script, calls


def test_requests_are_spaced(web):
    _, script, calls = web
    script.append(_response(200))
    for _ in range(4):
        D._get(URL)
    gaps = [b - a for a, b in zip(calls, calls[1:])]
    assert all(g >= D.MFAPI_INTERVAL - 1e-9 for g in gaps)


def test_a_429_is_waited_out_for_as_long_as_the_server_says(web):
    _, script, calls = web
    script += [_response(429, {"Retry-After": "17"}), _response(200)]
    assert D._get(URL).status_code == 200
    assert calls[1] - calls[0] >= 17


def test_429s_outlast_the_ordinary_retry_count(web):
    _, script, calls = web
    script += [_response(429)] * 5 + [_response(200)]
    assert D._get(URL).status_code == 200
    assert len(calls) == 6 > D.MAX_RETRIES


def test_endless_429s_do_give_up(web):
    _, script, calls = web
    script.append(_response(429))
    with pytest.raises(requests.HTTPError):
        D._get(URL)
    assert len(calls) == D.RATE_LIMIT_RETRIES + 1


def test_ordinary_errors_keep_the_short_retry(web):
    _, script, calls = web
    script.append(requests.ConnectionError("down"))
    with pytest.raises(requests.ConnectionError):
        D._get(URL)
    assert len(calls) == D.MAX_RETRIES


def _run_main(monkeypatch, tmp_path, outcome):
    src, out = tmp_path / "in.csv", tmp_path / "out.csv"
    pd.DataFrame({"Fund Type": ["Debt Scheme - Liquid Fund"] * 50,
                  "Fund Name": [f"F{i}" for i in range(50)],
                  "Fund Size": "", "AMFI Code": range(50)}).to_csv(src, index=False)
    out.write_text("last good run\n")
    wrote = []
    monkeypatch.setattr(D, "_load_amfi_master", lambda: None)
    monkeypatch.setattr(D, "get_rf_monthly", lambda: None)
    monkeypatch.setattr(D, "get_debt_benchmark_monthly", lambda s: None)
    monkeypatch.setattr(D, "get_nifty_monthly", lambda s: pd.Series(dtype=float))
    for state in ("_nav_db", "_navs_reach"):            # main() sets these
        monkeypatch.setattr(D, state, None)
    monkeypatch.setattr(D, "process_fund", outcome)
    monkeypatch.setattr(D, "_write_risk_free_rate", lambda *a: wrote.append(1))
    monkeypatch.setattr(sys, "argv", [
        "x", "--input", str(src), "--output", str(out),
        "--amfi-map", str(tmp_path / "none.csv")])
    return out, wrote


def test_a_throttled_run_leaves_the_last_good_file_and_config(
        monkeypatch, tmp_path):
    def outcome(row, amap):
        base = {k: row[k] for k in ("Fund Name", "Fund Type")}
        bad = int(row["AMFI Code"]) < 10
        return base, (f"{D.NETWORK_ERROR}429" if bad else None)
    out, wrote = _run_main(monkeypatch, tmp_path, outcome)
    with pytest.raises(SystemExit) as e:
        D.main()
    assert e.value.code == 1
    assert out.read_text() == "last good run\n"
    assert not wrote


def test_short_history_does_not_count_as_a_network_failure(
        monkeypatch, tmp_path):
    def outcome(row, amap):
        base = {k: row[k] for k in ("Fund Name", "Fund Type")}
        young = int(row["AMFI Code"]) < 10
        return base, ("Only 4 monthly return(s)" if young else None)
    out, wrote = _run_main(monkeypatch, tmp_path, outcome)
    D.main()
    assert len(pd.read_csv(out)) == 40
    assert wrote
