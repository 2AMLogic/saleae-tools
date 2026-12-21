import array
import json
from dataclasses import replace
from pathlib import Path

import pytest

from saleae_tools.binexport import DigitalChunk, DigitalExport, write_digital
from saleae_tools.cli import main
from saleae_tools.pinthrough import check

SLOT = 4.0  # time units per clock cycle; the clock rises at +1 and falls at +3
# Channel numbers from examples/icepi-pin-through.toml, in (clk, input, output, reset, enable) order.
CHANNELS = (12, 11, 15, 8, 9)
PATTERN = [1, 0, 1, 1, 0, 0, 1, 0, 1, 1, 1, 0]
TOGGLING = [0, 1] * 5  # every cycle differs from the one before


def _dut(
    inputs,
    *,
    latency=1,
    reset=(),
    enable=None,
    reset_level=0,
    edge="rising",
    t_co=0.5,
    fault=None,
    async_reset=False,
    reset_active_high=False,
    enable_active_high=True,
):
    """Build (clk, input, output, reset[, enable]) exports for a registered pin-through DUT.

    ``inputs`` gives the input level at each cycle's active edge, ``reset`` the
    cycles whose edge is taken in reset and ``enable`` the enable level at each
    edge (None: no enable line). The DUT holds its registers while disabled.
    The output an edge produces appears ``t_co`` later: 0.5 sits between the
    edge and the next one, a positive clock-to-out delay; 0 lands on the
    edge's own timestamp, as a zero-delay simulation does. ``fault`` breaks
    the DUT: ``"stuck"``, ``"inverted"``, ``"no_reset"`` (reset does not clear
    the registers) or ``"ignores_enable"``. With ``async_reset`` the output
    drops to ``reset_level`` as soon as reset asserts, not at the next edge.
    """
    in_at = 0.0 if edge == "rising" else 2.0  # set before the active edge at +1 or +3
    edge_at = 1.0 if edge == "rising" else 3.0
    rst_asserted = 1 if reset_active_high else 0
    en_enabled = 1 if enable_active_high else 0
    initial = {"clk": 0, "in": 0, "out": 0, "rst": 1 - rst_asserted, "en": en_enabled}
    level = dict(initial)
    trans: dict[str, list[float]] = {"clk": [], "in": [], "out": [], "rst": [], "en": []}

    def set_(name, lvl, at):
        if level[name] != lvl:
            trans[name].append(at)
            level[name] = lvl

    stages = [0] * latency
    t = 10.0
    for k, in_k in enumerate(inputs):
        in_reset = k in reset and fault != "no_reset"
        enabled = fault == "ignores_enable" or enable is None or bool(enable[k])
        set_("in", in_k, t + in_at)
        set_("rst", rst_asserted if k in reset else 1 - rst_asserted, t)
        if enable is not None:
            set_("en", en_enabled if enable[k] else 1 - en_enabled, t)
        if in_reset and async_reset:
            set_("out", reset_level, t)
        set_("clk", 1, t + 1)
        if in_reset:
            stages = [reset_level] * latency
        elif enabled:
            stages = [in_k] + stages[:-1]
        produced = 1 - stages[-1] if fault == "inverted" else stages[-1]
        if fault != "stuck":
            set_("out", produced, t + edge_at + t_co)
        set_("clk", 0, t + 3)
        t += SLOT
    end = t + SLOT

    def export(name):
        chunk = DigitalChunk(initial[name], 0.0, end, array.array("d", trans[name]), 1e6)
        return DigitalExport(1, [chunk])

    sig = [export(name) for name in ("clk", "in", "out", "rst", "en")]
    return sig[:4] if enable is None else sig


def _spliced(first, second, gap=50.0):
    """Two chunk pairs: the second capture begins ``gap`` after the first ends."""
    out = []
    for a, b in zip(first, second, strict=True):
        ca, cb = a.chunks[0], b.chunks[0]
        shift = ca.end_time + gap - cb.begin_time
        out.append(
            DigitalExport(
                1,
                [
                    ca,
                    replace(
                        cb,
                        begin_time=cb.begin_time + shift,
                        end_time=cb.end_time + shift,
                        transitions=array.array("d", [x + shift for x in cb.transitions]),
                    ),
                ],
            )
        )
    return out


