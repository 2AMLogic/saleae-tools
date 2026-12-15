"""``--profile`` on the offline decoders: each example TOML decodes a run directory."""

import array
import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from test_i2c import _Bus, _write_txn
from test_pinthrough import _dut as pin_through_dut
from test_spi import _signals as spi_signals
from test_syncserial import _signals as loader_signals
from test_uart import _chunk

from saleae_tools import binexport as be
from saleae_tools.cli import main
from saleae_tools.profile import load_profile

ROOT = Path(__file__).parents[1]
EXAMPLES = ROOT / "examples"
UART_DATA = [0x55, 0x00, 0xFF] * 4
# The SPI and UART channels of examples/icepi-board.toml, for generated profiles.
SIGNALS = {"sclk": 0, "mosi": 1, "miso": 2, "cs_n": 3, "uart_tx": 6, "uart_rx": 7}
UART_CHANNELS = {"Input Channel": "uart_tx"}
UART_SETTINGS = {"Bit Rate (Bits/s)": 115200}
SPI_CHANNELS = {"Clock": "sclk", "MOSI": "mosi", "MISO": "miso", "Enable": "cs_n"}
# The four Saleae "Clock State" / "Clock Phase" pairs, by SPI mode.
CLOCK_SETTINGS = {
    0: ("Clock is Low when inactive (CPOL = 0)", "Data is Valid on Clock Leading Edge (CPHA = 0)"),
    1: ("Clock is Low when inactive (CPOL = 0)", "Data is Valid on Clock Trailing Edge (CPHA = 1)"),
    2: ("Clock is High when inactive (CPOL = 1)", "Data is Valid on Clock Leading Edge (CPHA = 0)"),
    3: (
        "Clock is High when inactive (CPOL = 1)",
        "Data is Valid on Clock Trailing Edge (CPHA = 1)",
    ),
}


def _example(name: str) -> str:
    return str(EXAMPLES / name)


def _run_dir(path: Path, profile, **exports) -> Path:
    """A run directory holding each export on the channel the profile gives its name."""
    path.mkdir()
    for signal, export in exports.items():
        be.write_digital(path / f"digital_{profile.signals[signal]}.bin", export)
    return path


def _write_profile(path: Path, name: str, channels: dict[str, str], settings: dict) -> str:
    """A one-analyzer profile over the board's SPI/UART channel map."""
    lines = [
        "version = 1",
        "[signals]",
        *[f"{signal} = {channel}" for signal, channel in SIGNALS.items()],
        "[[analyzers]]",
        f'name = "{name}"',
        'label = "a"',
        "[analyzers.channels]",
        *[f"{json.dumps(k)} = {json.dumps(v)}" for k, v in channels.items()],
        "[analyzers.settings]",
        *[f"{json.dumps(k)} = {json.dumps(v)}" for k, v in settings.items()],
    ]
    path.write_text("\n".join(lines) + "\n")
    return str(path)


def _uart(data, **kw) -> be.DigitalExport:
    return be.DigitalExport(1, [_chunk(data, kw.pop("baud", 115200), **kw)])


def _uart_profile(tmp_path, settings) -> str:
    return _write_profile(
        tmp_path / "uart.toml", "Async Serial", UART_CHANNELS, {**UART_SETTINGS, **settings}
    )


def _uart_run(tmp_path, toml, data=UART_DATA, **kw) -> Path:
    return _run_dir(tmp_path / "run", load_profile(toml), uart_tx=_uart(data, **kw))


def _inverted(export: be.DigitalExport) -> be.DigitalExport:
    chunks = [replace(c, initial_state=1 - c.initial_state) for c in export.chunks]
    return be.DigitalExport(export.version, chunks)


def _spi_run(path, toml, signals, with_miso=True) -> Path:
    sclk, mosi, miso, cs_n = signals
    exports = {"sclk": sclk, "mosi": mosi, "cs_n": cs_n}
    if with_miso:
        exports["miso"] = miso
    return _run_dir(path, load_profile(toml), **exports)


def _loader_run(path, toml, signals) -> Path:
    clk, data, mode = signals
    return _run_dir(path, load_profile(toml), clk=clk, serial_data=data, mode=mode)


def _pin_through_run(path, toml, signals) -> Path:
    clk, inp, out, rst, *rest = signals
    exports = {"clk": clk, "ui_in_0": inp, "uo_out_0": out, "rst_n": rst}
    if rest:
        exports["ena"] = rest[0]
    return _run_dir(path, load_profile(toml), **exports)


