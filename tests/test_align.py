"""``slt align``: a simulation against a capture, each timed from its own anchor edge."""

import array
import functools
import hashlib
import io
import json
import random
from pathlib import Path

import pytest

from saleae_tools import binexport as be
from saleae_tools import session
from saleae_tools.align import _best_pairing, _Edges
from saleae_tools.cli import main
from saleae_tools.profile import load_profile
from saleae_tools.vcd import export_trace, write_vcd

PROFILE = """
version = 1
name = "align"
[capture]
sample_rate = 100_000_000
duration_s = 0.001
threshold_v = 3.3
[signals]
rst_n = 0
tx = 1
"""

# Reset released at 100 ns in the simulation; a byte-like pattern after it.
RST = [(0, 0), (100, 1)]
TX = [(0, 0), (200, 1), (300, 0), (400, 1)]


def _vcd(path: Path, end: int, timescale: str = "1ns", **signals) -> str:
    """A VCD under scope ``tb``: each signal is ``[(tick, value), ...]``."""
    ids = {name: chr(33 + i) for i, name in enumerate(signals)}
    lines = [f"$timescale {timescale} $end", "$scope module tb $end"]
    lines += [f"$var wire 1 {code} {name} $end" for name, code in ids.items()]
    lines += ["$upscope $end", "$enddefinitions $end"]
    changes = sorted(
        (tick, i, str(value), ids[name])
        for name, events in signals.items()
        for i, (tick, value) in enumerate(events)
    )
    for tick, _, value, code in changes:
        lines += [f"#{tick}", f"{value}{code}"]
    lines.append(f"#{end}")
    path.write_text("\n".join(lines) + "\n")
    return str(path)


def _later(events, by: int = 5000):
    """The same events in a capture that started ``by`` ticks earlier; level 0 before."""
    return [(0, events[0][1]), *((t + by, v) for t, v in events[1:])]


class Bench:
    def __init__(self, root: Path, capsys) -> None:
        self.root, self.capsys = root, capsys

    def run(self, cap_tx, *flags, sim_tx=TX, sim_end=600, cap_end=5600, cap_rst=None):
        sim = _vcd(self.root / "sim.vcd", sim_end, rst_n=RST, tx=sim_tx)
        cap = _vcd(self.root / "cap.vcd", cap_end, rst_n=cap_rst or _later(RST), tx=_later(cap_tx))
        if "--tolerance" not in flags and "--clock" not in flags:
            flags = ("--tolerance", "20e-9", *flags)
        return self.call(sim, cap, "--anchor", "rst_n", "--map", "tx=tx", *flags)

    def call(self, *argv):
        code = main(["align", *argv, "--json"])
        out = self.capsys.readouterr()
        if code == 2:
            return code, out.err
        return code, json.loads(out.out)


@pytest.fixture
def bench(tmp_path, capsys):
    return Bench(tmp_path, capsys)


def _shifted(events, **moves):
    """``moves`` adds ns to the event at that tick: ``_shifted(TX, t200=20)``."""
    return [(t + moves.get(f"t{t}", 0), v) for t, v in events]


def _fail(outcome, reason):
    code, report = outcome
    assert (code, report["passed"], report["reason"]) == (1, False, reason), report
    return report["first_discrepancy"]


def _pass(outcome):
    code, report = outcome
    assert (code, report["passed"], report["reason"]) == (0, True, None), report
    assert report["first_discrepancy"] is None
    return report


def test_match_after_independent_anchor_subtraction(bench):
    report = _pass(bench.run(TX))
    assert report["anchor_times_s"] == {"simulation": 100e-9, "capture": 5100e-9}
    assert report["compared_window_s"] == [0.0, 500e-9]
    assert report["compared"] == 3
    assert report["mappings"] == [{"sim": "tb.tx", "capture": "tb.tx"}]


@pytest.mark.parametrize("sign", [1, -1])
def test_an_edge_may_move_by_exactly_the_tolerance(bench, sign):
    _pass(bench.run(_shifted(TX, t300=20 * sign)))
    first = _fail(bench.run(_shifted(TX, t300=21 * sign)), "edge_shift")
    assert (first["sim"], first["capture"]) == ("tb.tx", "tb.tx")
    assert first["sim_time_s"] == 300e-9
    assert first["capture_time_s"] == pytest.approx((5300 + 21 * sign) * 1e-9)
    assert (first["expected"], first["observed"]) == ("0", "0")


def test_accumulated_drift_fails_where_it_passes_the_limit(bench):
    drifting = _shifted(TX, t200=8, t300=16, t400=24)
    first = _fail(bench.run(drifting), "edge_shift")
    assert first["sim_time_s"] == 400e-9
    assert first["capture_time_s"] == pytest.approx(5424e-9)


