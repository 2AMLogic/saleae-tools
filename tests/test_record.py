"""``--record``: a stage check appends its settings and verdict to a completed run's run.json."""

import array
import errno
import hashlib
import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import pytest
from test_i2c import _Bus, _write_txn
from test_pinthrough import _dut as pin_through_dut
from test_profile_decode import SPI_CHANNELS, _write_profile
from test_spi import _signals as spi_signals
from test_syncserial import _signals as loader_signals
from test_uart import _chunk

from saleae_tools import __version__, session
from saleae_tools import binexport as be
from saleae_tools import manifest as recording
from saleae_tools.cli import main
from saleae_tools.manifest import Recorder
from saleae_tools.profile import load_profile

ROOT = Path(__file__).parents[1]
EXAMPLES = ROOT / "examples"
UART = str(EXAMPLES / "icepi-uart.toml")
UART_ARGS = ["--profile", UART, "--analyzer", "uart_tx"]
IDLE = be.DigitalExport(1, [be.DigitalChunk(1, 0.0, 1e-3, array.array("d"), 1e6)])
LOCK_FILE = ".run.json.lock"  # what concurrent --record processes lock; see manifest._exclusive


@pytest.fixture
def completed_run(tmp_path, mock_bench):
    """Run directories written by the real session code around synthetic exports."""
    capture = mock_bench.capture

    def make(toml, name="run", **exports) -> Path:
        profile = load_profile(toml)
        by_channel = {profile.signals[signal]: export for signal, export in exports.items()}

        def export_raw_data_binary(*, directory, digital_channels, analog_channels):
            for channel in digital_channels:
                path = Path(directory) / f"digital_{channel}.bin"
                be.write_digital(path, by_channel.get(channel, IDLE))

        def export_data_table(*, filepath, analyzers):
            Path(filepath).write_text("name,type,start_time,duration,data\n")

        capture.export_raw_data_binary.side_effect = export_raw_data_binary
        capture.export_data_table.side_effect = export_data_table
        manifest = session.run_session(profile, tmp_path / name, note="synthetic stage check")
        assert manifest["schema_version"] == 1 and manifest["status"] == "complete"
        assert "checks" not in manifest
        return tmp_path / name

    return make


def _manifest(run: Path) -> dict:
    return json.loads((run / "run.json").read_text())


def _uart_run(completed_run, data=(0x55, 0x00, 0xFF) * 4) -> Path:
    return completed_run(UART, uart_tx=be.DigitalExport(1, [_chunk(list(data), 115200)]))


def _spi(run_factory, toml=str(EXAMPLES / "icepi-spi.toml")) -> Path:
    sclk, mosi, miso, cs_n = spi_signals([([0x9F, 0x00, 0xA5], [0x12, 0x34, 0xFF])])
    return run_factory(toml, sclk=sclk, mosi=mosi, miso=miso, cs_n=cs_n)


def _loader(run_factory, toml) -> Path:
    clk, data, mode = loader_signals([[0xA5A5, 0x1234]])
    return run_factory(toml, clk=clk, serial_data=data, mode=mode)


def _i2c(run_factory, toml) -> Path:
    bus = _Bus()
    _write_txn(bus, 0x3C, [0x01, 0x02, 0x03])
    scl, sda = bus.exports()
    return run_factory(toml, scl=scl, sda=sda)


def _pin_through(run_factory, toml) -> Path:
    clk, inp, out, rst, ena = pin_through_dut([1, 0, 1, 1, 0, 1, 0], enable=[1] * 7)
    return run_factory(toml, clk=clk, ui_in_0=inp, uo_out_0=out, rst_n=rst, ena=ena)


def test_record_keeps_a_pass_and_a_fail_beside_the_artifact_hashes(completed_run, capsys):
    run = _uart_run(completed_run)
    before = _manifest(run)
    base = ["uart", str(run), *UART_ARGS, "--record"]
    assert main([*base, "--expect", "55,00,ff"]) == 0
    assert "recorded uart check (passed)" in capsys.readouterr().err
    assert main([*base, "--expect", "55,00,fe", "--json"]) == 1
    printed = capsys.readouterr()
    # stdout is still exactly the report; the note about the record goes to stderr.
    assert json.loads(printed.out)["expect"]["matched"] is False
    assert "recorded uart check (failed)" in printed.err

    after = _manifest(run)
    passed, failed = after.pop("checks")
    assert after == before  # the run's own fields, exactly as the capture wrote them
    assert after["status"] == "complete"
    assert after["artifacts"] == before["artifacts"]
    hashes = {a["file"]: a["sha256"] for a in before["artifacts"]}
    for record, verdict, expect in (
        (passed, True, [0x55, 0x00, 0xFF]),
        (failed, False, [0x55, 0x00, 0xFE]),
    ):
        assert record["verb"] == "uart"
        assert record["passed"] is verdict
        assert record["profile"] == UART
        assert record["inputs"] == [
            {"role": "input", "file": "digital_6.bin", "sha256": hashes["digital_6.bin"]}
        ]
        assert record["settings"] == {
            "baud": 115200.0,
            "parity": "none",
            "stop_bits": 1,
            "baud_tolerance": None,
            "max_frame_drift": None,
            "expect": expect,
        }
        assert record["saleae_tools_version"] == __version__
        assert datetime.fromisoformat(record["recorded_at"]).tzinfo is not None
    assert passed != failed