def test_uart_profile_selects_between_two_analyzers(tmp_path, capsys):
    profile = load_profile(_example("icepi-uart.toml"))
    run = _run_dir(tmp_path / "run", profile, uart_tx=_uart(UART_DATA), uart_rx=_uart([0x41, 0x42]))
    base = ["uart", str(run), "--profile", _example("icepi-uart.toml")]
    assert main(base) == 2
    err = capsys.readouterr().err
    assert "--analyzer" in err and "uart_tx" in err and "uart_rx" in err
    assert main([*base, "--analyzer", "nope"]) == 2
    assert "nope" in capsys.readouterr().err
    for label, signal, data in (
        ("uart_tx", "uart_tx", "55 00 ff 55 00 ff 55 00 ff 55 00 ff"),
        ("uart_rx", "uart_rx", "41 42"),
    ):
        assert main([*base, "--analyzer", label, "--json"]) == 0
        rep = json.loads(capsys.readouterr().out)
        assert rep["bytes"] == data
        assert rep["baud"] == 115200
        assert rep["path"] == str(run / f"digital_{profile.signals[signal]}.bin")


def test_uart_profile_settings_and_explicit_flags_override_them(tmp_path):
    profile = load_profile(_example("icepi-uart.toml"))
    tail = ["--profile", _example("icepi-uart.toml"), "--analyzer", "uart_tx"]
    plain = _run_dir(tmp_path / "plain", profile, uart_tx=_uart(UART_DATA))
    assert main(["uart", str(plain), *tail, "--expect", "55,00,ff"]) == 0
    # The profile says 8N1 at 115200; an explicit flag wins over it.
    assert main(["uart", str(plain), *tail, "--parity", "even"]) == 1
    assert main(["uart", str(plain), *tail, "--stop-bits", "2"]) == 1
    slow = _run_dir(tmp_path / "slow", profile, uart_tx=_uart([0x41], baud=9600))
    assert main(["uart", str(slow), *tail]) == 1
    assert main(["uart", str(slow), *tail, "--baud", "9600"]) == 0
    even = _run_dir(tmp_path / "even", profile, uart_tx=_uart(UART_DATA, parity="even"))
    assert main(["uart", str(even), *tail]) == 1
    assert main(["uart", str(even), *tail, "--parity", "even"]) == 0


def test_uart_baud_is_required_unless_the_profile_supplies_it(tmp_path, capsys):
    plain = tmp_path / "digital_6.bin"
    be.write_digital(plain, _uart([0x41]))
    assert main(["uart", str(plain)]) == 2
    assert "--baud" in capsys.readouterr().err
    bare = _write_profile(tmp_path / "bare.toml", "Async Serial", UART_CHANNELS, {})
    run = _uart_run(tmp_path, bare, [0x41])
    assert main(["uart", str(run), "--profile", bare]) == 2
    assert "--baud" in capsys.readouterr().err
    assert main(["uart", str(run), "--profile", bare, "--baud", "115200", "--expect", "41"]) == 0


@pytest.mark.parametrize("baud", [1, 100_000_000])
def test_uart_profile_decodes_bit_rate_boundaries(tmp_path, baud):
    toml = _uart_profile(tmp_path, {"Bit Rate (Bits/s)": baud})
    run = _uart_run(tmp_path, toml, baud=baud)
    assert main(["uart", str(run), "--profile", toml, "--expect", "55,00,ff"]) == 0


@pytest.mark.parametrize(("rate", "baud"), [(115200.5, 115200), (100_000_001, 100_000_000)])
@pytest.mark.parametrize("override", [False, True], ids=["profile-rate", "explicit-override"])
def test_uart_profile_rejects_invalid_bit_rates(tmp_path, capsys, rate, baud, override):
    toml = _uart_profile(tmp_path, {"Bit Rate (Bits/s)": rate})
    run = _uart_run(tmp_path, toml, baud=baud)
    args = ["uart", str(run), "--profile", toml, "--expect", "55,00,ff"]
    if override:
        args.extend(["--baud", str(baud)])
    assert main(args) == 2
    assert "Bit Rate (Bits/s)" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("setting", "value"),
    [
        ("Bit Rate (Bits/s)", 0),
        ("Bit Rate (Bits/s)", "fast"),
        ("Parity Bit", "Mark Parity Bit"),
        ("Parity Bit", "No Parity Bit or Even Parity Bit"),
        ("Stop Bits", "1 Stop Bit (actually 2)"),
        ("Bits per Frame", "7 Bits per Transfer"),
        ("Bits per Frame", "8 Bits per Transfer (7 data bits)"),
        ("Significant Bit", "Most Significant Bit Sent First"),
        ("Significant Bit", "Least Significant Bit Sent Last"),
        ("Signal inversion", "Inverted"),
        ("Signal inversion", "Non Inverted (inverted)"),
        ("Mode", "RS232"),
        ("Mode", "Normal or RS232"),
    ],
)
def test_uart_profile_rejects_settings_the_decoder_cannot_apply(tmp_path, capsys, setting, value):
    toml = _uart_profile(tmp_path, {setting: value})
    run = _uart_run(tmp_path, toml)
    assert main(["uart", str(run), "--profile", toml]) == 2
    assert setting in capsys.readouterr().err