def test_wrong_constant_level(bench):
    first = _fail(bench.run([(0, 1)], sim_tx=[(0, 0)]), "level_mismatch")
    assert (first["expected"], first["observed"], first["time_s"]) == ("0", "1", 0.0)
    assert (first["sim_time_s"], first["capture_time_s"]) == (100e-9, 5100e-9)


def test_missing_activity_and_extra_transitions(bench):
    first = _fail(bench.run([(0, 0)]), "missing_transition")
    assert (first["sim_time_s"], first["expected"], first["observed"]) == (200e-9, "1", "0")

    pulse = [*TX[:3], (340, 1), (345, 0), TX[3]]
    first = _fail(bench.run(pulse), "extra_transition")  # 5 ns wide, under the tolerance
    assert (first["sim_time_s"], first["expected"], first["observed"]) == (340e-9, "0", "1")


def test_close_transitions_pair_in_order(bench):
    narrow = [(0, 0), (200, 1), (205, 0)]
    _pass(bench.run([(0, 0), (215, 1), (220, 0)], sim_tx=narrow))
    _pass(bench.run([(0, 0), (190, 1), (225, 0)], sim_tx=narrow))
    _fail(bench.run([(0, 0)], sim_tx=narrow), "missing_transition")
    _fail(bench.run(narrow, sim_tx=[(0, 0)]), "extra_transition")


@pytest.mark.parametrize("sim_edge, cap_edge", [(195, 210), (210, 195)])
def test_window_start_accepts_a_partner_just_outside(bench, sim_edge, cap_edge):
    """The window starts 100 ns after the anchor, at tick 200."""
    _pass(bench.run([(0, 0), (cap_edge, 1)], "--after", "100e-9", sim_tx=[(0, 0), (sim_edge, 1)]))


@pytest.mark.parametrize("sim_edge, cap_edge", [(195, 210), (210, 195)])
def test_window_end_accepts_a_partner_just_outside(bench, sim_edge, cap_edge):
    """The window ends 100 ns after the anchor, at tick 200."""
    _pass(bench.run([(0, 0), (cap_edge, 1)], "--window", "100e-9", sim_tx=[(0, 0), (sim_edge, 1)]))


def test_window_includes_its_start_and_excludes_its_end(bench):
    pulse = [(0, 0), (300, 1), (340, 0)]
    flags = ("--after", "100e-9", "--window", "100e-9")  # ticks [200, 300)
    _pass(bench.run([(0, 0)], *flags, sim_tx=pulse))  # the pulse starts at the excluded end
    _fail(
        bench.run([(0, 0)], "--after", "200e-9", "--window", "1e-9", sim_tx=pulse),
        "missing_transition",
    )


def test_a_short_pulse_before_the_window_does_not_derail_pairing(bench):
    sim = [(0, 0), (185, 1), (190, 0), (202, 1)]
    _pass(bench.run([(0, 0), (203, 1)], "--after", "100e-9", sim_tx=sim))


def test_a_partner_beyond_the_tolerance_across_a_boundary_fails(bench):
    _fail(
        bench.run([(0, 0), (221, 1)], "--window", "100e-9", sim_tx=[(0, 0), (199, 1)]),
        "missing_transition",
    )


def test_a_negative_after_compares_before_the_anchor(bench):
    report = _pass(bench.run(TX, "--after=-50e-9"))
    assert report["compared_window_s"][0] == -50e-9
    _fail(bench.run(TX, "--after=-200e-9"), "sim_unknown")  # before the simulation began


@pytest.mark.parametrize("unknown", ["x", "z"])
def test_capture_unknown_fails_inside_the_tolerance(bench, unknown):
    cap = [(0, 0), (200, 1), (249, unknown), (250, 1), (300, 0), (400, 1)]
    first = _fail(bench.run(cap), "capture_unknown")
    assert (first["sim_time_s"], first["capture_time_s"]) == (249e-9, 5249e-9)


def test_capture_unknown_hiding_an_edge_is_reported_as_unknown(bench):
    cap = [(0, 0), (200, 1), (290, "x"), (310, 0), (400, 1)]
    _fail(bench.run(cap), "capture_unknown")


def test_terminal_x_at_the_excluded_end_passes_and_earlier_does_not(bench):
    _pass(bench.run([*TX, (600, "x")]))
    _fail(bench.run([*TX, (599, "x")]), "capture_unknown")


def test_a_window_longer_than_a_trace_fails(bench):
    _fail(bench.run(TX, "--window", "501e-9", cap_end=5900), "sim_unknown")
    _fail(bench.run(TX, "--window", "501e-9", sim_end=900, cap_end=5600), "capture_unknown")