def _write(directory: Path, sig) -> Path:
    directory.mkdir()
    for num, export in zip(CHANNELS, sig, strict=False):
        write_digital(directory / f"digital_{num}.bin", export)
    return directory


def _idle():
    return DigitalExport(1, [DigitalChunk(0, 0.0, 100.0, array.array("d"), 1e6)])


def test_one_cycle_latency_passes():
    r = check(*_dut(PATTERN))
    assert r.passed and r.mismatches == 0 and r.first_mismatch is None
    assert r.active_edges == len(PATTERN) and r.reset_checks == 0
    assert r.tracking_checks == r.checked_edges == len(PATTERN) - 1


def test_two_cycle_latency_passes():
    r = check(*_dut(PATTERN, latency=2), latency=2)
    assert r.passed and r.mismatches == 0
    assert r.tracking_checks == len(PATTERN) - 2 and r.active_edges == len(PATTERN)


@pytest.mark.parametrize("t_co", [0.5, 0.0], ids=["clock-to-out", "simultaneous"])
def test_positive_and_zero_clock_to_out_read_the_same(t_co):
    r = check(*_dut(PATTERN, t_co=t_co))
    assert r.passed and r.tracking_checks == len(PATTERN) - 1
    # A broken output is caught at the same edge either way.
    m = check(*_dut(PATTERN, t_co=t_co, fault="inverted")).first_mismatch
    assert m is not None and m.edge == 1 and (m.expected, m.actual) == (1, 0)


def test_wrong_latency_fails():
    m = check(*_dut(PATTERN, latency=2)).first_mismatch
    assert m is not None and m.kind == "tracking" and m.edge == 1
    m = check(*_dut(PATTERN), latency=2).first_mismatch
    assert m is not None and m.kind == "tracking" and m.edge == 2
    assert check(*_dut(PATTERN, latency=2)).mismatches > 1


@pytest.mark.parametrize(
    ("fault", "count"), [("stuck", sum(PATTERN[:-1])), ("inverted", len(PATTERN) - 1)]
)
def test_stuck_and_inverted_outputs_fail(fault, count):
    r = check(*_dut(PATTERN, fault=fault))
    assert not r.passed and r.mismatches == count
    m = r.first_mismatch
    assert m is not None and m.kind == "tracking" and m.edge == 1
    assert (m.expected, m.actual, m.source_edge) == (1, 0, 0)
    assert (m.time_s, m.source_time_s) == (15.0, 11.0)


def test_reset_forces_the_output_level():
    inputs = [1, 0, 1, 1, 1, 1, 0, 1]
    r = check(*_dut(inputs, reset={3, 4, 5}))
    assert r.passed and r.reset_checks == 3 and r.tracking_checks == 3
    m = check(*_dut(inputs, reset={3, 4, 5}, fault="no_reset")).first_mismatch
    assert m is not None and m.kind == "reset" and m.edge == 4
    assert (m.source_edge, m.expected, m.actual) == (3, 0, 1)
    high = _dut(inputs, reset={3, 4, 5}, reset_level=1)
    assert check(*high, reset_level=1).reset_checks == 3
    m = check(*high).first_mismatch
    assert m is not None and m.kind == "reset" and (m.expected, m.actual) == (0, 1)


def test_async_reset_dropping_the_output_between_edges_is_not_a_mismatch():
    r = check(*_dut([1, 0, 1, 1, 1, 1, 0, 1], reset={3, 4, 5}, async_reset=True))
    assert r.passed and r.reset_checks == 3 and r.mismatches == 0


@pytest.mark.parametrize("latency", [1, 2])
@pytest.mark.parametrize("reset_active_high", [False, True])
def test_async_reset_pulse_discards_samples_before_it(latency, reset_active_high):
    clk, inp, out, rst = _dut([1] * 6, latency=latency, reset_active_high=reset_active_high)
    # Active edges are at 11, 15, 19, 23, 27 and 31. Reset clears every stage
    # between 19 and 23, then releases before the next sample at 23.
    rst.chunks[0] = replace(rst.chunks[0], transitions=array.array("d", [21.0, 22.0]))
    first_rise = out.chunks[0].transitions[0]
    recovery_rise = 23.5 + (latency - 1) * SLOT
    out.chunks[0] = replace(
        out.chunks[0], transitions=array.array("d", [first_rise, 21.0, recovery_rise])
    )

    r = check(clk, inp, out, rst, latency=latency, reset_active_high=reset_active_high)
    assert r.passed and r.reset_checks == 0 and r.tracking_checks == 6 - 2 * latency

    # If the output stays cleared after reset, the first fully refilled read fails.
    out.chunks[0].transitions.pop()
    m = check(
        clk, inp, out, rst, latency=latency, reset_active_high=reset_active_high
    ).first_mismatch
    assert m is not None and (m.source_edge, m.edge) == (3, 3 + latency)