def test_record_keeps_the_frame_drift_limit_with_its_verdict(completed_run, capsys):
    # One frame 3% fast and one 3% slow: the pooled baud error cancels, the worst frame does not.
    export = be.DigitalExport(
        1, [_chunk([0x55], 115200, scale=0.97), _chunk([0x55], 115200, scale=1.03, start=1.0)]
    )
    run = completed_run(UART, uart_tx=export)
    base = ["uart", str(run), *UART_ARGS, "--record"]
    assert main([*base, "--max-frame-drift", "0.2", "--baud-tolerance", "0.02"]) == 1
    assert "recorded uart check (failed)" in capsys.readouterr().err
    assert main([*base, "--max-frame-drift", "0.4"]) == 0
    assert "recorded uart check (passed)" in capsys.readouterr().err
    failed, passed = _manifest(run)["checks"]
    for record in (failed, passed):
        assert record["settings"]["max_frame_drift"] == (0.2 if record is failed else 0.4)
        assert record["passed"] is (record is passed)
    assert failed["settings"]["baud_tolerance"] == 0.02
    assert passed["settings"]["baud_tolerance"] is None


# One passing and one failing invocation of each stage check, on a run built from its example profile.
STAGE_CHECKS = pytest.mark.parametrize(
    ("verb", "profile", "build", "passing", "failing", "inputs", "settings"),
    [
        (
            "uart",
            "icepi-uart.toml",
            lambda factory, toml: _uart_run(factory),
            ["--analyzer", "uart_tx", "--baud-tolerance", "0.02", "--max-frame-drift", "0.2"],
            ["--analyzer", "uart_tx", "--expect", "41"],
            {"input": 6},
            {
                "baud": 115200.0,
                "parity": "none",
                "stop_bits": 1,
                "baud_tolerance": 0.02,
                "max_frame_drift": 0.2,
                "expect": None,
            },
        ),
        (
            "spi",
            "icepi-spi.toml",
            _spi,
            ["--expect", "9f,00,a5", "--expect-miso", "12,34,ff"],
            ["--expect", "9f,00,a6"],
            {"sclk": 0, "mosi": 1, "miso": 2, "cs_n": 3},
            {
                "mode": 0,
                "bits": 8,
                "lsb_first": False,
                "cs_active_low": True,
                "expect": [0x9F, 0x00, 0xA5],
                "expect_miso": [0x12, 0x34, 0xFF],
                "min_sclk_high": None,
                "min_sclk_low": None,
                "min_cs_lead": None,
                "min_cs_lag": None,
                "min_mosi_setup": None,
                "min_mosi_hold": None,
                "min_miso_setup": None,
                "min_miso_hold": None,
            },
        ),
        (
            "syncserial",
            "icepi-loader.toml",
            _loader,
            ["--expect", "a5a5,1234"],
            ["--expect", "a5a5,1235"],
            {"clk": 12, "data": 11, "enable": 10},
            {
                "bits": 16,
                "lsb_first": False,
                "edge": "rising",
                "enable_active_high": True,
                "expect": [0xA5A5, 0x1234],
            },
        ),
        (
            "i2c",
            "icepi-i2c.toml",
            _i2c,
            ["--expect", "3c:w:01,02,03"],
            ["--expect", "3c:w:01,02,04"],
            {"scl": 4, "sda": 5},
            {
                "expect": {"address": 0x3C, "read": False, "data": [0x01, 0x02, 0x03]},
                "min_scl_low": None,
                "min_scl_high": None,
                "min_data_setup": None,
                "min_data_hold": None,
                "min_start_hold": None,
                "min_restart_setup": None,
                "min_stop_setup": None,
                "min_bus_free": None,
            },
        ),
        (
            "pin-through",
            "icepi-pin-through.toml",
            _pin_through,
            ["--latency", "1"],
            ["--latency", "2"],
            {"clk": 12, "input": 11, "output": 15, "reset": 8, "enable": 9},
            {
                "edge": "rising",
                "latency": 1,
                "reset_active_high": False,
                "reset_level": 0,
                "enable_active_high": True,
            },
        ),
    ],
    ids=["uart", "spi", "syncserial", "i2c", "pin-through"],
)


@STAGE_CHECKS
def test_each_stage_check_records_its_inputs_settings_and_verdict(
    completed_run, verb, profile, build, passing, failing, inputs, settings
):
    toml = str(EXAMPLES / profile)
    run = build(completed_run, toml)
    hashes = {a["file"]: a["sha256"] for a in _manifest(run)["artifacts"]}
    base = [verb, str(run), "--profile", toml, "--record"]
    assert main([*base, *passing]) == 0
    assert main([*base, *failing]) == 1
    passed, failed = _manifest(run)["checks"]
    assert passed["verb"] == failed["verb"] == verb
    assert passed["passed"] is True and failed["passed"] is False
    assert passed["settings"] == settings
    assert failed["settings"] != settings
    assert passed["inputs"] == [
        {
            "role": role,
            "file": f"digital_{channel}.bin",
            "sha256": hashes[f"digital_{channel}.bin"],
        }
        for role, channel in inputs.items()
    ]