def test_simulation_unknown_cannot_establish_a_match(bench):
    sim = [(0, 0), (200, 1), (250, "x"), (260, 1), (300, 0), (400, 1)]
    _fail(bench.run(TX, sim_tx=sim), "sim_unknown")
    _pass(bench.run(TX, "--after", "170e-9", sim_tx=sim))  # outside the window


def test_initialization_and_unknown_to_known_are_not_edges(bench):
    rst = [(0, "x"), (0, 0), (10, "x"), (20, 1), (50, 0), (5100, 1)]
    report = _pass(bench.run(TX, cap_rst=rst))
    assert report["anchor_times_s"]["capture"] == 5100e-9


def test_anchor_polarity_occurrence_and_separate_names(bench):
    sim = _vcd(bench.root / "s.vcd", 600, go=[(0, 1), (50, 0), (60, 1), (100, 0)], q=[(0, 1)])
    cap = _vcd(bench.root / "c.vcd", 900, ev=[(0, 1), (300, 0), (310, 1), (400, 0)], p=[(0, 1)])
    report = _pass(
        bench.call(
            *(sim, cap, "--anchor", "go=ev", "--anchor-edge", "falling", "--occurrence", "2"),
            *("--map", "q=p", "--tolerance", "0"),
        )
    )
    assert report["anchor_times_s"] == {"simulation": 100e-9, "capture": 400e-9}


@pytest.mark.parametrize(
    ("occurrence", "missing"),
    [("2", ["capture"]), ("3", ["simulation", "capture"])],
)
def test_a_missing_anchor_fails_and_names_the_side(bench, occurrence, missing):
    sim = _vcd(bench.root / "s.vcd", 600, go=[(0, 0), (1, 1), (2, 0), (3, 1)])
    cap = _vcd(bench.root / "c.vcd", 600, go=[(0, 0), (1, 1)])
    argv = [sim, cap, "--anchor", "go", "--map", "go=go", "--tolerance", "0"]
    code, report = bench.call(*argv, "--occurrence", occurrence)
    assert (code, report["reason"], report["missing_anchor"]) == (1, "missing_anchor", missing)
    assert main(["align", *argv, "--occurrence", occurrence]) == 1
    assert f"in the {' and '.join(missing)} trace" in bench.capsys.readouterr().out


def test_absent_overlap_fails(bench):
    _fail(bench.run(TX, "--after", "500e-9"), "no_overlap")


# A 40 ns clock with its rising edges at 120, 160, ... and data changing on falling edges.
CLK = [(0, 0), *((t, int((t - 100) % 40 == 20)) for t in range(120, 600, 20))]
DATA = [(0, 0), (140, 1), (220, 0), (380, 1)]


def _clocked(bench, cap_data, *flags, sim_data=DATA, clk=CLK):
    sim = _vcd(bench.root / "s.vcd", 600, rst_n=RST, clk=clk, q=sim_data)
    cap = _vcd(bench.root / "c.vcd", 5600, rst_n=_later(RST), q=_later(cap_data))
    return bench.call(sim, cap, "--anchor", "rst_n", "--map", "q=q", "--clock", "clk", *flags)


def test_clocked_samples_tolerate_shifts_that_keep_the_setup(bench):
    report = _pass(_clocked(bench, _shifted(DATA, t140=14, t220=-9, t380=9), "--setup", "5e-9"))
    assert report["compared"] == 12
    assert (report["clock"], report["clock_edge"], report["setup_s"]) == ("tb.clk", "rising", 5e-9)


def test_setup_offset_reads_before_an_early_capture_edge(bench):
    early = _shifted(DATA, t220=-21)  # changes at 199, ahead of the 200 ns clock edge
    first = _fail(_clocked(bench, early), "level_mismatch")
    assert (first["sim"], first["sim_time_s"]) == ("tb.q", 200e-9)
    _pass(_clocked(bench, early, "--setup", "10e-9"))


def test_a_change_on_the_sampling_tick_is_not_seen(bench):
    at_edge = [(0, 0), (160, 1)]  # a register updating on the edge itself: 160 reads the old 0
    _pass(_clocked(bench, at_edge, sim_data=at_edge))
    first = _fail(_clocked(bench, [(0, 0), (159, 1)], sim_data=at_edge), "level_mismatch")
    assert (first["time_s"], first["expected"], first["observed"]) == (60e-9, "0", "1")


def test_a_wrong_sampled_bit_fails_on_the_falling_edge_too(bench):
    wrong = [(0, 0), (140, 1), (220, 0), (300, 1), (330, 0), (380, 1)]
    first = _fail(_clocked(bench, wrong, "--setup", "5e-9"), "level_mismatch")
    assert (first["sim_time_s"], first["expected"], first["observed"]) == (315e-9, "0", "1")
    _pass(_clocked(bench, DATA, "--clock-edge", "falling", "--setup", "5e-9"))


