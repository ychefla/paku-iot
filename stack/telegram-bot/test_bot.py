"""Unit tests for the Telegram bot's parsing and formatting (no network)."""

from bot import command_applied, describe_command, format_status, parse_message


def test_ignores_unrelated_messages():
    assert parse_message("hei") is None
    assert parse_message("") is None


def test_status_and_help():
    assert parse_message("/ilp").kind == "status"
    assert parse_message("/ilp@paku_iot_bot").kind == "status"
    assert parse_message("ilp").kind == "status"
    assert parse_message("/start").kind == "help"
    assert parse_message("/ilp jotain").kind == "help"


def test_power():
    assert parse_message("/ilp päälle").command == {"power": "ON"}
    assert parse_message("/ilp paalle").command == {"power": "ON"}
    assert parse_message("/ilp POIS").command == {"power": "OFF"}


def test_temperature():
    assert parse_message("/ilp 21").command == {"temperature": 21.0}
    assert parse_message("/ilp 20,5").command == {"temperature": 20.5}
    assert parse_message("/ilp 20.4").command == {"temperature": 20.5}
    assert parse_message("/ilp 10").kind == "error"
    assert parse_message("/ilp 32").kind == "error"


def test_mode_and_fan():
    assert parse_message("/ilp tila lämmitys").command == {"mode": "HEAT"}
    assert parse_message("/ilp tila jaahdytys").command == {"mode": "COOL"}
    assert parse_message("/ilp tila sauna").kind == "error"
    assert parse_message("/ilp puhallin hiljainen").command == {"fan": "QUIET"}
    assert parse_message("/ilp puhallin 5").kind == "error"


def test_format_status_running():
    data = {"metrics": {"connected": 1, "power": 1, "mode": "HEAT", "target_temp_c": 21,
                        "room_temp_c": 19.5, "fan": "AUTO", "operating": 1, "compressor_hz": 32}}
    text = format_status("honkaranta", data, received_at=100, now=112)
    assert "Honkaranta ILP" in text
    assert "PÄÄLLÄ · lämmitys" in text
    assert "Asetus 21 °C · huone 19,5 °C" in text
    assert "kompressori 32 Hz (käy)" in text
    assert "12 s sitten" in text


def test_format_status_disconnected_and_stale():
    text = format_status("honkaranta", {"metrics": {"connected": 0}}, received_at=0, now=900)
    assert "ei saa yhteyttä" in text
    assert "15 min vanha" in text
    assert "ei ole tullut dataa" in format_status("honkaranta", None, None, 0)


def test_describe_command():
    assert describe_command({"power": "ON"}) == "päälle"
    assert describe_command({"temperature": 20.5}) == "asetuslämpö 20,5 °C"
    assert describe_command({"mode": "HEAT"}) == "tila lämmitys"


def test_command_applied():
    old = {"metrics": {"power": 0, "target_temp_c": 25, "mode": "HEAT", "fan": "AUTO"}}
    new = {"metrics": {"power": 1, "target_temp_c": 21, "mode": "COOL", "fan": "QUIET"}}
    for cmd in ({"power": "ON"}, {"temperature": 21.0}, {"mode": "COOL"}, {"fan": "QUIET"}):
        assert not command_applied(cmd, old)
        assert command_applied(cmd, new)
    assert command_applied({"power": "OFF"}, old)
    assert not command_applied({"power": "ON"}, None)