@pytest.mark.parametrize(("channel_count", "expected_exit"), [(4, 1), (5, 0)])
@pytest.mark.parametrize("explicit_files", [False, True], ids=["channels", "files"])
def test_pin_through_records_selected_channels(
    completed_run, channel_count, expected_exit, explicit_files
):
    toml = str(EXAMPLES / "icepi-pin-through.toml")
    gated = [1, 1, 1, 0, 0, 1, 1, 1, 0, 1]
    clk, inp, out, rst, ena = pin_through_dut([0, 1] * 5, enable=gated)
    run = completed_run(toml, clk=clk, ui_in_0=inp, uo_out_0=out, rst_n=rst, ena=ena)
    channels = (12, 11, 15, 8, 9)[:channel_count]
    paths = [run / f"digital_{n}.bin" for n in channels]
    if explicit_files:
        targets = [str(path) for path in paths]
    else:
        targets = [str(run), "--channels", ",".join(map(str, channels))]

    manifest = run / "run.json"
    before = manifest.read_bytes()
    assert main(["pin-through", *targets]) == expected_exit
    assert manifest.read_bytes() == before
    assert not (run / LOCK_FILE).exists()

    assert main(["pin-through", *targets, "--record"]) == expected_exit
    (record,) = _manifest(run)["checks"]
    assert record["passed"] is (expected_exit == 0)
    assert record["settings"]["enable_active_high"] is (True if channel_count == 5 else None)
    roles = ("clk", "input", "output", "reset", "enable")[:channel_count]
    assert record["inputs"] == [
        {"role": role, "file": path.name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
        for role, path in zip(roles, paths, strict=True)
    ]


def test_plain_invocation_never_writes_to_the_run_directory(completed_run):
    run = _uart_run(completed_run)
    before = (run / "run.json").read_bytes()
    listing = sorted(p.name for p in run.iterdir())
    assert main(["uart", str(run), *UART_ARGS, "--expect", "55,00,ff"]) == 0
    assert main(["uart", str(run), *UART_ARGS, "--expect", "55,00,fe"]) == 1
    assert (run / "run.json").read_bytes() == before
    assert sorted(p.name for p in run.iterdir()) == listing


def test_record_refuses_a_run_that_did_not_complete(completed_run, capsys):
    run = _uart_run(completed_run)
    path = run / "run.json"
    check = ["uart", str(run), *UART_ARGS, "--expect", "55,00,ff"]
    manifest = json.loads(path.read_text())
    for status in ("running", "failed", "timeout"):
        path.write_text(json.dumps({**manifest, "status": status}, indent=2) + "\n")
        before = path.read_bytes()
        assert main([*check, "--record"]) == 2
        printed = capsys.readouterr()
        assert status in printed.err and "complete" in printed.err
        assert printed.out == ""  # refused before the check ran: nothing that reads as a pass
        assert path.read_bytes() == before
        assert main(check) == 0  # the read-only check does not consult run.json
        capsys.readouterr()


def test_record_needs_a_readable_version_1_manifest(completed_run, capsys):
    run = _uart_run(completed_run)
    path = run / "run.json"
    check = ["uart", str(run), *UART_ARGS, "--expect", "55,00,ff", "--record"]
    manifest = json.loads(path.read_text())
    for text in (
        json.dumps({**manifest, "schema_version": 2}),
        json.dumps({**manifest, "checks": {"uart": True}}),
        json.dumps([manifest]),
        '{"schema_version": 1, "status": "complete"',
    ):
        path.write_text(text)
        assert main(check) == 2
        assert "run.json" in capsys.readouterr().err
        assert path.read_text() == text
    path.unlink()
    assert main(check) == 2
    assert "run.json" in capsys.readouterr().err
    assert not path.exists()


def test_record_preserves_earlier_entries_and_unknown_fields(completed_run):
    run = _uart_run(completed_run)
    path = run / "run.json"
    earlier = {"verb": "bench-script", "passed": False, "detail": {"lines": [1, 2]}}
    seeded = {**json.loads(path.read_text()), "operator_field": {"kept": True}, "checks": [earlier]}
    path.write_text(json.dumps(seeded, indent=2) + "\n")
    assert main(["uart", str(run), *UART_ARGS, "--expect", "55,00,ff", "--record"]) == 0
    after = _manifest(run)
    assert list(after) == list(seeded)
    assert after["checks"][0] == earlier
    assert [c["verb"] for c in after["checks"]] == ["bench-script", "uart"]
    assert {**after, "checks": None} == {**seeded, "checks": None}


@pytest.mark.parametrize("call", ["fsync", "replace"])
def test_failed_write_leaves_the_manifest_readable(completed_run, monkeypatch, capsys, call):
    run = _uart_run(completed_run)
    base = ["uart", str(run), *UART_ARGS, "--record"]
    assert main([*base, "--expect", "55,00,ff"]) == 0
    before = (run / "run.json").read_bytes()
    listing = sorted(p.name for p in run.iterdir())

    def fail(*args, **kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")

    with monkeypatch.context() as patch:
        patch.setattr(os, call, fail)
        # Exit 2 whether the check passed or failed: neither verdict was recorded.
        for expect in ("55,00,ff", "55,00,fe"):
            assert main([*base, "--expect", expect]) == 2
            assert "not recorded" in capsys.readouterr().err
    assert (run / "run.json").read_bytes() == before
    assert [c["passed"] for c in _manifest(run)["checks"]] == [True]
    assert sorted(p.name for p in run.iterdir()) == listing  # no temporary file left behind


# Mode bits only keep a writer out on POSIX, and not root. Windows has no os.geteuid, so this
# must not call it unguarded: it runs at import, before pytest can select any other test.
MODES_BLOCK_WRITES = hasattr(os, "geteuid") and os.geteuid() != 0


@pytest.mark.skipif(not MODES_BLOCK_WRITES, reason="needs POSIX modes and a user other than root")
@pytest.mark.parametrize("read_only", ["directory", "manifest"])
def test_record_respects_a_read_only_run(completed_run, capsys, read_only):
    run = _uart_run(completed_run)
    before = (run / "run.json").read_bytes()
    check = ["uart", str(run), *UART_ARGS, "--expect", "55,00,ff"]
    locked = run if read_only == "directory" else run / "run.json"
    mode = locked.stat().st_mode
    locked.chmod(mode & ~0o222)
    try:
        assert main([*check, "--record"]) == 2
        assert "not recorded" in capsys.readouterr().err
        assert main(check) == 0  # reading the exports needs no write access
    finally:
        locked.chmod(mode)
    assert (run / "run.json").read_bytes() == before
    # A writable directory gets the lock file before the read-only manifest is refused.
    assert sorted(p.name for p in run.iterdir() if p.name != LOCK_FILE) == sorted(
        ["run.json", "decoded.csv", *(f"digital_{n}.bin" for n in (6, 7, 8, 13))]
    )


def test_record_refuses_exports_the_manifest_did_not_hash(completed_run, capsys):
    run = _uart_run(completed_run)
    before = (run / "run.json").read_bytes()
    # Never exported by this run.
    stray = run / "digital_5.bin"
    be.write_digital(stray, be.DigitalExport(1, [_chunk([0x55, 0x00, 0xFF], 115200)]))
    assert main(["uart", str(stray), "--baud", "115200", "--expect", "55,00,ff", "--record"]) == 2
    assert "digital_5.bin" in capsys.readouterr().err
    # Rewritten after the run: these bytes would pass, but they are not the hashed artifact.
    be.write_digital(
        run / "digital_6.bin", be.DigitalExport(1, [_chunk([0x55, 0x00, 0xFF], 115200)])
    )
    check = ["uart", str(run), *UART_ARGS, "--expect", "55,00,ff"]
    assert main([*check, "--record"]) == 2
    assert "sha256" in capsys.readouterr().err
    assert (run / "run.json").read_bytes() == before
    assert main(check) == 0


def test_a_check_that_cannot_be_evaluated_records_nothing(completed_run, tmp_path, capsys):
    # An SPI analyzer with no MISO: --expect-miso has nothing to compare against.
    channels = {k: v for k, v in SPI_CHANNELS.items() if k != "MISO"}
    toml = _write_profile(tmp_path / "spi.toml", "SPI", channels, {})
    run = _spi(completed_run, toml)
    before = (run / "run.json").read_bytes()
    base = ["spi", str(run), "--profile", toml, "--record"]
    assert main([*base, "--expect", "9f,00,a5", "--expect-miso", "12"]) == 2
    assert "MISO" in capsys.readouterr().err
    assert main([*base, "--expect", "zz"]) == 2
    assert (run / "run.json").read_bytes() == before
    assert main([*base, "--expect", "9f,00,a5"]) == 0
    (record,) = _manifest(run)["checks"]
    assert [i["role"] for i in record["inputs"]] == ["sclk", "mosi", "cs_n"]
    assert record["settings"]["expect_miso"] is None


def test_record_refuses_an_export_it_cannot_read(completed_run, capsys):
    run = _uart_run(completed_run)
    before = (run / "run.json").read_bytes()
    (run / "digital_6.bin").unlink()
    assert main(["uart", str(run), *UART_ARGS, "--expect", "55,00,ff", "--record"]) == 2
    assert "digital_6.bin" in capsys.readouterr().err
    assert (run / "run.json").read_bytes() == before


@pytest.mark.parametrize("baud", ["nan", "inf"])
def test_record_refuses_a_setting_that_is_not_a_finite_number(completed_run, capsys, baud):
    run = _uart_run(completed_run)
    before = (run / "run.json").read_bytes()
    assert main(["uart", str(run), *UART_ARGS, "--baud", baud, "--record"]) == 2
    assert "baud" in capsys.readouterr().err
    assert (run / "run.json").read_bytes() == before


def test_record_finds_run_json_beside_channel_files(completed_run, tmp_path, capsys):
    uart = _uart_run(completed_run)
    file_args = ["uart", str(uart / "digital_6.bin"), "--baud", "115200", "--expect", "55,00,ff"]
    assert main([*file_args, "--record"]) == 0
    (record,) = _manifest(uart)["checks"]
    assert record["profile"] is None
    assert [i["file"] for i in record["inputs"]] == ["digital_6.bin"]

    spi = _spi(lambda toml, **exports: completed_run(toml, "spi", **exports))
    assert main(["spi", str(spi), "--channels", "0,1,2,3", "--expect", "9f,00,a5", "--record"]) == 0
    (record,) = _manifest(spi)["checks"]
    assert [i["file"] for i in record["inputs"]] == [f"digital_{n}.bin" for n in range(4)]

    # Channel files from two directories have no single run.json to take the result.
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "digital_0.bin").write_bytes((spi / "digital_0.bin").read_bytes())
    files = [str(elsewhere / "digital_0.bin"), *(str(spi / f"digital_{n}.bin") for n in (1, 2, 3))]
    capsys.readouterr()
    assert main(["spi", *files, "--expect", "9f,00,a5", "--record"]) == 2
    assert "one run directory" in capsys.readouterr().err
    assert len(_manifest(spi)["checks"]) == 1


def test_record_needs_no_installed_packages(completed_run):
    toml = str(EXAMPLES / "icepi-i2c.toml")
    run = completed_run(toml, scl=IDLE, sda=IDLE)
    result = subprocess.run(
        [
            sys.executable,
            "-S",
            "-c",
            "import sys; sys.path.insert(0, 'src'); from saleae_tools.cli import main; "
            "raise SystemExit(main(['i2c', sys.argv[1], '--profile', "
            "'examples/icepi-i2c.toml', '--record']))",
            str(run),
        ],
        cwd=ROOT,
        text=True,
        capture_output=True,
    )
    assert result.returncode == 0, result.stderr
    (record,) = _manifest(run)["checks"]
    assert record["verb"] == "i2c" and record["passed"] is True


# Several processes recording into one run: every verdict that was acknowledged has to be there.

# Each racer signals that it is ready, waits for `go`, then runs the check, so that the
# processes reach run.json together instead of spreading out over interpreter start-up.
RACER = """
import sys, time
from pathlib import Path
sys.path.insert(0, "src")
from saleae_tools.cli import main
ready, go = Path(sys.argv[1]), Path(sys.argv[2])
ready.touch()
while not go.exists():
    time.sleep(0.001)
raise SystemExit(main(sys.argv[3:]))
"""


def test_concurrent_records_keep_every_acknowledged_verdict(completed_run, tmp_path):
    run = _uart_run(completed_run)
    path = run / "run.json"
    # A long history makes each read-append-write slow enough for the processes to overlap.
    history = [{"verb": "bench-script", "passed": True, "n": n} for n in range(1000)]
    path.write_text(json.dumps({**_manifest(run), "checks": history}, indent=2) + "\n")
    listing = sorted(p.name for p in run.iterdir())
    racers, go = 6, tmp_path / "go"
    check = ["uart", str(run), *UART_ARGS, "--expect", "55,00,ff", "--record"]
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", RACER, str(tmp_path / f"ready-{n}"), str(go), *check],
            cwd=ROOT,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        for n in range(racers)
    ]
    try:
        deadline = time.monotonic() + 60
        while not all((tmp_path / f"ready-{n}").exists() for n in range(racers)):
            assert time.monotonic() < deadline, "a racer never started"
            time.sleep(0.01)
        go.touch()
        outputs = [proc.communicate(timeout=60) for proc in procs]
    finally:
        for proc in procs:
            proc.kill()

    stderr = [err for _, err in outputs]
    acknowledged = sum("recorded uart check (passed)" in err for err in stderr)
    checks = _manifest(run)["checks"]
    # Every process that said "recorded" left its entry, and none of the earlier ones was lost.
    assert [proc.returncode for proc in procs] == [0] * racers, stderr
    assert acknowledged == racers == len(checks) - len(history)
    assert checks[: len(history)] == history
    assert {c["verb"] for c in checks[len(history) :]} == {"uart"}
    # The lock file is the only thing left behind: no temporary file from any racer.
    assert sorted(p.name for p in run.iterdir()) == sorted([*listing, LOCK_FILE])