def test_zero_eligible_edges(bench):
    code, report = _clocked(bench, DATA, "--window", "10e-9")
    assert (code, report["reason"], report["compared"]) == (1, "no_samples", 0)
    # The only edge in the window reads at its start, which is before the window.
    _fail(_clocked(bench, DATA, "--after", "20e-9", "--window", "10e-9"), "no_samples")


def test_capture_gap_between_samples_and_unknown_clock_fail(bench):
    glitch = [(0, 0), (140, 1), (145, "x"), (146, 1), (220, 0), (380, 1)]
    _fail(_clocked(bench, glitch, "--setup", "5e-9"), "capture_unknown")
    first = _fail(_clocked(bench, DATA, clk=[*CLK, (130, "x")]), "sim_unknown")
    assert (first["sim"], first["capture"]) == ("tb.clk", None)


def test_simulation_unknown_matters_only_at_samples(bench):
    between = [(0, 0), (140, 1), (145, "x"), (146, 1), (220, 0), (380, 1)]
    _pass(_clocked(bench, DATA, "--setup", "5e-9", sim_data=between))
    at_sample = [(0, 0), (140, 1), (150, "x"), (157, 1), (220, 0), (380, 1)]
    _fail(_clocked(bench, DATA, "--setup", "5e-9", sim_data=at_sample), "sim_unknown")


def _export(initial, transitions, end=10e-6, begin=0.0):
    chunk = be.DigitalChunk(initial, begin, end, array.array("d", transitions), 1e8)
    return be.DigitalExport(1, [chunk])


@pytest.fixture
def run_dir(tmp_path, mock_bench):
    """A completed run of the real session code: two exports and capture.vcd."""
    profile = tmp_path / "align.toml"
    profile.write_text(PROFILE)
    exports = {0: _export(0, [5100e-9]), 1: _export(0, [5200e-9, 5300e-9, 5400e-9])}

    def export_raw_data_binary(*, directory, digital_channels, analog_channels):
        for channel in digital_channels:
            be.write_digital(Path(directory) / f"digital_{channel}.bin", exports[channel])

    mock_bench.capture.export_raw_data_binary.side_effect = export_raw_data_binary
    session.run_session(load_profile(profile), tmp_path / "run", vcd=True)
    _vcd(tmp_path / "sim.vcd", 600, rst_n=RST, tx=TX)
    return tmp_path / "run"


def _align_argv(root: Path, capture: Path, *flags):
    return [
        str(root / "sim.vcd"),
        str(capture),
        *("--profile", str(root / "align.toml"), "--anchor", "rst_n", "--tolerance", "20e-9"),
        *flags,
    ]


@pytest.mark.parametrize("source", ["directory", "capture.vcd"])
def test_profile_signals_compare_by_name_from_exports_or_vcd(run_dir, bench, source):
    capture = run_dir if source == "directory" else run_dir / source
    report = _pass(bench.call(*_align_argv(run_dir.parent, capture, "--scope", "tb")))
    assert [m["sim"] for m in report["mappings"]] == ["tb.rst_n", "tb.tx"]
    prefix = "" if source == "directory" else "saleae."
    assert [m["capture"] for m in report["mappings"]] == [f"{prefix}rst_n", f"{prefix}tx"]
    assert report["anchor_times_s"]["capture"] == 5100e-9


def test_export_gaps_read_as_capture_unknown(run_dir, bench):
    chunks = [_export(0, [5200e-9], end=5250e-9).chunks[0]]
    chunks.append(_export(1, [5300e-9, 5400e-9], begin=5260e-9).chunks[0])
    be.write_digital(run_dir / "digital_1.bin", be.DigitalExport(1, chunks))
    first = _fail(bench.call(*_align_argv(run_dir.parent, run_dir)), "capture_unknown")
    assert first["capture_time_s"] == 5250e-9


def test_human_output(run_dir, capsys):
    argv = ["align", *_align_argv(run_dir.parent, run_dir)]
    assert main(argv) == 0
    assert capsys.readouterr().out == (
        "match: 2 signals, 4 edges over [0, 5e-07) s from the anchor\n"
    )
    assert main([*argv[:-1], "0", "--map", "rst_n=tx"]) == 1
    assert capsys.readouterr().out == (
        "fail: missing_transition on tb.rst_n=tx at +0 s from the anchor "
        "(simulation t=1e-07 s, capture t=5.1e-06 s): expected 1, observed 0\n"
    )