def test_uart_profile_maps_parity_and_stop_bits(tmp_path):
    toml = _uart_profile(tmp_path, {"Parity Bit": "Even Parity Bit", "Stop Bits": "2 Stop Bits"})
    run = _uart_run(tmp_path, toml, UART_DATA, parity="even", stop_bits=2)
    assert main(["uart", str(run), "--profile", toml, "--expect", "55,00,ff"]) == 0


def test_uart_stop_bits_override_a_recognised_profile_value(tmp_path, capsys):
    toml = _uart_profile(tmp_path, {"Stop Bits": "1.5 Stop Bits"})
    run = _uart_run(tmp_path, toml)
    args = ["uart", str(run), "--profile", toml, "--expect", "55,00,ff"]
    assert main(args) == 2
    error = capsys.readouterr().err
    assert "Stop Bits" in error and "1.5" in error
    assert main([*args, "--stop-bits", "1"]) == 0


def test_uart_stop_bits_override_still_rejects_a_malformed_profile_value(tmp_path, capsys):
    toml = _uart_profile(tmp_path, {"Stop Bits": "1.5 Stop Bits or 1 Stop Bit"})
    run = _uart_run(tmp_path, toml)
    assert main(["uart", str(run), "--profile", toml, "--stop-bits", "1"]) == 2
    assert "Stop Bits" in capsys.readouterr().err


@pytest.mark.parametrize("profile_name", ["icepi-spi.toml", "icepi-board.toml"])
def test_spi_profile_decodes_run_directory(tmp_path, capsys, profile_name):
    toml = _example(profile_name)
    run = _spi_run(tmp_path / "run", toml, spi_signals([([0x9F, 0x00, 0xA5], [0x12, 0x34, 0xFF])]))
    base = ["spi", str(run), "--profile", toml]
    assert main([*base, "--expect", "9f,00,a5", "--expect-miso", "12,34,ff", "--json"]) == 0
    rep = json.loads(capsys.readouterr().out)
    assert rep["mode"] == 0 and rep["transactions"][0]["miso"] == [0x12, 0x34, 0xFF]
    assert main([*base, "--expect", "9f,00,a6"]) == 1


@pytest.mark.parametrize(
    ("signals", "flag", "expect"),
    [
        (spi_signals([([0x9F, 0x00, 0xA5], [0] * 3)], mode=1), ["--mode", "1"], "9f,00,a5"),
        (spi_signals([([0x01, 0x80], [0, 0])], msb_first=False), ["--lsb-first"], "01,80"),
    ],
)
def test_spi_profile_cli_flags_override_its_settings(tmp_path, signals, flag, expect):
    # The profile says mode 0, MSB first; this capture only decodes with the flag.
    toml = _example("icepi-spi.toml")
    run = _spi_run(tmp_path / "run", toml, signals)
    base = ["spi", str(run), "--profile", toml, "--expect", expect]
    assert main(base) == 1
    assert main([*base, *flag]) == 0


def test_spi_profile_bits_and_its_cli_override(tmp_path, capsys):
    toml = _example("icepi-spi.toml")
    wide = _spi_run(tmp_path / "run", toml, spi_signals([([0xBEEF], [0x1234])], bits=16))
    assert main(["spi", str(wide), "--profile", toml, "--json"]) == 0
    # 8 bits per transfer, as the profile says, splits the 16-bit word.
    rep = json.loads(capsys.readouterr().out)
    assert rep["transactions"][0]["mosi"] == [0xBE, 0xEF]
    assert main(["spi", str(wide), "--profile", toml, "--bits", "16", "--expect", "beef"]) == 0