def test_an_append_waits_for_the_run_lock(completed_run):
    run = _uart_run(completed_run)
    path = run / "run.json"
    recorder = Recorder.open("uart", {"input": run / "digital_6.bin"})
    recorder.read_digital("input")
    before = path.read_bytes()
    writer = threading.Thread(target=recorder.append, args=(True, {}))
    with recording._exclusive(path):
        writer.start()
        writer.join(0.3)
        assert writer.is_alive()  # still waiting for the lock
        assert path.read_bytes() == before
    writer.join(30)
    assert not writer.is_alive()
    assert [c["passed"] for c in _manifest(run)["checks"]] == [True]


def test_a_record_that_cannot_get_the_run_lock_exits_2(completed_run, monkeypatch, capsys):
    run = _uart_run(completed_run)
    before = (run / "run.json").read_bytes()
    check = ["uart", str(run), *UART_ARGS, "--expect", "55,00,ff", "--record"]
    monkeypatch.setattr(recording, "LOCK_WAIT_S", 0.05)
    with recording._exclusive(run / "run.json"):
        # Neither a pass nor a fail was kept, so the status is 2 and nothing says "recorded".
        assert main(check) == 2
    printed = capsys.readouterr()
    assert "not recorded" in printed.err and "lock" in printed.err
    assert "recorded uart" not in printed.err
    assert (run / "run.json").read_bytes() == before
    assert main(check) == 0  # the lock was only held for that long