@pytest.mark.parametrize(
    ("flags", "message"),
    [
        ([], "--tolerance is required"),
        (["--tolerance", "-1"], "must not be negative"),
        (["--tolerance", "nan"], "finite"),
        (["--tolerance", "inf"], "finite"),
        (["--tolerance", "0", "--setup", "1e-9"], "need --clock"),
        (["--tolerance", "0", "--clock-edge", "rising"], "need --clock"),
        (["--clock", "tx", "--tolerance", "0"], "does not apply"),
        (["--clock", "tx", "--setup=-1e-9"], "must not be negative"),
        (["--tolerance", "0", "--occurrence", "0"], "positive"),
        (["--tolerance", "0", "--window", "0"], "positive"),
        (["--tolerance", "0", "--after", "inf"], "finite"),
        (["--tolerance", "0", "--map", "tx"], "SIM=CAP"),
        (["--tolerance", "0", "--map", "a=b=c"], "SIM=CAP"),
        (["--tolerance", "0", "--anchor", "=tx"], "SIM"),
        (["--tolerance", "0", "--map", "nothing=tx"], "sim.vcd: no signal"),
        (["--tolerance", "0", "--map", "tx=nothing"], "cap.vcd: no signal"),
        (["--tolerance", "0", "--scope", "dut"], "no signal"),
    ],
)
def test_invalid_flags_and_unresolved_signals_exit_2(bench, flags, message):
    sim = _vcd(bench.root / "sim.vcd", 600, rst_n=RST, tx=TX)
    cap = _vcd(bench.root / "cap.vcd", 600, rst_n=RST, tx=TX)
    argv = [sim, cap, "--anchor", "rst_n"]
    if "--map" not in flags:
        argv += ["--map", "tx=tx"]
    code, err = bench.call(*argv, *flags)
    assert code == 2 and message in err, err


@pytest.mark.parametrize("broken", ["sim.vcd", "cap.vcd"])
@pytest.mark.parametrize("content", [None, b"not a vcd", b"\xff\xfe"])
def test_unreadable_and_malformed_inputs_exit_2(bench, broken, content):
    for name in ("sim.vcd", "cap.vcd"):
        _vcd(bench.root / name, 600, rst_n=RST)
    if content is None:
        (bench.root / broken).unlink()
    else:
        (bench.root / broken).write_bytes(content)
    code, err = bench.call(
        str(bench.root / "sim.vcd"),
        str(bench.root / "cap.vcd"),
        *("--anchor", "rst_n", "--map", "rst_n=rst_n", "--tolerance", "0"),
    )
    assert code == 2 and broken in err, err


def test_capture_directory_problems_exit_2(run_dir, bench):
    sim = str(run_dir.parent / "sim.vcd")
    code, err = bench.call(
        sim, str(run_dir), "--anchor", "rst_n", "--map", "tx=tx", "--tolerance", "0"
    )
    assert code == 2 and "--profile" in err
    code, err = bench.call(sim, str(run_dir), "--anchor", "rst_n", "--tolerance", "0")
    assert code == 2 and "--map" in err
    argv = _align_argv(run_dir.parent, run_dir)
    code, err = bench.call(*argv, "--map", "tx=nothing")
    assert code == 2 and "nothing" in err
    for data in (b"junk", None):
        if data is None:
            (run_dir / "digital_1.bin").unlink()
        else:
            (run_dir / "digital_1.bin").write_bytes(data)
        code, err = bench.call(*argv)
        assert code == 2, err
    be.write_digital(run_dir / "digital_1.bin", _export(0, [float("nan")]))
    assert bench.call(*argv)[0] == 2
    be.write_digital(run_dir / "digital_1.bin", _export(0, [2e-6, 1e-6]))
    assert bench.call(*argv)[0] == 2


def _checks(run: Path) -> list:
    return json.loads((run / "run.json").read_text()).get("checks", [])


@pytest.mark.parametrize("source", ["directory", "capture.vcd"])
def test_record_appends_passes_and_failures(run_dir, bench, source):
    capture = run_dir if source == "directory" else run_dir / source
    argv = _align_argv(run_dir.parent, capture, "--record")
    assert bench.call(*argv)[0] == 0
    assert bench.call(*argv, "--map", "rst_n=tx")[0] == 1
    assert bench.call(*argv, "--occurrence", "9")[0] == 1
    passed, failed, unanchored = _checks(run_dir)
    assert [c["verb"] for c in (passed, failed, unanchored)] == ["align"] * 3
    assert [c["passed"] for c in (passed, failed, unanchored)] == [True, False, False]
    assert unanchored["settings"]["reason"] == "missing_anchor"

    hashes = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in run_dir.iterdir()}
    expected = (
        [("rst_n", "digital_0.bin"), ("tx", "digital_1.bin")]
        if source == "directory"
        else [("capture", "capture.vcd")]
    )
    assert passed["inputs"] == [{"role": r, "file": f, "sha256": hashes[f]} for r, f in expected]
    sim = (run_dir.parent / "sim.vcd").read_bytes()
    settings = passed["settings"]
    assert settings["simulation"] == {"file": "sim.vcd", "sha256": hashlib.sha256(sim).hexdigest()}
    assert settings["tolerance_s"] == 20e-9
    assert (settings["after_s"], settings["window_s"], settings["clock"]) == (0.0, None, None)
    assert settings["anchor"]["edge"] == "rising" and settings["anchor"]["occurrence"] == 1
    assert len(failed["settings"]["mappings"]) == 1