@pytest.mark.parametrize(("bits", "word"), [(1, 1), (64, 0x800000000000009F)])
def test_spi_profile_decodes_transfer_width_boundaries(tmp_path, bits, word):
    toml = _write_profile(
        tmp_path / "spi.toml",
        "SPI",
        SPI_CHANNELS,
        {"Bits per Transfer": f"{bits} Bits per Transfer"},
    )
    run = _spi_run(tmp_path / "run", toml, spi_signals([([word], [0])], bits=bits))
    assert main(["spi", str(run), "--profile", toml, "--expect", f"{word:x}"]) == 0


@pytest.mark.parametrize("override", [None, 8], ids=["profile-width", "explicit-override"])
def test_spi_profile_rejects_out_of_range_transfer_width(tmp_path, capsys, override):
    toml = _write_profile(
        tmp_path / "spi.toml", "SPI", SPI_CHANNELS, {"Bits per Transfer": "65 Bits per Transfer"}
    )
    bits = 65 if override is None else override
    run = _spi_run(tmp_path / "run", toml, spi_signals([([0x9F], [0])], bits=bits))
    args = ["spi", str(run), "--profile", toml, "--expect", "9f"]
    if override is not None:
        args.extend(["--bits", str(override)])
    assert main(args) == 2
    assert "unrecognised Bits per Transfer '65 Bits per Transfer'" in capsys.readouterr().err


@pytest.mark.parametrize("mode", [0, 1, 2, 3])
@pytest.mark.parametrize("annotated", [True, False], ids=["annotated", "plain"])
def test_spi_profile_maps_clock_state_and_phase_to_mode(tmp_path, capsys, mode, annotated):
    state, phase = CLOCK_SETTINGS[mode]
    if not annotated:
        state, phase = state.split(" (")[0], phase.split(" (")[0]
    channels = {k: v for k, v in SPI_CHANNELS.items() if k != "MISO"}
    toml = _write_profile(
        tmp_path / "spi.toml", "SPI", channels, {"Clock State": state, "Clock Phase": phase}
    )
    # No MISO in the analyzer, so the capture's MISO channel is left alone.
    run = _spi_run(
        tmp_path / "run", toml, spi_signals([([0x9F, 0x00, 0xA5], [0x12, 0x34, 0x56])], mode=mode)
    )
    assert main(["spi", str(run), "--profile", toml, "--expect", "9f,00,a5", "--json"]) == 0
    rep = json.loads(capsys.readouterr().out)
    assert rep["mode"] == mode and rep["transactions"][0]["miso"] is None
    if mode:  # an explicit --mode 0 beats the profile's mode; 0 is not read as "unset"
        assert main(["spi", str(run), "--profile", toml, "--mode", "0", "--json"]) in (0, 1)
        assert json.loads(capsys.readouterr().out)["mode"] == 0


def test_spi_profile_maps_bit_order_width_and_enable_polarity(tmp_path):
    toml = _write_profile(
        tmp_path / "spi.toml",
        "SPI",
        SPI_CHANNELS,
        {
            "Significant Bit": "Least Significant Bit First",
            "Bits per Transfer": "16 Bits per Transfer",
            "Enable Line": "Enable line is Active High",
        },
    )
    sclk, mosi, miso, cs_n = spi_signals([([0xBEEF], [0x1234])], bits=16, msb_first=False)
    run = _run_dir(
        tmp_path / "run", load_profile(toml), sclk=sclk, mosi=mosi, miso=miso, cs_n=_inverted(cs_n)
    )
    assert (
        main(["spi", str(run), "--profile", toml, "--expect", "beef", "--expect-miso", "1234"]) == 0
    )


@pytest.mark.parametrize(
    ("setting", "value"),
    [
        ("Clock State", "Clock toggles when inactive (CPOL = 0)"),
        ("Clock State", "Clock is Low when inactive (CPOL = 1)"),
        ("Clock State", "Clock is High when inactive (CPOL = 0)"),
        ("Clock Phase", "Data is Valid on Both Edges (CPHA = 0)"),
        ("Clock Phase", "Data is Valid on Clock Leading Edge (CPHA = 1)"),
        ("Clock Phase", "Data is Valid on Clock Trailing Edge (CPHA = 0)"),
        ("Bits per Transfer", "8 Bits"),
        ("Bits per Transfer", "8 Bits per Transfer (16 bits)"),
        ("Significant Bit", "LSB First"),
        ("Significant Bit", "Most Significant Bit Last"),
        ("Enable Line", "Active Low"),
        ("Enable Line", "Enable line is Active Low or High"),
    ],
)
def test_spi_profile_rejects_unrecognised_setting_values(tmp_path, capsys, setting, value):
    toml = _write_profile(tmp_path / "spi.toml", "SPI", SPI_CHANNELS, {setting: value})
    run = _spi_run(tmp_path / "run", toml, spi_signals([([0x9F], [0x00])]))
    assert main(["spi", str(run), "--profile", toml]) == 2
    assert setting in capsys.readouterr().err