def test_reset_and_enable_polarity():
    sig = _dut([1, 0, 1, 1, 1, 1, 0, 1], reset={3, 4, 5}, reset_active_high=True)
    assert check(*sig, reset_active_high=True).passed
    m = check(*sig).first_mismatch
    assert m is not None and m.kind == "reset"
    gate = [1, 1, 1, 0, 0, 1, 1, 1, 0, 1]
    high_line = _dut(TOGGLING, enable=gate)
    assert check(*high_line).passed
    assert check(*high_line, enable_active_high=False).first_mismatch is not None
    low_line = _dut(TOGGLING, enable=gate, enable_active_high=False)
    assert check(*low_line, enable_active_high=False).passed
    assert check(*low_line).first_mismatch is not None


def test_enable_gating_skips_disabled_edges():
    gate = [1, 1, 1, 0, 0, 1, 1, 1, 0, 1]
    held = _dut(TOGGLING, enable=gate)
    r = check(*held)
    assert r.passed and r.tracking_checks == sum(gate[:-1]) and r.checked_edges == 6
    # Without the enable line the held output looks like a tracking fault.
    m = check(*held[:4]).first_mismatch
    assert m is not None and m.kind == "tracking" and m.edge == 4
    # A DUT that keeps shifting while disabled passes the same capture.
    assert check(*_dut(TOGGLING, enable=gate, fault="ignores_enable")).passed
    r = check(*_dut(TOGGLING, latency=2, enable=gate), latency=2)
    assert r.passed and r.tracking_checks == 4  # readings 2, 3, 7 and 8


def test_long_capture_with_a_large_latency():
    # 100,000 rising edges at 10, 14, 18, ...; input, output and reset never move.
    edges = 100_000
    end = 4.0 * edges + 20.0
    clk = DigitalExport(
        1,
        [
            DigitalChunk(
                0, 0.0, end, array.array("d", [10.0 + 2.0 * k for k in range(2 * edges)]), 1e6
            )
        ],
    )

    def flat(initial):
        return DigitalExport(1, [DigitalChunk(initial, 0.0, end, array.array("d"), 1e6)])

    r = check(clk, flat(1), flat(1), flat(1), None, latency=2048)
    assert r.passed and r.active_edges == edges and r.reset_checks == 0
    assert r.tracking_checks == 97_952  # one per edge from 2,048 on


def test_input_change_on_the_edge_counts_from_the_next_edge():
    # The input moves on the clock's own timestamps; a register captures the
    # level before the edge, so the output follows one edge later again.
    def ch(transitions, initial=0):
        return DigitalExport(
            1, [DigitalChunk(initial, 0.0, 50.0, array.array("d", transitions), 1e6)]
        )

    clk = ch([10.0, 15.0, 20.0, 25.0, 30.0, 35.0, 40.0, 45.0])
    r = check(clk, ch([20.0]), ch([30.0]), ch([], 1), None)
    assert r.passed and r.active_edges == 4 and r.tracking_checks == 3


def test_idle_capture_does_not_pass():
    r = check(_idle(), _idle(), _idle(), _idle(), None)
    assert r.active_edges == 0 and r.checked_edges == 0 and r.mismatches == 0
    assert not r.passed
    one = _dut([1])
    assert check(*one).active_edges == 1 and not check(*one).passed
    off = check(*_dut(PATTERN, enable=[0] * len(PATTERN)))
    assert off.active_edges == len(PATTERN) and off.checked_edges == 0 and not off.passed