def _unlisted_vcd(run: Path) -> Path:
    exports = [be.read_digital(run / f"digital_{c}.bin") for c in (0, 1)]
    buf = io.StringIO()
    write_vcd(buf, exports, ["rst_n", "tx"])
    (run / "other.vcd").write_text(buf.getvalue())
    return run / "other.vcd"


def _alter(name: str):
    def alter(run: Path) -> Path:
        with open(run / name, "ab") as f:
            f.write(b"\n")
        return run if name.endswith(".bin") else run / name

    return alter


def _outside_a_run(run: Path) -> Path:
    path = run.parent / "outside.vcd"
    path.write_bytes((run / "capture.vcd").read_bytes())
    return path


def _incomplete(run: Path) -> Path:
    manifest = json.loads((run / "run.json").read_text())
    manifest["status"] = "failed"
    (run / "run.json").write_text(json.dumps(manifest))
    return run


@pytest.mark.parametrize(
    "prepare",
    [_unlisted_vcd, _alter("digital_1.bin"), _alter("capture.vcd"), _outside_a_run, _incomplete],
)
def test_record_refuses_altered_and_unsupported_sources(run_dir, bench, prepare):
    capture = prepare(run_dir)
    before = (run_dir / "run.json").read_bytes()
    code, err = bench.call(*_align_argv(run_dir.parent, capture, "--record"))
    assert code == 2, err
    assert (run_dir / "run.json").read_bytes() == before


def test_an_invalid_comparison_records_nothing(run_dir, bench):
    before = (run_dir / "run.json").read_bytes()
    argv = _align_argv(run_dir.parent, run_dir, "--record", "--map", "nothing=tx")
    assert bench.call(*argv)[0] == 2
    assert (run_dir / "run.json").read_bytes() == before


def _brute_force(sim: _Edges, cap: _Edges, tolerance: int) -> bool:
    """Whether any order-preserving pairing covers every edge inside the window."""

    @functools.cache
    def rest(i: int, j: int) -> bool:
        more_sim, more_cap = i < len(sim.times), j < len(cap.times)
        if not more_sim and not more_cap:
            return True
        if more_sim and not sim.first <= i < sim.last and rest(i + 1, j):
            return True
        if more_cap and not cap.first <= j < cap.last and rest(i, j + 1):
            return True
        return (
            more_sim
            and more_cap
            and sim.values[i] == cap.values[j]
            and abs(sim.times[i] - cap.times[j]) <= tolerance
            and rest(i + 1, j + 1)
        )

    return rest(0, 0)


def test_edge_pairing_agrees_with_exhaustive_search():
    rng = random.Random(138)

    def edges(start: int, end: int) -> _Edges:
        times = sorted(rng.sample(range(60), rng.randrange(9)))
        level = rng.randrange(2)
        values = [str((level + i) % 2) for i in range(len(times))]
        first = sum(t < start for t in times)
        return _Edges(times, values, first, sum(t < end for t in times))

    verdicts = set()
    for _ in range(20_000):
        start = rng.randrange(40)
        end, tolerance = start + rng.randrange(1, 40), rng.randrange(20)
        sim, cap = edges(start, end), edges(start, end)
        expected = _brute_force(sim, cap, tolerance)
        assert (_best_pairing(sim, cap, tolerance).failed is None) is expected, (sim, cap)
        verdicts.add(expected)
    assert verdicts == {True, False}


def test_human_output_says_how_far_an_edge_moved(bench):
    sim = _vcd(bench.root / "s.vcd", 600, rst_n=RST, tx=TX)
    cap = _vcd(bench.root / "c.vcd", 5600, rst_n=_later(RST), tx=_later(_shifted(TX, t300=30)))
    argv = ["align", sim, cap, "--anchor", "rst_n", "--map", "tx=tx", "--tolerance", "20e-9"]
    assert main(argv) == 1
    assert bench.capsys.readouterr().out.endswith(": the edge to 0 moved +3e-08 s\n")