def test_spi_profile_without_a_miso_capture_decodes_mosi_only(tmp_path):
    toml = _example("icepi-spi.toml")
    run = _spi_run(tmp_path / "run", toml, spi_signals([([0x9F], [0x00])]), with_miso=False)
    assert main(["spi", str(run), "--profile", toml, "--expect", "9f"]) == 0
    assert main(["spi", str(run), "--profile", toml, "--expect-miso", "00"]) == 2


@pytest.mark.parametrize("profile_name", ["icepi-i2c.toml", "icepi-board.toml"])
def test_i2c_profile_decodes_run_directory(tmp_path, capsys, profile_name):
    toml = _example(profile_name)
    bus = _Bus()
    _write_txn(bus, 0x3C, [0x01, 0x02, 0x03])
    scl, sda = bus.exports()
    run = _run_dir(tmp_path / "run", load_profile(toml), scl=scl, sda=sda)
    base = ["i2c", str(run), "--profile", toml]
    assert main([*base, "--expect", "3c:w:01,02,03", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["transaction_count"] == 1 and out["expect"]["matched"] is True
    assert main([*base, "--expect", "3c:w:01,02,04"]) == 1


def test_syncserial_profile_resolves_the_loader_signals(tmp_path, capsys):
    toml = _example("icepi-loader.toml")
    run = _loader_run(tmp_path / "run", toml, loader_signals([[0xA5A5, 0x1234]]))
    base = ["syncserial", str(run), "--profile", toml]
    assert main([*base, "--expect", "a5a5,1234", "--json"]) == 0
    rep = json.loads(capsys.readouterr().out)
    assert rep["bits"] == 16 and rep["edge"] == "rising"
    assert main([*base, "--expect", "a5a5,1235"]) == 1
    # Edge and word width are not in the TOML; the flags keep their defaults.
    falling = _loader_run(tmp_path / "falling", toml, loader_signals([[0xBEEF]], edge="falling"))
    base = ["syncserial", str(falling), "--profile", toml, "--expect", "beef"]
    assert main(base) == 1
    assert main([*base, "--edge", "falling"]) == 0
    narrow = _loader_run(tmp_path / "narrow", toml, loader_signals([[0x9F, 0xA5]], bits=8))
    base = ["syncserial", str(narrow), "--profile", toml, "--expect", "9f,a5"]
    assert main(base) == 1
    assert main([*base, "--bits", "8"]) == 0


def test_pin_through_profile_resolves_the_stage_1_signals(tmp_path, capsys):
    toml = _example("icepi-pin-through.toml")
    inputs = [1, 0, 1, 1, 0, 1, 0]
    run = _pin_through_run(tmp_path / "run", toml, pin_through_dut(inputs, enable=[1] * 7))
    base = ["pin-through", str(run), "--profile", toml]
    assert main([*base, "--json"]) == 0
    rep = json.loads(capsys.readouterr().out)
    assert rep["passed"] is True and rep["enable_active_high"] is True
    assert rep["active_edges"] == 7 and rep["tracking_checks"] == 6 and rep["reset_checks"] == 0
    assert main([*base, "--latency", "2"]) == 1
    capsys.readouterr()
    # A profile that names ena requires its export.
    bare = _pin_through_run(tmp_path / "bare", toml, pin_through_dut(inputs, latency=2))
    assert main(["pin-through", str(bare), "--profile", toml]) == 2
    assert "digital_9.bin" in capsys.readouterr().err

    ungated = tmp_path / "ungated.toml"
    ungated.write_text("version = 1\n[signals]\nclk = 12\nui_in_0 = 11\nuo_out_0 = 15\nrst_n = 8\n")
    bare_args = ["pin-through", str(bare), "--profile", str(ungated)]
    assert main([*bare_args, "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["enable_active_high"] is None
    assert main([*bare_args, "--latency", "2"]) == 0
    # The board profile names the input wire serial_data, so it cannot pin through.
    assert main(["pin-through", str(run), "--profile", _example("icepi-board.toml")]) == 2
    assert "ui_in_0" in capsys.readouterr().err


def test_profile_decode_rejects_conflicting_arguments(tmp_path, capsys):
    board = _example("icepi-board.toml")
    run = tmp_path / "run"
    run.mkdir()
    for verb, channels in (
        ("spi", "0,1,2,3"),
        ("syncserial", "12,11,10"),
        ("i2c", "4,5"),
        ("pin-through", "12,11,15,8"),
    ):
        for profile_arg, channels_arg in ((board, channels), (board, ""), ("", channels)):
            assert main([verb, str(run), "--profile", profile_arg, "--channels", channels_arg]) == 2
            error = capsys.readouterr().err
            assert "--profile" in error and "--channels" in error
        files = [str(tmp_path / f"digital_{n}.bin") for n in range(3)]
        assert main([verb, *files, "--profile", board]) == 2
        assert "run directory" in capsys.readouterr().err
    uart = tmp_path / "digital_6.bin"
    be.write_digital(uart, _uart([0x41]))
    assert main(["uart", str(uart), "--baud", "115200", "--analyzer", ""]) == 2
    assert "--profile" in capsys.readouterr().err
    uart_profile = _example("icepi-uart.toml")
    assert main(["uart", str(uart), "--profile", uart_profile, "--analyzer", "uart_tx"]) == 2
    assert "run directory" in capsys.readouterr().err
    assert main(["spi", str(tmp_path / "missing"), "--profile", board]) == 2
    assert "run directory" in capsys.readouterr().err


def test_profile_decode_rejects_missing_or_unreadable_profiles(tmp_path, capsys):
    run = tmp_path / "run"
    run.mkdir()
    assert main(["i2c", str(run), "--profile", str(tmp_path / "missing.toml")]) == 2
    assert "missing.toml" in capsys.readouterr().err
    broken = tmp_path / "broken.toml"
    broken.write_text("version = 1\n[signals\n")
    assert main(["i2c", str(run), "--profile", str(broken)]) == 2
    assert main(["spi", str(run), "--profile", _example("icepi-uart.toml")]) == 2
    assert "SPI" in capsys.readouterr().err
    assert (
        main(["uart", str(run), "--profile", _example("icepi-spi.toml"), "--analyzer", "spi"]) == 2
    )
    assert "Async Serial" in capsys.readouterr().err
    assert (
        main(["uart", str(run), "--profile", _example("icepi-board.toml"), "--analyzer", "spi"])
        == 2
    )
    assert "spi" in capsys.readouterr().err


def test_profile_analyzer_needs_its_channels(tmp_path, capsys):
    run = tmp_path / "run"
    run.mkdir()
    toml = _write_profile(tmp_path / "spi.toml", "SPI", {"Clock": "sclk", "MOSI": "mosi"}, {})
    assert main(["spi", str(run), "--profile", toml]) == 2
    assert "Enable" in capsys.readouterr().err
    toml = _write_profile(tmp_path / "uart.toml", "Async Serial", {}, UART_SETTINGS)
    assert main(["uart", str(run), "--profile", toml]) == 2
    assert "Input Channel" in capsys.readouterr().err
    # A signal name typed into [analyzers.settings] instead of [analyzers.channels].
    toml = _write_profile(tmp_path / "i2c.toml", "I2C", {"SCL": "sclk"}, {"SDA": "mosi"})
    assert main(["i2c", str(run), "--profile", toml]) == 2
    assert "SDA" in capsys.readouterr().err
    # The loader has no analyzer; a profile without its signals cannot decode.
    assert main(["syncserial", str(run), "--profile", _example("icepi-pin-through.toml")]) == 2
    assert "serial_data" in capsys.readouterr().err


def test_profile_decode_needs_no_installed_packages(tmp_path):
    idle = be.DigitalExport(1, [be.DigitalChunk(1, 0.0, 1e-3, array.array("d"), 1e6)])
    run = _run_dir(tmp_path / "run", load_profile(_example("icepi-i2c.toml")), scl=idle, sda=idle)
    result = subprocess.run(
        [
            sys.executable,
            "-S",
            "-c",
            "import sys; sys.path.insert(0, 'src'); from saleae_tools.cli import main; "
            "raise SystemExit(main(['i2c', sys.argv[1], '--profile', "
            "'examples/icepi-i2c.toml', '--json']))",
            str(run),
        ],
        cwd=ROOT,
        text=True,
        capture_output=True,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["transaction_count"] == 0
