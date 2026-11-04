from contextlib import nullcontext
from datetime import datetime
from functools import partial
import json
from pathlib import Path
import time
from types import SimpleNamespace

import pytest

from weather_tracker import cli
from weather_tracker.readings import Reading
from weather_tracker.sources import ParseError, parse_forecast, parse_nws
from test_sheets import MemorySheet, TARGETS, readings


def test_retries_continue_and_report_success(browser, monkeypatch, capsys):
    calls = {}
    waits = []
    instants = [datetime.fromisoformat(value) for value in ("2026-10-25T06:00:03-04:00", "2026-10-25T06:00:08-04:00")]
    clock = iter(instants)
    monkeypatch.setattr(cli, "datetime", SimpleNamespace(now=lambda timezone: next(clock)))

    def source(page, name, targets):
        calls[name] = calls.get(name, 0) + 1
        if name == "weather.com" and calls[name] == 1 or name == "WTAE":
            raise TimeoutError("provider detail")
        if name == "NWS":
            raise ParseError("Summary absent")
        return next(result for result in readings() if result.source == name)

    monkeypatch.setattr(cli, "collect_source", source)
    with browser.new_context() as context:
        results = cli.collect_all(context, TARGETS, sleep=waits.append, jitter=lambda: 0.25)
    assert [result.source for result in results if result.available] == ["weather.com", "AccuWeather"]
    assert [result.observed_at for result in results if result.available] == instants
    assert calls == {"weather.com": 2, "AccuWeather": 1, "WTAE": 3, "NWS": 2}
    assert waits == [2.25, 2.25, 8.25, 2.25]
    output = capsys.readouterr().out
    assert "weather.com: ok" in output
    assert "AccuWeather: ok" in output
    assert "WTAE: failed" in output
    assert "provider detail" not in output


@pytest.mark.parametrize("state, expected, message", [
    ("new", 0, "Date rows created or updated"),
    ("present", 0, "all collected values already present"),
    ("failed", 1, "every source failed"),
    ("unavailable", 1, "Could not open or update spreadsheet"),
])
def test_collect_command_exit_codes(monkeypatch, capsys, tmp_path, state, expected, message):
    monkeypatch.chdir(tmp_path)
    sheet = MemorySheet()
    results = readings()
    if state == "present":
        cli.update_sheet(sheet, "test", "Daily", TARGETS, results)
    if state == "failed":
        results = [Reading("NWS", TARGETS.observed_at, {}, "Unavailable")]
    sheet.fail = state == "unavailable"
    monkeypatch.setenv("GOOGLE_SHEET_ID", "test")
    monkeypatch.setenv("GOOGLE_SHEET_TAB", "Daily")
    monkeypatch.setattr(cli.auth, "credentials", lambda: object())
    monkeypatch.setattr(cli, "Targets", lambda instant: TARGETS)
    monkeypatch.setattr(cli, "_collect_isolated", lambda *args, **kwargs: results)

    class Service:
        def spreadsheets(self):
            return sheet

    monkeypatch.setattr(cli, "build", lambda *args, **kwargs: nullcontext(Service()))
    assert cli.main(["collect"]) == expected
    output = capsys.readouterr()
    assert message in output.out + output.err
    assert "private provider detail" not in output.err
    if expected == 1:
        assert sheet.rows == []


def _stalled_capture_worker(connection, source, targets, headed, evidence, *, stall):
    """Use real browser parsing/evidence, but simulate a driver that never returns."""
    def fixture_source(page, name, dates):
        page.context.route("**/*", lambda route: route.abort())
        fixture = "weather" if name == "weather.com" else "nws"
        page.set_content((Path(__file__).parent / "fixtures" / f"{fixture}.html").read_text())
        reading = parse_nws(page, dates) if name == "NWS" else parse_forecast(page, name, dates)
        if name == "weather.com":
            if stall == "screenshot":
                page.screenshot = lambda **kwargs: time.sleep(3600)
            else:
                page.close = lambda **kwargs: time.sleep(3600)
        return reading

    cli.collect_source = fixture_source
    cli._source_worker(connection, source, targets, headed, evidence)


@pytest.mark.parametrize("stall", ["screenshot", "cleanup"])
def test_hung_capture_keeps_readings_collects_next_site_and_updates_sheet(monkeypatch, tmp_path, capsys, stall):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GOOGLE_SHEET_ID", "test")
    monkeypatch.setenv("GOOGLE_SHEET_TAB", "Daily")
    monkeypatch.setattr(cli.auth, "credentials", lambda: object())
    monkeypatch.setattr(cli, "Targets", lambda instant: TARGETS)
    monkeypatch.setattr(cli, "URLS", {name: cli.URLS[name] for name in ("weather.com", "NWS")})
    monkeypatch.setattr(cli, "_source_worker", partial(_stalled_capture_worker, stall=stall))
    monkeypatch.setattr(cli, "CAPTURE_TIMEOUT", 5)
    sheet = MemorySheet()
    cli.update_sheet(sheet, "test", "Daily", TARGETS, readings())
    # Preserve existing cells while allowing the previously blank dates to fill.
    sheet.rows[2][1] = {"userEnteredValue": {"numberValue": 99}, "formattedValue": "99"}
    sheet.rows[2][3] = {}
    sheet.rows[1][28] = {}
    monkeypatch.setattr(cli, "build", lambda *args, **kwargs: nullcontext(SimpleNamespace(spreadsheets=lambda: sheet)))
    assert cli.main(["collect"]) == 0
    assert sheet.values(2)[1] == 99
    assert sheet.values(2)[3] == 47
    assert sheet.values(1)[28:32] == [63, 17, 39, 4]
    manifest, = tmp_path.glob(".amp/in/artifacts/collections/*/*/manifest.json")
    data = json.loads(manifest.read_text())["sources"]
    weather = data["weather.com"]["attempts"][0]
    assert weather["days"]["2026-10-26"]["low_f"] == "47"
    assert set(weather["screenshots"]) == (set() if stall == "screenshot" else {"page", "2026-10-26", "2026-10-30"})
    assert any("exceeded 5 seconds" in message for message in weather["capture_errors"])
    nws = data["NWS"]["attempts"][0]
    assert nws["capture_errors"] == []
    assert (manifest.parent / nws["screenshots"]["climate-report"]).read_bytes().startswith(b"\x89PNG")
    output = capsys.readouterr().out
    assert "continuing with saved readings" in output
    assert "weather.com: ok" in output and "NWS: ok" in output
    assert "Date rows created or updated" in output


def test_auth_command_never_prints_token(monkeypatch, tmp_path, capsys):
    path = tmp_path / "token"
    path.write_text("do-not-print")
    monkeypatch.setattr(cli.auth, "authorize", lambda: path)
    assert cli.main(["auth"]) == 0
    output = capsys.readouterr().out
    assert str(path) in output
    assert "do-not-print" not in output