@pytest.mark.parametrize("change", ["r0 ", "shello "])
def test_a_real_or_string_change_on_a_wire_is_malformed(run_dir, bench, change):
    cap = run_dir / "capture.vcd"
    text = cap.read_text()
    code = next(line.split()[3] for line in text.splitlines() if " tx " in line)
    cap.write_text(f"{text}#20000\n{change}{code}\n")
    manifest = run_dir / "run.json"
    document = json.loads(manifest.read_text())
    for artifact in document["artifacts"]:
        if artifact["file"] == cap.name:
            artifact["sha256"] = hashlib.sha256(cap.read_bytes()).hexdigest()
            artifact["size_bytes"] = cap.stat().st_size
    manifest.write_text(json.dumps(document))
    before = manifest.read_bytes()
    code_, err = bench.call(*_align_argv(run_dir.parent, cap, "--record"))
    assert code_ == 2 and "wire or reg" in err, err
    assert manifest.read_bytes() == before


def test_a_real_variable_elsewhere_is_skipped(bench):
    sim = Path(_vcd(bench.root / "s.vcd", 600, rst_n=RST, tx=TX))
    text = sim.read_text().replace("$upscope", "$var real 64 % v $end\n$upscope")
    sim.write_text(text + "r1.5 %\n")
    _pass(bench.call(str(sim), str(sim), "--anchor", "rst_n", "--map", "tx=tx", "--tolerance", "0"))


def _raw_run(bench, *chunks):
    """Compare raw ``tx`` chunks with a simulation whose ``tx`` rises 40 ns after reset."""
    run = bench.root / "raw"
    run.mkdir()
    be.write_digital(run / "digital_0.bin", _export(0, [10e-9], end=200e-9))
    tx = be.DigitalExport(1, [_export(*args[:2], **args[2]).chunks[0] for args in chunks])
    be.write_digital(run / "digital_1.bin", tx)
    profile = bench.root / "p.toml"
    profile.write_text(PROFILE)
    sim = _vcd(bench.root / "s.vcd", 200, rst_n=[(0, 0), (10, 1)], tx=[(0, 0), (50, 1)])
    return bench.call(
        *(sim, str(run), "--profile", str(profile), "--anchor", "rst_n"),
        *("--map", "tx=tx", "--tolerance", "0", "--window", "80e-9"),
    )


@pytest.mark.parametrize(
    "chunks",
    [
        [(0, [], {"end": 80e-9}), (1, [], {"begin": 50e-9, "end": 100e-9})],  # overlap
        [(0, [60e-9], {"end": 50e-9})],  # transition after its chunk
        [(0, [1e-9], {"begin": 2e-9, "end": 100e-9})],  # and before it
        [(0, [50e-9, 50e-9], {"end": 100e-9})],
        [(0, [], {"begin": 50e-9, "end": 40e-9})],
    ],
)
def test_contradictory_export_chunks_exit_2(bench, chunks):
    code, err = _raw_run(bench, *chunks)
    assert code == 2 and "not a capture's" in err, err


@pytest.mark.parametrize("gap", [1e-15, 400e-15, 600e-15])
def test_a_sub_picosecond_export_gap_is_unknown(bench, gap):
    first = _fail(
        _raw_run(bench, (0, [], {"end": 40e-9}), (0, [50e-9], {"begin": 40e-9 + gap})),
        "capture_unknown",
    )
    assert (first["expected"], first["observed"]) == ("0", "x")


@pytest.mark.parametrize("begin", [0.0, 7.0, 300.0])
def test_export_times_carry_no_rounding_noise(begin):
    times = [begin + n * 2e-9 for n in (1, 7, 1001)]
    trace = export_trace([_export(0, times, begin=begin, end=begin + 1e-5)])
    assert [t - trace.start for t in trace.signals[0].times[1:-1]] == [
        2_000_000,
        14_000_000,
        2_002_000_000,
    ]


def test_a_later_unknown_does_not_outrank_an_earlier_failure(bench):
    sim = _vcd(bench.root / "s.vcd", 600, go=RST, q=[(0, 0)], aux=[(0, 0)])
    cap = _vcd(bench.root / "c.vcd", 600, go=RST, q=[(0, 1)], aux=[(0, 0), (105, "z")])
    first = _fail(
        bench.call(
            *(sim, cap, "--anchor", "go", "--map", "q=q", "--map", "aux=aux"),
            *("--tolerance", "20e-9"),
        ),
        "level_mismatch",
    )
    assert (first["sim"], first["time_s"]) == ("tb.q", 0.0)