def test_multi_chunk_spans_are_checked_alone():
    first, second = _dut(PATTERN), _dut([0, 1, 1, 0, 1])
    r = check(*_spliced(first, second))
    assert r.passed and r.active_edges == len(PATTERN) + 5
    assert r.tracking_checks == len(PATTERN) - 1 + 4
    m = check(*_spliced(first, _dut([0, 1, 1, 0, 1], fault="stuck"))).first_mismatch
    assert m is not None and m.chunk == 1 and m.edge == 2


def test_edges_outside_the_shared_span_are_ignored():
    sig = _dut(PATTERN)
    trimmed = replace(sig[2].chunks[0], end_time=54.0)  # the last edge is at 55.0
    r = check(sig[0], sig[1], DigitalExport(1, [trimmed]), sig[3])
    assert r.passed and r.active_edges == len(PATTERN) - 1
    assert r.tracking_checks == len(PATTERN) - 2


def test_bad_options_and_chunk_mismatch():
    sig = _dut(PATTERN)
    with pytest.raises(ValueError, match="edge must be rising or falling"):
        check(*sig, edge="both")
    with pytest.raises(ValueError, match="latency must be"):
        check(*sig, latency=0)
    with pytest.raises(ValueError, match="reset_level must be"):
        check(*sig, reset_level=2)
    sig[1].chunks.append(sig[1].chunks[0])
    with pytest.raises(ValueError, match="different chunk counts"):
        check(*sig)