def test_a_lock_the_filesystem_cannot_give_is_an_error_not_a_wait(
    completed_run, monkeypatch, capsys
):
    fcntl = pytest.importorskip("fcntl")
    run = _uart_run(completed_run)
    before = (run / "run.json").read_bytes()

    def no_locks(fd, operation):
        raise OSError(errno.ENOLCK, "No locks available")

    monkeypatch.setattr(fcntl, "flock", no_locks)
    started = time.monotonic()
    assert main(["uart", str(run), *UART_ARGS, "--expect", "55,00,ff", "--record"]) == 2
    # Not contention, so no wait, and never an unserialized write.
    assert time.monotonic() - started < recording.LOCK_WAIT_S
    assert "No locks available" in capsys.readouterr().err
    assert (run / "run.json").read_bytes() == before


# The digest kept with a verdict is of the bytes the check decoded.


@STAGE_CHECKS
def test_an_export_replaced_before_it_is_read_is_refused(
    completed_run, monkeypatch, capsys, verb, profile, build, passing, failing, inputs, settings
):
    toml = str(EXAMPLES / profile)
    run = build(completed_run, toml)
    before = (run / "run.json").read_bytes()
    accept = Recorder.open

    def accept_then_replace(*args, **kwargs):
        recorder = accept(*args, **kwargs)
        # After the manifest accepted these files, before the decoder reads them. These bytes
        # still decode, so only the digest can tell them from the exports the run hashed.
        for path in recorder.paths.values():
            path.write_bytes(path.read_bytes() + b"\0")
        return recorder

    monkeypatch.setattr(Recorder, "open", staticmethod(accept_then_replace))
    assert main([verb, str(run), "--profile", toml, "--record", *passing]) == 2
    assert "no longer matches its sha256" in capsys.readouterr().err
    assert (run / "run.json").read_bytes() == before


@STAGE_CHECKS
def test_the_recorded_digest_is_of_the_bytes_that_were_decoded(
    completed_run, monkeypatch, verb, profile, build, passing, failing, inputs, settings
):
    toml = str(EXAMPLES / profile)
    run = build(completed_run, toml)
    listed = {a["file"]: a["sha256"] for a in _manifest(run)["artifacts"]}
    decoded = {}
    parse = recording.parse_digital

    def parse_then_replace(data, path):
        decoded[Path(path).name] = hashlib.sha256(data).hexdigest()
        Path(path).write_bytes(b"replaced while the check was running")
        return parse(data, path)

    monkeypatch.setattr(recording, "parse_digital", parse_then_replace)
    assert main([verb, str(run), "--profile", toml, "--record", *passing]) == 0
    (record,) = _manifest(run)["checks"]
    assert record["passed"] is True  # the verdict is of the decoded bytes too
    assert {i["file"]: i["sha256"] for i in record["inputs"]} == decoded
    assert decoded == {
        f"digital_{channel}.bin": listed[f"digital_{channel}.bin"] for channel in inputs.values()
    }