@pytest.mark.parametrize("side", ["capture", "sim"])
def test_an_unknown_reports_the_values_it_found(bench, side):
    known, unknown = [(0, 0)], [(0, 0), (105, "z")]
    sim = _vcd(bench.root / "s.vcd", 600, go=RST, q=unknown if side == "sim" else known)
    cap = _vcd(bench.root / "c.vcd", 600, go=RST, q=unknown if side == "capture" else known)
    first = _fail(
        bench.call(sim, cap, "--anchor", "go", "--map", "q=q", "--tolerance", "0"),
        f"{side}_unknown",
    )
    values = ("0", "z") if side == "capture" else ("z", "0")
    assert (first["expected"], first["observed"]) == values


def test_a_tolerance_is_never_rounded_up(bench):
    cap = _shifted(TX, t200=1)
    _fail(bench.run(cap, "--tolerance", "9.999999e-10"), "edge_shift")
    _pass(bench.run(cap, "--tolerance", "1e-9"))


@pytest.mark.parametrize(("gap", "code"), [(0.0, 0), (100e-15, 1)])
def test_an_export_gap_survives_a_large_capture_time(bench, gap, code):
    """At 300 s the gap is two ulps, inside the noise that transitions snap over."""
    begin, split = 300.0, 300.0 + 50e-9
    low = ((0, [], {"begin": begin, "end": split}), (0, [], {"begin": split + gap, "end": 301.0}))
    reset = (0, [begin + 10e-9], {"begin": begin, "end": 301.0})
    for name, chunks in (("digital_0", [reset]), ("digital_1", low)):
        parts = [_export(state, times, **span).chunks[0] for state, times, span in chunks]
        be.write_digital(bench.root / f"{name}.bin", be.DigitalExport(1, parts))
    (bench.root / "p.toml").write_text(PROFILE)
    sim = _vcd(bench.root / "s.vcd", 200, rst_n=[(0, 0), (10, 1)], tx=[(0, 0)])
    got, report = bench.call(
        sim,
        str(bench.root),
        *("--profile", str(bench.root / "p.toml"), "--anchor", "rst_n"),
        *("--map", "tx=tx", "--tolerance", "0", "--window", "80e-9"),
    )
    assert got == code, report
    assert report["reason"] == (None if code == 0 else "capture_unknown")


def test_a_tolerance_is_read_from_its_text_not_a_float(bench):
    """This one is below 1 ns, though its nearest float is 1e-9."""
    cap = _shifted(TX, t200=1)
    first = _fail(bench.run(cap, "--tolerance", "9.99999999999999999e-10"), "edge_shift")
    assert first["sim"] == "tb.tx"
    report = _fail(bench.run(cap, "--tolerance", "0." + "0" * 9 + "9" * 40), "edge_shift")
    assert report["capture"] == "tb.tx"
    assert _pass(bench.run(cap, "--tolerance", "1e-9"))["tolerance_s"] == 1e-9


@pytest.mark.parametrize("flag", ["--window", "--after", "--setup"])
def test_an_interval_bound_between_femtoseconds_is_rejected(bench, flag):
    clock = () if flag != "--setup" else ("--clock", "tx")
    code, err = bench.run(TX, *clock, flag, "60.0000004e-9")
    assert code == 2 and f"{flag} must be a whole number of femtoseconds" in err, err


def test_a_window_excludes_exactly_its_end(bench):
    cap = [(0, 0), (160, "x")]  # 60 ns after reset
    _pass(bench.run(cap, "--window", "60e-9", sim_tx=[(0, 0)]))
    _fail(bench.run(cap, "--window", "60.000001e-9", sim_tx=[(0, 0)]), "capture_unknown")


@pytest.mark.parametrize(("timescale", "code"), [("1ns", 0), ("1 ns", 0), ("1 n s", 2)])
def test_a_split_timescale_unit_is_malformed(bench, timescale, code):
    sim = _vcd(bench.root / "s.vcd", 600, rst_n=RST, tx=TX)
    cap = _vcd(bench.root / "c.vcd", 600, timescale, rst_n=RST, tx=TX)
    got, _ = bench.call(sim, cap, "--anchor", "rst_n", "--map", "tx=tx", "--tolerance", "0")
    assert got == code


def test_human_output_shows_a_shift_far_from_time_zero(bench):
    """Seconds as floats cannot hold 1 fs at 300 s; the integer edge times can."""
    begin = 300 * 10**15
    sim, cap = (
        _vcd(
            bench.root / f"{name}.vcd",
            begin + 10**6,
            "1fs",
            rst_n=[(0, 0), (begin, 1)],
            tx=[(0, 0), (begin + 1000 + shift, 1)],
        )
        for name, shift in (("s", 0), ("c", 1))
    )
    argv = ["align", sim, cap, "--anchor", "rst_n", "--map", "tx=tx", "--tolerance", "0"]
    assert main(argv) == 1
    assert bench.capsys.readouterr().out.endswith(": the edge to 1 moved +1e-15 s\n")
