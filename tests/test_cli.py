import array
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

from saleae_tools import binexport as be
from saleae_tools.cli import main


def _write(tmp_path, name, initial=0):
    p = tmp_path / name
    be.write_digital(
        p,
        be.DigitalExport(
            0, [be.DigitalChunk(initial, 0.0, 1e-6, array.array("d", [2e-7, 4e-7, 6e-7]))]
        ),
    )
    return p


def test_info_json(tmp_path, capsys):
    p = _write(tmp_path, "digital_0.bin")
    assert main(["info", "--json", str(p)]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert rows[0]["kind"] == "digital"
    assert rows[0]["num_transitions"] == 3


def test_info_text_and_analog(tmp_path, capsys):
    p = _write(tmp_path, "digital_0.bin")
    a = tmp_path / "analog_0.bin"
    be.write_analog(
        a, be.AnalogExport(0, [be.AnalogWaveform(0.0, 1e6, 1, array.array("f", [1.0]))])
    )
    assert main(["info", str(p), str(a)]) == 0
    out = capsys.readouterr().out
    assert "digital v0" in out and "analog v0" in out


def test_vcd_orders_by_channel(tmp_path, capsys):
    p10 = _write(tmp_path, "digital_10.bin", 1)
    p2 = _write(tmp_path, "digital_2.bin", 0)
    out = tmp_path / "o.vcd"
    assert main(["vcd", str(p10), str(p2), "-o", str(out)]) == 0
    text = out.read_text()
    assert text.index("digital_2") < text.index("digital_10")


def test_vcd_names_mismatch(tmp_path):
    p = _write(tmp_path, "digital_0.bin")
    assert main(["vcd", str(p), "-o", str(tmp_path / "o.vcd"), "--names", "a,b"]) == 2


def test_dump_limit(tmp_path, capsys):
    p = _write(tmp_path, "digital_0.bin")
    assert main(["dump", str(p), "-n", "2"]) == 0
    assert len(capsys.readouterr().out.splitlines()) == 2


def test_bad_file(tmp_path, capsys):
    p = tmp_path / "junk.bin"
    p.write_bytes(b"x" * 16)
    assert main(["info", str(p)]) == 1
    assert "error:" in capsys.readouterr().err


def test_capture_dry_run_orders_named_channels(capsys):
    assert (
        main(
            [
                "capture",
                "--dry-run",
                "--channels",
                "10,2-3",
                "--names",
                "cs_n,sclk,mosi",
                "--seconds",
                "0.01",
            ]
        )
        == 0
    )
    profile = json.loads(capsys.readouterr().out)
    assert profile["signals"] == {"cs_n": 10, "sclk": 2, "mosi": 3}
    assert profile["duration_s"] == 0.01


def test_profile_overrides(capsys):
    path = Path(__file__).parents[1] / "examples/icepi-uart.toml"
    assert main(["capture", "--dry-run", "--profile", str(path), "--seconds", "2"]) == 0
    profile = json.loads(capsys.readouterr().out)
    assert profile["duration_s"] == 2
    assert profile["analyzers"][0]["settings"]["Input Channel"] == 6


@pytest.mark.parametrize(
    "args",
    [
        ["--channels", "0,0"],
        ["--seconds", "nan"],
        ["--seconds", "-1"],
        ["--rate", "0"],
        ["--names", "one"],
        ["--threshold", "5"],
        ["--trigger", "missing"],
        ["--post", "0.2"],
        ["--trigger", "digital_0", "--seconds", "1"],
        ["--trigger", "digital_0", "--timeout", "0.01"],
        ["--profile", "examples/icepi-spi.toml", "--channels", "1,2"],
    ],
)
def test_capture_invalid_options(args, capsys):
    assert main(["capture", "--dry-run", *args]) == 1
    assert "error:" in capsys.readouterr().err


def test_offline_profile_needs_no_installed_packages():
    root = Path(__file__).parents[1]
    result = subprocess.run(
        [
            sys.executable,
            "-S",
            "-c",
            "import sys; sys.path.insert(0, 'src'); from saleae_tools.cli import main; "
            "raise SystemExit(main(['capture', '--profile', 'examples/icepi-spi.toml', '--dry-run']))",
        ],
        cwd=root,
        text=True,
        capture_output=True,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["analyzers"][0]["name"] == "SPI"


def test_timing_json(tmp_path, capsys):
    path = _write(tmp_path, "digital_0.bin")
    assert main(["timing", str(path)]) == 0
    result = json.loads(capsys.readouterr().out)[0]
    assert result["high_pulse"]["count"] == 1
    assert result["low_pulse"]["count"] == 1


# _write gives one 200ns high pulse, one 200ns low pulse, one 400ns rising
# period and an empty falling-period distribution.


def test_timing_without_bounds_omits_violations(tmp_path, capsys):
    path = _write(tmp_path, "digital_0.bin")
    assert main(["timing", str(path)]) == 0
    assert "violations" not in json.loads(capsys.readouterr().out)[0]


def test_timing_satisfied_bounds_exit_0(tmp_path, capsys):
    path = _write(tmp_path, "digital_0.bin")
    args = ["--min-high-pulse", "1e-9", "--max-high-pulse", "1e-3", "--max-rising-period", "1e-3"]
    assert main(["timing", str(path), *args]) == 0
    assert json.loads(capsys.readouterr().out)[0]["violations"] == []


@pytest.mark.parametrize(
    ("args", "distribution", "bound", "observed"),
    [
        (["--min-high-pulse", "1e-3"], "high_pulse", "min", 2e-7),
        (["--max-low-pulse", "1e-9"], "low_pulse", "max", 2e-7),
        # Nothing was measured, so the bound cannot be shown to hold.
        (["--min-falling-period", "1e-9"], "falling_period", "min", None),
    ],
)
def test_timing_violation_exits_1(tmp_path, capsys, args, distribution, bound, observed):
    path = _write(tmp_path, "digital_0.bin")
    assert main(["timing", str(path), *args]) == 1
    violations = json.loads(capsys.readouterr().out)[0]["violations"]
    assert len(violations) == 1
    assert violations[0]["distribution"] == distribution
    assert violations[0]["bound"] == bound
    assert violations[0]["observed_s"] == (None if observed is None else pytest.approx(observed))


def test_timing_aggregates_violations_across_files(tmp_path, capsys):
    ok = _write(tmp_path, "digital_0.bin")
    bad = tmp_path / "digital_1.bin"
    be.write_digital(
        bad,
        be.DigitalExport(0, [be.DigitalChunk(0, 0.0, 1e-6, array.array("d", [1e-7, 9e-7]))]),
    )
    assert main(["timing", str(ok), str(bad), "--max-high-pulse", "5e-7"]) == 1
    rows = json.loads(capsys.readouterr().out)
    assert rows[0]["violations"] == []
    assert rows[1]["violations"][0]["observed_s"] == pytest.approx(8e-7)


@pytest.mark.parametrize(
    "args",
    [
        # argparse reads "-1e-6" as an option, so the "=" form is required to
        # reach the validator at all; "-0.5" it does accept as a value.
        ["--min-high-pulse=-1e-6"],
        ["--min-high-pulse", "-0.5"],
        ["--min-high-pulse", "nan"],
        ["--max-low-pulse", "inf"],
        ["--min-rising-period", "2e-6", "--max-rising-period", "1e-6"],
    ],
)
def test_timing_bad_bounds_exit_2_before_reading_any_file(tmp_path, capsys, args):
    missing = tmp_path / "does-not-exist.bin"
    assert main(["timing", str(missing), *args]) == 2
    assert "error:" in capsys.readouterr().err


def test_trigger_override_and_timed_escape(capsys):
    args = ["capture", "--dry-run", "--profile", "examples/icepi-board.toml"]
    assert main([*args, "--trigger", "cs_n", "--edge", "falling", "--post", ".2"]) == 0
    profile = json.loads(capsys.readouterr().out)
    assert profile["trigger"]["signal"] == "cs_n"
    assert profile["trigger"]["edge"] == "falling"
    assert profile["trigger"]["post_trigger_s"] == 0.2
    assert main([*args, "--timed", "--seconds", ".1"]) == 0
    profile = json.loads(capsys.readouterr().out)
    assert profile["trigger"] is None
    assert profile["duration_s"] == 0.1


def test_board_helper_dry_run_does_not_create_results(tmp_path):
    result = subprocess.run(
        [
            sys.executable,
            "scripts/capture-board.py",
            "--dry-run",
            "--protocol",
            "spi",
            "--trigger",
            "cs_n",
            "--edge",
            "falling",
            "--output-root",
            str(tmp_path / "results"),
        ],
        text=True,
        capture_output=True,
    )
    assert result.returncode == 0, result.stderr
    profile = json.loads(result.stdout)
    assert profile["signals"]["cs_n"] == 3
    assert profile["trigger"]["edge"] == "falling"
    assert not (tmp_path / "results").exists()


def test_board_helper_forwards_only_explicit_trigger_flags(monkeypatch, tmp_path):
    script = Path(__file__).resolve().parents[1] / "scripts" / "capture-board.py"
    spec = importlib.util.spec_from_file_location("capture_board_under_test", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    captured = []

    def fake_main(argv):
        captured.append(argv)
        return 0

    monkeypatch.setattr(module, "slt_main", fake_main)

    monkeypatch.setattr(sys, "argv", ["capture-board.py", "--output-root", str(tmp_path / "unset")])
    assert module.main() == 0
    command = captured[0]
    for flag in ("--edge", "--pre", "--post", "--timeout", "--port"):
        assert flag not in command, f"unset {flag} must not override the profile"

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "capture-board.py",
            "--output-root",
            str(tmp_path / "explicit"),
            "--edge",
            "falling",
            "--pre",
            "0.02",
            "--post",
            "0.3",
            "--timeout",
            "45",
            "--port",
            "12345",
        ],
    )
    assert module.main() == 0
    command = captured[1]
    assert command[command.index("--edge") + 1] == "falling"
    assert command[command.index("--pre") + 1] == "0.02"
    assert command[command.index("--post") + 1] == "0.3"
    assert command[command.index("--timeout") + 1] == "45.0"
    assert command[command.index("--port") + 1] == "12345"


def _uart_file(tmp_path, data, baud=115200):
    from test_uart import _chunk

    p = tmp_path / "digital_6.bin"
    be.write_digital(p, be.DigitalExport(1, [_chunk(data, baud)]))
    return str(p)


def test_uart_expect_pass_and_fail(tmp_path, capsys):
    good = _uart_file(tmp_path, [0x55, 0x00, 0xFF] * 4)
    assert main(["uart", good, "--baud", "115200", "--expect", "55,00,ff", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["expect"]["matched"] is True
    bad = _uart_file(tmp_path, [0x55, 0x00, 0xFF, 0x55, 0x01, 0xFF])
    assert main(["uart", bad, "--baud", "115200", "--expect", "55,00,ff", "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["expect"]["mismatch_offset"] == 4
    assert main(["uart", bad, "--baud", "115200", "--expect", "55,00,ff"]) == 1
    assert "offset 4" in capsys.readouterr().out


def test_uart_baud_measure_and_tolerance(tmp_path, capsys):
    from test_uart import _chunk

    on = _uart_file(tmp_path, [0x55, 0x00, 0xFF] * 4)
    assert main(["uart", on, "--baud", "115200", "--json"]) == 0
    rep = json.loads(capsys.readouterr().out)
    assert rep["measured_bit_time_s"] == pytest.approx(1 / 115200)
    assert rep["measured_baud"] == pytest.approx(115200)
    assert rep["baud_error"] == pytest.approx(0, abs=1e-9)
    assert rep["worst_drift_bits"] == pytest.approx(0, abs=1e-9)
    assert rep["frames_excluded"] == 4

    fast_path = tmp_path / "digital_fast.bin"
    be.write_digital(
        fast_path,
        be.DigitalExport(1, [_chunk([0x55, 0x00, 0xFF] * 4, 115200, scale=1 / 1.03)]),
    )
    fast = str(fast_path)
    assert main(["uart", fast, "--baud", "115200", "--json"]) == 0
    rep = json.loads(capsys.readouterr().out)
    assert rep["measured_baud"] == pytest.approx(115200 * 1.03, rel=1e-6)
    assert rep["baud_error"] == pytest.approx(0.03, abs=1e-6)
    assert rep["worst_drift_bits"] == pytest.approx(0.285, abs=1e-6)
    assert main(["uart", fast, "--baud", "115200", "--baud-tolerance", "0.02"]) == 1
    assert main(["uart", fast, "--baud", "115200", "--baud-tolerance", "0.05"]) == 0
    assert main(["uart", fast, "--baud", "115200"]) == 0
    out = capsys.readouterr().out
    assert "+3.00%" in out and "0.285 bits" in out and "4 frames excluded" in out

    for bad in ("0", "-0.01", "nan"):
        assert main(["uart", fast, "--baud", "115200", "--baud-tolerance", bad]) == 2
        assert "baud-tolerance" in capsys.readouterr().err


def test_uart_baud_unmeasurable_and_exit_status(tmp_path, capsys):
    from test_uart import _chunk

    ff_path = tmp_path / "digital_ff.bin"
    be.write_digital(ff_path, be.DigitalExport(1, [_chunk([0xFF] * 6, 115200)]))
    ff = str(ff_path)
    assert main(["uart", ff, "--baud", "115200", "--json"]) == 0
    rep = json.loads(capsys.readouterr().out)
    assert rep["measured_baud"] is None and rep["worst_drift_bits"] is None
    assert rep["frames_excluded"] == 6
    assert main(["uart", ff, "--baud", "115200", "--baud-tolerance", "0.02"]) == 1
    capsys.readouterr()  # clear the text summary that run printed

    # A single frame still reports; exit status without the option is unchanged.
    single = _uart_file(tmp_path, [0x55])
    assert main(["uart", single, "--baud", "115200", "--json"]) == 0
    rep = json.loads(capsys.readouterr().out)
    assert rep["frames_excluded"] == 0
    assert rep["worst_drift_bits"] == pytest.approx(0, abs=1e-9)

    framing_path = tmp_path / "digital_fe.bin"
    be.write_digital(framing_path, be.DigitalExport(1, [_chunk([0x41], 115200, bad_stop=True)]))
    assert main(["uart", str(framing_path), "--baud", "115200"]) == 1
    assert main(["uart", single, "--baud", "115200", "--expect", "aa"]) == 1


def test_uart_baud_drift_wide_frame(tmp_path, capsys):
    from test_uart import _chunk

    p = tmp_path / "digital_wide.bin"
    be.write_digital(
        p,
        be.DigitalExport(
            1, [_chunk([0x55] * 4, 115200, parity="even", stop_bits=2, scale=1 / 1.03)]
        ),
    )
    assert (
        main(
            [
                "uart",
                str(p),
                "--baud",
                "115200",
                "--parity",
                "even",
                "--stop-bits",
                "2",
                "--json",
            ]
        )
        == 0
    )
    rep = json.loads(capsys.readouterr().out)
    # n_bits = 12, so the drift identity scales to (12 - 0.5) * 0.03.
    assert rep["worst_drift_bits"] == pytest.approx(11.5 * 0.03, abs=1e-6)


def test_uart_drift_mixed_rate_frames(tmp_path, capsys):
    from test_uart import _chunk

    p = tmp_path / "digital_mixed.bin"
    be.write_digital(
        p,
        be.DigitalExport(
            1,
            [_chunk([0x55], 115200, scale=0.97), _chunk([0x55], 115200, scale=1.03, start=1.0)],
        ),
    )
    assert main(["uart", str(p), "--baud", "115200", "--expect", "55", "--json"]) == 0
    rep = json.loads(capsys.readouterr().out)
    assert rep["frame_count"] == 2 and rep["frames_excluded"] == 0
    assert rep["expect"]["matched"] is True
    assert rep["baud_error"] == pytest.approx(0, abs=1e-9)
    assert rep["worst_drift_bits"] == pytest.approx(9.5 * (1 / 0.97 - 1), abs=1e-6)
    assert rep["worst_drift_bits"] == pytest.approx(0.294, abs=5e-4)
    assert rep["worst_drift_time_s"] == rep["frames"][0]["time_s"]
    assert main(["uart", str(p), "--baud", "115200"]) == 0
    assert "worst drift 0.294 bits" in capsys.readouterr().out
    assert main(["uart", str(p), "--baud", "115200", "--baud-tolerance", "0.02"]) == 0
    # The pooled error cancels; the worst frame alone fails the drift limit.
    assert main(["uart", str(p), "--baud", "115200", "--max-frame-drift", "0.2"]) == 1
    assert main(["uart", str(p), "--baud", "115200", "--max-frame-drift", "0.4"]) == 0


@pytest.mark.parametrize(("scale", "drift"), [(1.046, 0.418), (0.955, 0.448)])
def test_uart_max_frame_drift_sees_a_zero_frame_the_fit_used_to_drop(
    tmp_path, capsys, scale, drift
):
    from test_uart import _stream

    p = tmp_path / "digital_zero.bin"
    be.write_digital(
        p, be.DigitalExport(1, [_stream([(0x55, 1.0), (0x00, scale), (0x55, 1.0)], 115200)])
    )
    assert main(["uart", str(p), "--baud", "115200", "--json"]) == 0
    rep = json.loads(capsys.readouterr().out)
    assert rep["frames_excluded"] == 0
    assert rep["worst_drift_bits"] == pytest.approx(drift, abs=5e-4)
    assert rep["worst_drift_time_s"] == rep["frames"][1]["time_s"]
    assert main(["uart", str(p), "--baud", "115200", "--max-frame-drift", "0.2"]) == 1


def test_uart_max_frame_drift_unequal_frames_report_the_worst_time(tmp_path, capsys):
    from test_uart import _stream

    p = tmp_path / "digital_worst.bin"
    stream = [(0x55, 1.0), (0x00, 1.0), (0x55, 0.97), (0xFF, 1.0), (0x55, 1.0), (0x00, 1.0)]
    be.write_digital(p, be.DigitalExport(1, [_stream(stream, 115200)]))
    assert main(["uart", str(p), "--baud", "115200", "--max-frame-drift", "0.2", "--json"]) == 1
    rep = json.loads(capsys.readouterr().out)
    assert rep["frame_count"] == 6 and rep["frames_excluded"] == 1
    assert rep["worst_drift_bits"] == pytest.approx(0.294, abs=5e-4)
    # The third frame, after two on-rate frames of ten bits each and a two-bit lead-in.
    assert rep["worst_drift_time_s"] == pytest.approx(22 / 115200)
    assert rep["worst_drift_time_s"] == rep["frames"][2]["time_s"]


def test_uart_max_frame_drift_unmeasurable_frames(tmp_path, capsys):
    from test_uart import _stream

    on = tmp_path / "digital_on.bin"
    be.write_digital(
        on, be.DigitalExport(1, [_stream([(0x55, 1.0), (0x00, 1.0), (0xFF, 1.0)], 115200)])
    )
    assert main(["uart", str(on), "--baud", "115200", "--max-frame-drift", "0.2", "--json"]) == 0
    rep = json.loads(capsys.readouterr().out)
    assert rep["frames_excluded"] == 1 and rep["worst_drift_bits"] == pytest.approx(0, abs=1e-9)
    assert rep["worst_drift_time_s"] == rep["frames"][0]["time_s"]

    # Only frames without a measurable bit time: nothing to compare, so the check fails.
    ff = _uart_file(tmp_path, [0xFF] * 6)
    assert main(["uart", ff, "--baud", "115200", "--max-frame-drift", "0.2"]) == 1
    capsys.readouterr()  # the text summary that run printed
    assert main(["uart", ff, "--baud", "115200", "--json"]) == 0
    rep = json.loads(capsys.readouterr().out)
    assert rep["worst_drift_bits"] is None and rep["worst_drift_time_s"] is None


def test_uart_max_frame_drift_must_be_within_zero_and_half_a_bit(tmp_path, capsys):
    on = _uart_file(tmp_path, [0x55, 0x00, 0xFF])
    assert main(["uart", on, "--baud", "115200", "--max-frame-drift", "0.5"]) == 0
    missing = str(tmp_path / "missing.bin")
    for bad in ("0", "-0.1", "nan", "inf", "0.6"):
        assert main(["uart", on, "--baud", "115200", "--max-frame-drift", bad]) == 2
        assert "max-frame-drift" in capsys.readouterr().err
        # Refused before an export is read: not the missing file is reported.
        assert main(["uart", missing, "--baud", "115200", "--max-frame-drift", bad, "--json"]) == 2
        captured = capsys.readouterr()
        assert "max-frame-drift" in captured.err and captured.out == ""


def test_uart_bad_expect_and_no_expect(tmp_path, capsys):
    f = _uart_file(tmp_path, [0x41])
    assert main(["uart", f, "--baud", "115200"]) == 0
    assert main(["uart", f, "--baud", "115200", "--expect", "zz"]) == 2


@pytest.mark.parametrize("baud", ["nan", "inf", "1e400", "0", "-1"])
@pytest.mark.parametrize("extra", [[], ["--json"]])
def test_uart_baud_must_be_finite_and_positive(tmp_path, capsys, baud, extra):
    f = _uart_file(tmp_path, [0x55, 0x00, 0xFF])
    assert main(["uart", f, f"--baud={baud}", *extra]) == 2
    captured = capsys.readouterr()
    assert "error:" in captured.err and "baud" in captured.err
    assert captured.out == ""


def test_uart_export_that_cannot_be_read_exits_2(tmp_path, capsys):
    run = tmp_path / "run"
    run.mkdir()
    profile = str(Path(__file__).parents[1] / "examples/icepi-uart.toml")
    for args in (
        ["uart", str(tmp_path / "missing.bin"), "--baud", "115200"],
        ["uart", str(run), "--baud", "115200"],
        ["uart", str(run), "--profile", profile, "--analyzer", "uart_tx"],
    ):
        assert main(args) == 2, args
        captured = capsys.readouterr()
        assert captured.err.startswith("error:") and Path(args[1]).name in captured.err
        assert captured.out == ""


def _i2c_dir(tmp_path, bus_ops):
    from test_i2c import CHANNELS, _Bus

    bus = _Bus()
    for op in bus_ops:
        name, *rest = op
        getattr(bus, name)(*rest)
    d = tmp_path / "i2c"
    d.mkdir()
    for num, export in zip(CHANNELS, bus.exports(), strict=True):
        be.write_digital(d / f"digital_{num}.bin", export)
    return d, bus


def test_i2c_channels_files_json_and_expect(tmp_path, capsys):
    d, _ = _i2c_dir(
        tmp_path, [("start",), ("byte", 0x3C << 1, True), ("byte", 0x01, True), ("stop",)]
    )
    base = ["i2c", str(d), "--channels", "4,5"]
    assert main([*base, "--expect", "3c:w:01", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["transaction_count"] == 1 and out["expect"]["matched"] is True
    files = [str(d / f"digital_{n}.bin") for n in (4, 5)]
    assert main(["i2c", *files, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["transaction_count"] == 1


def test_i2c_expect_mismatch_bad_argument_and_file_count(tmp_path):
    d, _ = _i2c_dir(
        tmp_path, [("start",), ("byte", 0x3C << 1, True), ("byte", 0x01, True), ("stop",)]
    )
    base = ["i2c", str(d), "--channels", "4,5"]
    assert main([*base, "--expect", "3c:w:02"]) == 1
    assert main([*base, "--expect", "3c:x:01"]) == 2
    assert main(["i2c", str(d / "digital_4.bin")]) == 2