def test_append_refuses_a_manifest_that_no_longer_lists_the_decoded_bytes(completed_run):
    run = _uart_run(completed_run)
    path = run / "run.json"
    recorder = Recorder.open("uart", {"input": run / "digital_6.bin"})
    recorder.read_digital("input")
    changed = _manifest(run)
    changed["artifacts"] = [{**a, "sha256": "0" * 64} for a in changed["artifacts"]]
    path.write_text(json.dumps(changed, indent=2) + "\n")
    before = path.read_bytes()
    with pytest.raises(ValueError, match="manifest changed during the check"):
        recorder.append(True, {})
    assert path.read_bytes() == before


def test_append_refuses_an_input_that_was_never_decoded(completed_run):
    run = _uart_run(completed_run)
    before = (run / "run.json").read_bytes()
    recorder = Recorder.open("uart", {"input": run / "digital_6.bin"})
    with pytest.raises(ValueError, match="input export was not read"):
        recorder.append(True, {})
    assert (run / "run.json").read_bytes() == before


@pytest.mark.parametrize("value", [float("nan"), float("inf")])
def test_append_refuses_a_setting_that_is_not_a_finite_number(completed_run, value):
    run = _uart_run(completed_run)
    before = (run / "run.json").read_bytes()
    recorder = Recorder.open("uart", {"input": run / "digital_6.bin"})
    recorder.read_digital("input")
    with pytest.raises(ValueError):
        recorder.append(True, {"baud": value})
    assert (run / "run.json").read_bytes() == before


# What a pass means when no expectation was given (docs/bringup.md, "What a recorded pass rules out").


def test_a_uart_pass_does_not_rule_out_a_truncated_frame(completed_run, capsys):
    bit = 1 / 115200
    # The start bit, then the capture ends mid-frame: nothing is decoded and one frame is truncated.
    cut = be.DigitalChunk(1, 0.0, 6.2 * bit, array.array("d", [2 * bit]), 1e9)
    run = completed_run(UART, uart_tx=be.DigitalExport(1, [cut]))
    check = ["uart", str(run), *UART_ARGS, "--record"]
    assert main(check) == 0
    printed = capsys.readouterr().out
    assert "0 frames" in printed and "1 truncated" in printed
    (record,) = _manifest(run)["checks"]
    assert record["passed"] is True
    assert record["settings"]["expect"] is None and record["settings"]["baud_tolerance"] is None
    # Only an expectation makes the recorded verdict say anything about the frames.
    assert main([*check, "--expect", "55"]) == 1
    assert _manifest(run)["checks"][-1]["passed"] is False


def test_spi_timing_limits_are_recorded_with_the_verdict(completed_run, capsys):
    """The limits sit in ``settings`` as given or null, and ``passed`` is the exit status."""
    toml = str(EXAMPLES / "icepi-spi.toml")
    run = _spi(completed_run, toml)
    base = ["spi", str(run), "--profile", toml, "--record"]
    check = [*base, "--expect", "9f,00,a5"]
    # The fixture sets data one slot before its sampling edge and holds it three.
    assert main([*check, "--min-mosi-setup", "0.5", "--min-miso-hold", "2.5"]) == 0
    assert main([*check, "--min-mosi-setup", "2"]) == 1
    passed, failed = _manifest(run)["checks"]
    assert passed["passed"] is True and failed["passed"] is False
    assert "recorded spi check (passed)" in capsys.readouterr().err
    limits = [key for key in passed["settings"] if key.startswith("min_")]
    assert {key: passed["settings"][key] for key in limits} == {
        "min_sclk_high": None,
        "min_sclk_low": None,
        "min_cs_lead": None,
        "min_cs_lag": None,
        "min_mosi_setup": 0.5,
        "min_mosi_hold": None,
        "min_miso_setup": None,
        "min_miso_hold": 2.5,
    }
    assert {key: failed["settings"][key] for key in limits}["min_mosi_setup"] == 2.0
    # A limit no capture could satisfy is refused before anything is recorded.
    assert main([*base, "--min-sclk-high", "nan"]) == 2
    assert len(_manifest(run)["checks"]) == 2
    # A limit with nothing decoded to check it against is a fail, not a pass.
    idle = completed_run(toml, "idle", sclk=IDLE, mosi=IDLE, miso=IDLE, cs_n=IDLE)
    assert main(["spi", str(idle), "--profile", toml, "--record"]) == 0
    assert main(["spi", str(idle), "--profile", toml, "--record", "--min-sclk-high", "1"]) == 1
    plain, limited = _manifest(idle)["checks"]
    assert plain["passed"] is True and limited["passed"] is False
    assert limited["settings"]["min_sclk_high"] == 1.0


def test_i2c_timing_limits_are_recorded_with_the_verdict(completed_run, capsys):
    """The limits sit in ``settings`` as given or null, and ``passed`` is the exit status."""
    toml = str(EXAMPLES / "icepi-i2c.toml")
    run = _i2c(completed_run, toml)
    base = ["i2c", str(run), "--profile", toml, "--record", "--expect", "3c:w:01,02,03"]
    # The fixture sets data one time unit before SCL rises.
    assert main([*base, "--min-data-setup", "1", "--min-scl-high", "2"]) == 0
    assert main([*base, "--min-data-setup", "2"]) == 1
    passed, failed = _manifest(run)["checks"]
    assert passed["passed"] is True and failed["passed"] is False
    assert "recorded i2c check (passed)" in capsys.readouterr().err
    assert {key: value for key, value in passed["settings"].items() if value is not None} == {
        "expect": {"address": 0x3C, "read": False, "data": [0x01, 0x02, 0x03]},
        "min_data_setup": 1.0,
        "min_scl_high": 2.0,
    }
    assert failed["settings"]["min_data_setup"] == 2.0
    # A limit no capture could satisfy is refused before anything is recorded.
    assert main([*base, "--min-bus-free", "nan"]) == 2
    assert len(_manifest(run)["checks"]) == 2
    # One transaction has no bus free time, so that limit is a recorded fail.
    assert main([*base, "--min-bus-free", "1"]) == 1
    assert _manifest(run)["checks"][-1]["passed"] is False


