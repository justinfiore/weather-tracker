from datetime import datetime

import pytest

from weather_tracker.readings import Targets
from weather_tracker.sources import URLS, ParseError, collect_source, parse_forecast, parse_nws

TARGETS = Targets(datetime.fromisoformat("2026-10-25T06:00:00-04:00"))


@pytest.mark.parametrize("source, fixture, expected", [
    ("weather.com", "weather", ("70", "47", "71", "48")),
    ("AccuWeather", "accuweather", ("72", "47", "72", "51")),
    ("WTAE", "wtae", ("69", "40", "70", "48")),
])
def test_saved_rendered_forecasts(page, fixture_html, source, fixture, expected):
    page.set_content(fixture_html(fixture))
    result = parse_forecast(page, source, TARGETS)
    assert result.error is None
    assert result.observed_at == TARGETS.observed_at
    assert tuple(str(temp.f) for day in result.days.values() for temp in (day.high, day.low)) == expected
    assert all(temp.native_unit == "F" for day in result.days.values() for temp in (day.high, day.low))


@pytest.mark.parametrize("menu", ["Settings", "Overflow Menu Horizontal More"])
@pytest.mark.parametrize("unit, expected", [("F", (70, 47, 71, 48)), ("C", (158, 117, 160, 118))])
@pytest.mark.parametrize("cold_menu", [False, True])
def test_weather_collection_opens_settings_to_confirm_native_unit(page, fixture_html, menu, unit, expected, cold_menu):
    html = fixture_html("weather").replace('role="radio"', 'role="radio" hidden')
    if unit == "C":
        html = html.replace('aria-checked="true"', 'aria-checked="false"', 1)
        html = html.replace('aria-checked="false" title="Metric', 'aria-checked="true" title="Metric', 1)
    # Live Weather.com can render the rows and button before the menu handles
    # clicks. The first click then leaves aria-expanded=false and no unit shown.
    cold_click = "if (!this.ready) { this.ready = true; return; }" if cold_menu else ""
    html += f"""<button data-testid="header-settings-button" aria-expanded="false" onclick="{cold_click}
        const expanded = this.getAttribute('aria-expanded') !== 'true';
        this.setAttribute('aria-expanded', expanded);
        document.querySelectorAll('[role=radio]').forEach(el => el.hidden = !expanded)">{menu}</button>"""
    page.route(URLS["weather.com"], lambda route: route.fulfill(body=html, content_type="text/html"))
    reading = collect_source(page, "weather.com", TARGETS)
    assert reading.error is None
    assert tuple(temp.f for day in reading.days.values() for temp in (day.high, day.low)) == expected
    assert all(temp.native_unit == unit for day in reading.days.values() for temp in (day.high, day.low))


def test_accuweather_missing_plus_five_keeps_tomorrow(page, fixture_html):
    page.set_content(fixture_html("accuweather"))
    # The fifth card is October 29, not October 30. Removing October 30
    # must not make the adapter substitute the fifth card's temperatures.
    page.locator('.daily-forecast-card').filter(has=page.locator('.sub', has_text='10/30')).evaluate('(e) => e.remove()')
    result = parse_forecast(page, "AccuWeather", TARGETS)
    assert result.days[TARGETS.tomorrow].high.f == 72
    assert not result.days[TARGETS.five_day].available
    assert "2026-10-30" in result.error


@pytest.mark.parametrize("high, low, expected", [
    ("63", "39", (63, 17, 39, 4)),
    ("79R", "53", (79, 26, 53, 12)),
    ("63", "-5R", (63, 17, -5, -21)),
])
def test_nws_summary_date_and_observed_not_record_values(page, fixture_html, high, low, expected):
    html = fixture_html("nws").replace("63&nbsp;", high + "&nbsp;", 1).replace("39&nbsp;", low + "&nbsp;", 1)
    page.set_content(html)
    result = parse_nws(page, TARGETS)
    day = result.days[TARGETS.previous]
    assert result.error is None
    assert (day.high.f, day.high.c, day.low.f, day.low.c) == expected
    later = Targets(datetime.fromisoformat("2026-10-26T06:00:00-04:00"))
    stale = parse_nws(page, later)
    assert not stale.available
    assert "2026-10-25" in stale.error


def test_wrong_location_is_not_used(page, fixture_html):
    page.set_content(fixture_html("weather").replace("Pittsburgh, Pennsylvania", "Philadelphia, Pennsylvania"))
    with pytest.raises(ParseError, match="location"):
        parse_forecast(page, "weather.com", TARGETS)


def test_weather_month_rollover_uses_dated_labels(page, fixture_html):
    page.set_content(fixture_html("weather"))
    targets = Targets(datetime.fromisoformat("2026-10-31T06:00:00-04:00"))
    result = parse_forecast(page, "weather.com", targets)
    assert result.error is None
    assert (result.days[targets.tomorrow].high.f, result.days[targets.tomorrow].low.f) == (71, 56)
    assert (result.days[targets.five_day].high.f, result.days[targets.five_day].low.f) == (63, 45)