def test_cli_directory_and_files(tmp_path, capsys):
    d = _write(tmp_path / "run", _dut(PATTERN, enable=[1] * len(PATTERN)))
    assert main(["pin-through", str(d), "--channels", "12,11,15,8,9", "--json"]) == 0
    rep = json.loads(capsys.readouterr().out)
    assert rep["passed"] is True and rep["latency"] == 1 and rep["edge"] == "rising"
    assert rep["active_edges"] == len(PATTERN) and rep["checked_edges"] == len(PATTERN) - 1
    assert rep["reset_checks"] == 0 and rep["mismatches"] == 0 and rep["first_mismatch"] is None
    assert rep["enable_active_high"] is True and rep["reset_active_high"] is False
    assert rep["reset_level"] == 0
    files = [str(d / f"digital_{n}.bin") for n in CHANNELS]
    assert main(["pin-through", *files]) == 0
    capsys.readouterr()
    assert main(["pin-through", *files[:4], "--json"]) == 0  # four files: no enable line
    assert json.loads(capsys.readouterr().out)["enable_active_high"] is None
    four = _write(tmp_path / "four", _dut(PATTERN))
    base = ["pin-through", str(four), "--channels", "12,11,15,8"]
    assert main([*base, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["enable_active_high"] is None
    assert main(["pin-through", str(four), "--channels", "12,11,15,8,9"]) == 2
    assert "digital_9.bin" in capsys.readouterr().err
    missing_enable_files = [str(four / f"digital_{n}.bin") for n in CHANNELS]
    assert main(["pin-through", *missing_enable_files]) == 2
    assert "digital_9.bin" in capsys.readouterr().err
    broken = _write(tmp_path / "broken", _dut(PATTERN, fault="stuck"))
    assert main(["pin-through", str(broken), "--channels", "12,11,15,8"]) == 1


def test_cli_latency_edge_and_reset_flags(tmp_path):
    two = _write(tmp_path / "two", _dut(PATTERN, latency=2))
    base = ["pin-through", str(two), "--channels", "12,11,15,8"]
    assert main([*base, "--latency", "2"]) == 0
    assert main([*base]) == 1
    falling = _write(tmp_path / "falling", _dut(PATTERN, edge="falling"))
    base = ["pin-through", str(falling), "--channels", "12,11,15,8"]
    assert main([*base, "--edge", "falling"]) == 0
    assert main([*base]) == 1
    inputs = [1, 0, 1, 1, 1, 1, 0, 1]
    active_high = _write(
        tmp_path / "active-high", _dut(inputs, reset={3, 4, 5}, reset_active_high=True)
    )
    base = ["pin-through", str(active_high), "--channels", "12,11,15,8"]
    assert main([*base, "--reset-active-high"]) == 0
    assert main([*base]) == 1
    level_one = _write(tmp_path / "level-one", _dut(inputs, reset={3, 4, 5}, reset_level=1))
    base = ["pin-through", str(level_one), "--channels", "12,11,15,8"]
    assert main([*base, "--reset-level", "1"]) == 0
    assert main([*base]) == 1


def test_cli_enable_line_and_polarity(tmp_path):
    gate = [1, 1, 1, 0, 0, 1, 1, 1, 0, 1]
    held = _write(tmp_path / "held", _dut(TOGGLING, enable=gate))
    assert main(["pin-through", str(held), "--channels", "12,11,15,8,9"]) == 0
    assert main(["pin-through", str(held), "--channels", "12,11,15,8"]) == 1
    low = _write(tmp_path / "low", _dut(TOGGLING, enable=gate, enable_active_high=False))
    base = ["pin-through", str(low), "--channels", "12,11,15,8,9"]
    assert main([*base, "--enable-active-low"]) == 0
    assert main([*base]) == 1


def test_cli_text_report(tmp_path, capsys):
    d = _write(tmp_path / "run", _dut(PATTERN))
    base = ["pin-through", str(d), "--channels", "12,11,15,8"]
    assert main(base) == 0
    out = capsys.readouterr().out
    assert "12 active edges, 0 reset checks, 11 tracking checks, 0 mismatches" in out
    assert "first mismatch" not in out
    broken = _write(tmp_path / "broken", _dut(PATTERN, fault="stuck"))
    base = ["pin-through", str(broken), "--channels", "12,11,15,8"]
    assert main([*base, "--json"]) == 1
    m = json.loads(capsys.readouterr().out)["first_mismatch"]
    assert (m["kind"], m["chunk"], m["edge"]) == ("tracking", 0, 1)
    assert (m["expected"], m["actual"], m["source_edge"]) == (1, 0, 0)
    assert (m["time_s"], m["source_time_s"]) == (15.0, 11.0)
    assert main(base) == 1
    out = capsys.readouterr().out
    assert "11 tracking checks, 7 mismatches" in out
    assert "first mismatch, chunk 0, edge 1 at t=15.000000s: output 0, expected 1" in out
    assert "sampled at edge 0 (t=11.000000s)" in out
    no_reset = _write(
        tmp_path / "no-reset", _dut([1, 0, 1, 1, 1, 1, 0, 1], reset={3, 4, 5}, fault="no_reset")
    )
    assert main(["pin-through", str(no_reset), "--channels", "12,11,15,8"]) == 1
    out = capsys.readouterr().out
    assert "3 reset checks" in out and "output 1, expected 0, with reset asserted at edge 3" in out


def test_cli_idle_capture_exits_1(tmp_path, capsys):
    idle = _write(tmp_path / "idle", _dut([]))
    base = ["pin-through", str(idle), "--channels", "12,11,15,8"]
    assert main(base) == 1
    out = capsys.readouterr().out
    assert "0 active edges, 0 reset checks, 0 tracking checks, 0 mismatches" in out
    assert "no checked edges" in out
    assert main([*base, "--json"]) == 1
    rep = json.loads(capsys.readouterr().out)
    assert rep["passed"] is False and rep["checked_edges"] == 0 and rep["mismatches"] == 0


def test_cli_rejects_bad_arguments(tmp_path, capsys):
    d = _write(tmp_path / "run", _dut(PATTERN))
    files = [str(d / f"digital_{n}.bin") for n in CHANNELS]
    assert main(["pin-through", str(d), "--channels", "12,11,15,8,9", "--latency", "0"]) == 2
    assert "--latency" in capsys.readouterr().err
    assert main(["pin-through", str(d), "--channels", "12,11,15"]) == 2
    assert "four or five channel numbers" in capsys.readouterr().err
    for channels, error in (
        ("12,11,15,8,typo", "comma-separated numbers"),
        ("12,11,15,8,16", "0..15"),
        ("12,11,15,8,8", "must not repeat"),
    ):
        assert main(["pin-through", str(d), "--channels", channels]) == 2
        assert error in capsys.readouterr().err
    assert main(["pin-through", *files[:3]]) == 2
    assert "four or five files" in capsys.readouterr().err
    assert main(["pin-through", str(d / "missing"), "--channels", "12,11,15,8"]) == 2
    # argparse rejects a non-binary --reset-level and a non-integer --latency with exit code 2.
    for flag in (["--reset-level", "2"], ["--latency", "x"]):
        with pytest.raises(SystemExit) as e:
            main(["pin-through", *files[:4], *flag])
        assert e.value.code == 2