# `slt timing`: the bounds are the assertion, and the roles are signal names or file stems.


def _square(pulse_s: float) -> be.DigitalExport:
    """Two complete cycles of a 50 % duty square wave: every pulse ``pulse_s`` long."""
    edges = [1e-6 + n * pulse_s for n in range(4)]
    end = edges[-1] + pulse_s
    return be.DigitalExport(1, [be.DigitalChunk(0, 0.0, end, array.array("d", edges), 1e9)])


def _timing_run(completed_run, name="run") -> Path:
    """uart_tx pulses are 2 us, uart_rx pulses 4 us; rst_n and event stay idle."""
    return completed_run(UART, name, uart_tx=_square(2e-6), uart_rx=_square(4e-6))


TIMING_PROFILE = ["--profile", UART, "--signal", "uart_tx,uart_rx"]


def test_timing_records_a_met_and_a_missed_bound_as_separate_entries(completed_run, capsys):
    run = _timing_run(completed_run)
    before = _manifest(run)
    base = ["timing", str(run), *TIMING_PROFILE, "--record"]
    assert main([*base, "--max-high-pulse", "5e-6"]) == 0
    assert "recorded timing check (passed)" in capsys.readouterr().err
    assert main([*base, "--min-high-pulse", "3e-6"]) == 1
    assert "recorded timing check (failed)" in capsys.readouterr().err

    after = _manifest(run)
    passed, failed = after.pop("checks")
    assert after == before  # the run's own fields, exactly as the capture wrote them
    hashes = {a["file"]: a["sha256"] for a in before["artifacts"]}
    inputs = [
        {"role": "uart_tx", "file": "digital_6.bin", "sha256": hashes["digital_6.bin"]},
        {"role": "uart_rx", "file": "digital_7.bin", "sha256": hashes["digital_7.bin"]},
    ]
    for record, verdict, settings in (
        (passed, True, {"max_high_pulse": 5e-6}),
        (failed, False, {"min_high_pulse": 3e-6}),
    ):
        assert record["verb"] == "timing"
        assert record["passed"] is verdict
        assert record["profile"] == UART
        assert record["inputs"] == inputs
        assert record["settings"] == settings
    assert passed != failed


