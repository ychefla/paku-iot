"""Unit tests for the MCP server's pure helpers (no network, no database)."""

from server import (authorize, bucket_minutes, command_applied, describe_command,
                    heatpump_breaches, sensor_breaches, validate_command)

TOKEN = "s3cret"


def test_authorize_path_token():
    assert authorize("/mcp/s3cret", None, TOKEN) == "/mcp"
    assert authorize("/mcp/s3cret/", None, TOKEN) == "/mcp"
    assert authorize("/mcp/wrong", None, TOKEN) is None
    assert authorize("/mcp/s3cret/extra", None, TOKEN) is None


def test_authorize_bearer():
    assert authorize("/mcp", "Bearer s3cret", TOKEN) == "/mcp"
    assert authorize("/mcp", "Bearer nope", TOKEN) is None
    assert authorize("/mcp", None, TOKEN) is None


def test_authorize_rejects_everything_without_token():
    assert authorize("/mcp/", None, "") is None
    assert authorize("/mcp", "Bearer ", "") is None
    assert authorize("/other", "Bearer s3cret", TOKEN) is None


def test_validate_command():
    assert validate_command(temperature=20.4) == ({"temperature": 20.5}, None)
    assert validate_command(power="on", mode="heat") == ({"power": "ON", "mode": "HEAT"}, None)
    assert validate_command(wide_vane="<>") == ({"wide_vane": "<>"}, None)
    assert validate_command(temperature=15)[1]
    assert validate_command(temperature="lämmin")[1]
    assert validate_command(fan="5")[1]
    assert validate_command()[1] == "nothing to change"


def test_command_applied():
    data = {"metrics": {"power": 1, "mode": "HEAT", "target_temp_c": 21.0, "fan": "AUTO"}}
    assert command_applied({"power": "ON", "temperature": 21.0}, data)
    assert not command_applied({"power": "OFF"}, data)
    assert not command_applied({"vane": "SWING"}, data)
    assert not command_applied({"mode": "HEAT"}, None)


def test_describe_command():
    assert describe_command({"power": "ON", "temperature": 21.5}) == "päälle, asetuslämpö 21,5 °C"
    assert describe_command({"mode": "HEAT", "fan": "QUIET"}) == "tila lämmitys, puhallin QUIET"


def test_sensor_breaches():
    row = {"site_id": "honkaranta", "device_id": "ruuvi_basement",
           "temp_avg_60min_c": 3.2, "temp_min_c": 5,
           "humidity_avg_60min_percent": 70, "humidity_max_percent": 80,
           "battery_avg_24h_v": None, "battery_min_v": 2.5,
           "minutes_since_seen": 1.5, "nodata_minutes": 120}
    breaches = sensor_breaches(row)
    assert [b["alert"] for b in breaches] == ["freeze risk"]
    assert breaches[0]["value"] == 3.2 and breaches[0]["limit"] == 5


def test_outdoor_override_never_breaches():
    row = {"temp_avg_60min_c": -30, "temp_min_c": -100,
           "humidity_avg_60min_percent": 99, "humidity_max_percent": 101}
    assert sensor_breaches(row) == []


def test_heatpump_breaches():
    row = {"site_id": "honkaranta", "device_id": "heatpump", "connected": 1, "power": 0,
           "room_temp_c": 10.0, "off_temp_min_c": 12, "minutes_since_seen": 2, "nodata_minutes": 15}
    assert [b["alert"] for b in heatpump_breaches(row)] == ["heat pump off and room getting cold"]
    row.update(power=1, connected=0, minutes_since_seen=40)
    assert [b["alert"] for b in heatpump_breaches(row)] == [
        "controller cannot reach heat pump (CN105)", "no data"]


def test_bucket_minutes():
    assert bucket_minutes(1) == 5
    assert bucket_minutes(24) == 10
    assert bucket_minutes(24 * 7) == 68