def test_timing_profile_reads_the_named_signals_and_reports_them(completed_run, capsys):
    run = _timing_run(completed_run)
    before = (run / "run.json").read_bytes()
    signals = ["--profile", UART, "--signal", "uart_rx,uart_tx", "--max-high-pulse", "5e-6"]
    assert main(["timing", str(run), *signals]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert [(r["signal"], r["path"]) for r in rows] == [
        ("uart_rx", str(run / "digital_7.bin")),
        ("uart_tx", str(run / "digital_6.bin")),
    ]
    assert [r["high_pulse"]["min_s"] for r in rows] == pytest.approx([4e-6, 2e-6])
    assert [r["violations"] for r in rows] == [[], []]
    assert (run / "run.json").read_bytes() == before  # no --record, no write
    assert not (run / LOCK_FILE).exists()


@pytest.mark.parametrize("with_profile", [True, False], ids=["profile", "file"])
def test_timing_record_needs_a_bound(completed_run, capsys, with_profile):
    run = _timing_run(completed_run)
    path = run / "run.json"
    targets = [str(run), *TIMING_PROFILE] if with_profile else [str(run / "digital_6.bin")]
    before = path.read_bytes()
    assert main(["timing", *targets, "--record"]) == 2
    assert "bound" in capsys.readouterr().err
    assert path.read_bytes() == before
    assert not (run / LOCK_FILE).exists()


def test_timing_record_roles_are_file_stems_without_a_profile(completed_run):
    run = _timing_run(completed_run)
    files = [str(run / "digital_6.bin"), str(run / "digital_7.bin")]
    # One entry per command, passed only when every file met every bound: uart_tx alone misses.
    assert main(["timing", *files, "--min-high-pulse", "3e-6", "--record"]) == 1
    assert main(["timing", *files, "--max-high-pulse", "5e-6", "--record"]) == 0
    failed, passed = _manifest(run)["checks"]
    assert failed["passed"] is False and passed["passed"] is True
    assert failed["profile"] is None and passed["profile"] is None
    assert [i["role"] for i in failed["inputs"]] == ["digital_6", "digital_7"]
    assert [i["file"] for i in failed["inputs"]] == ["digital_6.bin", "digital_7.bin"]
    assert failed["settings"] == {"min_high_pulse": 3e-6}
    assert passed["settings"] == {"max_high_pulse": 5e-6}


def test_timing_record_refuses_files_that_share_a_stem(completed_run, capsys):
    """Each export is kept under its stem: two of one name could not both be recorded."""
    first, second = _timing_run(completed_run, "first"), _timing_run(completed_run, "second")
    before = [(run / "run.json").read_bytes() for run in (first, second)]
    same_name = [str(first / "digital_6.bin"), str(second / "digital_6.bin")]
    for files in (same_name, [same_name[0]] * 2):
        assert main(["timing", *files, "--min-high-pulse", "1e-6", "--record"]) == 2
        assert "stem" in capsys.readouterr().err
    assert [(run / "run.json").read_bytes() for run in (first, second)] == before
    # Plain, the same two files are still one row each.
    assert main(["timing", *same_name, "--min-high-pulse", "3e-6"]) == 1
    assert [r["path"] for r in json.loads(capsys.readouterr().out)] == same_name


def test_timing_records_an_empty_distribution_as_a_fail(completed_run, capsys):
    run = _timing_run(completed_run)
    hashes = {a["file"]: a["sha256"] for a in _manifest(run)["artifacts"]}
    check = ["timing", str(run), "--profile", UART, "--signal", "event"]
    assert main([*check, "--min-high-pulse", "1e-9", "--record"]) == 1
    (record,) = _manifest(run)["checks"]
    assert record["passed"] is False
    assert record["inputs"] == [
        {"role": "event", "file": "digital_13.bin", "sha256": hashes["digital_13.bin"]}
    ]
    violation = json.loads(capsys.readouterr().out)[0]["violations"][0]
    assert violation["distribution"] == "high_pulse" and violation["observed_s"] is None


def test_timing_plain_invocation_is_unchanged_and_writes_nothing(completed_run, capsys):
    run = _timing_run(completed_run)
    listing = sorted(p.name for p in run.iterdir())
    file = str(run / "digital_6.bin")
    assert main(["timing", file]) == 0
    assert "violations" not in json.loads(capsys.readouterr().out)[0]
    assert main(["timing", file, "--min-high-pulse", "3e-6"]) == 1
    row = json.loads(capsys.readouterr().out)[0]
    assert row["path"] == file and "signal" not in row
    assert row["violations"][0]["distribution"] == "high_pulse"
    assert sorted(p.name for p in run.iterdir()) == listing


@pytest.mark.parametrize(
    "flags",
    [
        pytest.param(["--signal", "uart_tx"], id="signal-without-profile"),
        pytest.param(["--profile", UART], id="profile-without-signal"),
        pytest.param(["--profile", UART, "--signal", ""], id="empty-signal"),
        pytest.param(["--profile", UART, "--signal", "uart_tx,uart_tx"], id="repeated-signal"),
        pytest.param(["--profile", UART, "--signal", "uart_tx,,uart_rx"], id="blank-signal"),
        pytest.param(["--profile", UART, "--signal", "nosuch"], id="unknown-signal"),
    ],
)
def test_timing_refuses_a_profile_and_signal_that_do_not_fit(completed_run, capsys, flags):
    run = _timing_run(completed_run)
    path = run / "run.json"
    before = path.read_bytes()
    for extra in ([], ["--record"]):
        assert main(["timing", str(run), *flags, "--min-high-pulse", "1e-6", *extra]) == 2
        printed = capsys.readouterr()
        assert printed.out == "" and "error:" in printed.err
    assert path.read_bytes() == before


@pytest.mark.parametrize("count", [1, 2], ids=["one-file", "two-files"])
def test_timing_profile_takes_one_run_directory(completed_run, capsys, count):
    run = _timing_run(completed_run)
    files = [str(run / f"digital_{n}.bin") for n in (6, 7)][:count]
    assert main(["timing", *files, *TIMING_PROFILE, "--min-high-pulse", "1e-6", "--record"]) == 2
    assert "run directory" in capsys.readouterr().err
    assert "checks" not in _manifest(run)


@pytest.mark.parametrize("broken", ["missing", "malformed"])
def test_timing_read_errors_exit_2_only_under_the_new_flags(completed_run, capsys, broken):
    """Plain, a read error is exit 1 as before; under --record, --profile or --signal it is 2."""
    run = _timing_run(completed_run)
    file = run / "digital_6.bin"
    if broken == "missing":
        file.unlink()
    else:
        file.write_bytes(b"not an export" * 2)
    before = (run / "run.json").read_bytes()
    bound = ["--min-high-pulse", "1e-6"]
    assert main(["timing", str(file), *bound]) == 1  # the same status as a missed bound, as before
    capsys.readouterr()
    profiled = [str(run), "--profile", UART, "--signal", "uart_tx"]
    for targets, extra in (([str(file)], ["--record"]), (profiled, []), (profiled, ["--record"])):
        assert main(["timing", *targets, *bound, *extra]) == 2
        printed = capsys.readouterr()
        assert printed.out == "" and "error:" in printed.err
    assert (run / "run.json").read_bytes() == before


def test_timing_record_refuses_a_changed_export_and_an_uncompleted_run(completed_run, capsys):
    run = _timing_run(completed_run)
    path = run / "run.json"
    check = ["timing", str(run), *TIMING_PROFILE, "--max-high-pulse", "5e-6"]
    # Rewritten after the run: these bytes would pass, but they are not the hashed artifact.
    be.write_digital(run / "digital_6.bin", _square(4e-6))
    before = path.read_bytes()
    assert main([*check, "--record"]) == 2
    assert "sha256" in capsys.readouterr().err
    assert path.read_bytes() == before
    assert main(check) == 0  # read-only: the profile does not consult run.json
    capsys.readouterr()

    # A run that did not complete takes no result.
    manifest = json.loads(path.read_text())
    for status in ("running", "failed", "timeout"):
        path.write_text(json.dumps({**manifest, "status": status}, indent=2) + "\n")
        before = path.read_bytes()
        assert main([*check, "--record"]) == 2
        printed = capsys.readouterr()
        assert status in printed.err and "complete" in printed.err
        assert printed.out == ""  # refused before the check ran: nothing that reads as a pass
        assert path.read_bytes() == before
    assert main(check) == 0  # without --record the exports are measured whatever run.json says


def test_timing_record_refuses_an_export_the_manifest_did_not_hash(completed_run, capsys):
    run = _timing_run(completed_run)
    before = (run / "run.json").read_bytes()
    stray = run / "digital_5.bin"  # never exported by this run
    be.write_digital(stray, _square(2e-6))
    assert main(["timing", str(stray), "--min-high-pulse", "1e-6", "--record"]) == 2
    assert "digital_5.bin" in capsys.readouterr().err
    assert main(["timing", str(stray), "--min-high-pulse", "1e-6"]) == 0
    assert (run / "run.json").read_bytes() == before
