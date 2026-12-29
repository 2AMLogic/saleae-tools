"""The VCD subset ``slt align`` reads."""

import array
import io

import pytest

from saleae_tools import binexport as be
from saleae_tools.vcd import write_vcd
from saleae_tools.vcdread import Vcd, VcdError

NS = 10**6  # femtoseconds


def _read(text: str, *names: str, scope: str | None = None):
    vcd = Vcd(text)
    return vcd.trace([vcd.select(name, scope) for name in names])


def _chunk(initial, begin, end, transitions):
    return be.DigitalChunk(initial, begin, end, array.array("d", transitions), 1e9)


@pytest.mark.parametrize("timescale", ["1ns", "1ps"])
def test_reads_back_write_vcd_including_gaps(timescale):
    gapped = be.DigitalExport(1, [_chunk(0, 0.0, 30e-9, [10e-9]), _chunk(1, 50e-9, 70e-9, [60e-9])])
    steady = be.DigitalExport(1, [_chunk(1, 0.0, 70e-9, [])])
    buf = io.StringIO()
    write_vcd(buf, [gapped, steady], ["a", "b"], timescale=timescale)

    trace = _read(buf.getvalue(), "a", "saleae.b")

    assert (trace.start, trace.end) == (0, 70 * NS)
    a, b = trace.signals
    assert a.times == [t * NS for t in (0, 10, 30, 50, 60, 70)]
    assert a.values == ["0", "1", "x", "1", "0", "x"]
    assert (b.times, b.values) == ([0, 70 * NS], ["1", "x"])


HIERARCHY = """
$date today $end
$version a simulator $end
$comment two levels $end
$timescale 1ns $end
$scope module tb $end
  $var reg 1 ! clk $end
  $scope module dut $end
    $var wire 1 ! clk $end
    $var wire 8 # data [7:0] $end
    $var reg 4 % up[0:3] $end
    $var wire 2 & implied $end
    $var wire 1 ' split [3] $end
    $var integer 32 ( count $end
    $var real 64 ) level $end
    $var wire 1 + inner $end
  $upscope $end
  $scope module other $end
    $var wire 1 * inner $end
  $upscope $end
$upscope $end
$enddefinitions $end
"""

CHANGES = """$dumpvars
x!
bx #
bX %
b0 &
Z'
b0 (
r0 )
0+
0*
$end
#0
$comment a note in the body $end
#5
0!
B1010 #
b0011 %
bz &
X'
#10
1!
BZ1 #
r1.5 )
sIDLE )
$dumpoff
x!
bx #
$end
#20
$dumpon
0!
b11111111 #
$end
"""


def test_scopes_aliases_vectors_dumps_and_four_state_changes():
    names = ["clk", "tb.dut.clk", "data[7]", "data[0]", "up[0]", "up[3]", "implied[1]", "split[3]"]
    trace = _read(HIERARCHY + CHANGES, *names)

    assert (trace.start, trace.end) == (0, 20 * NS)
    got = {
        name: [(t // NS, v) for t, v in zip(s.times, s.values, strict=True)]
        for name, s in zip(names, trace.signals, strict=True)
    }
    clk = [(0, "x"), (5, "0"), (10, "x"), (20, "0")]  # 1! then x! at #10: the last one holds
    assert got["clk"] == got["tb.dut.clk"] == clk
    # b1010 is left-extended with 0 to 00001010; bZ1 with z to zzzzzzz1; bx with x.
    assert got["data[7]"] == [(0, "x"), (5, "0"), (10, "x"), (20, "1")]
    assert got["data[0]"] == [(0, "x"), (5, "0"), (10, "x"), (20, "1")]
    # An ascending range [0:3] has bit 0 first: 0011.
    assert got["up[0]"] == [(0, "x"), (5, "0")]
    assert got["up[3]"] == [(0, "x"), (5, "1")]
    assert got["implied[1]"] == [(0, "0"), (5, "z")]
    assert got["split[3]"] == [(0, "z"), (5, "x")]


def test_selection_is_by_full_path_or_unique_suffix():
    vcd = Vcd(HIERARCHY)
    assert vcd.select("data[7]").name == "tb.dut.data[7]"
    assert vcd.select("dut.data[7]").name == "tb.dut.data[7]"
    assert vcd.select("data[7]", "tb.dut").name == "tb.dut.data[7]"
    assert vcd.select("clk").name == "tb.clk"  # tb.clk and tb.dut.clk are one signal
    assert vcd.select("dut.inner").name == "tb.dut.inner"


@pytest.mark.parametrize(
    ("name", "scope", "message"),
    [
        ("inner", None, "ambiguous: tb.dut.inner, tb.other.inner"),
        ("nothing", None, "no signal"),
        ("ata[7]", None, "no signal"),
        ("data", None, "is a vector"),
        ("data[8]", None, "no signal"),
        ("clk", "dut", "no signal"),  # a scope is the whole prefix
        ("count[0]", None, "only wire and reg"),
    ],
)
def test_absent_ambiguous_and_unsupported_selections(name, scope, message):
    with pytest.raises(VcdError, match=message.replace("[", r"\[")):
        Vcd(HIERARCHY).select(name, scope)


@pytest.mark.parametrize(
    ("timescale", "fs"),
    [
        ("1 s", 10**15),
        ("1ms", 10**12),
        ("1 us", 10**9),
        ("1ns", 10**6),
        ("10 ns", 10**7),
        ("100 ps", 10**5),
        ("1 ps", 10**3),
        ("1fs", 1),
    ],
)
def test_timescales(timescale, fs):
    text = f"$timescale\n {timescale}\n$end $var wire 1 ! a $end $enddefinitions $end #3 1! #7 0!"
    trace = _read(text, "a")
    assert (trace.start, trace.end) == (3 * fs, 7 * fs)
    assert trace.signals[0].times == [3 * fs, 7 * fs]


def test_values_before_the_first_timestamp_are_at_time_zero():
    trace = _read("$timescale 1ns $end $var wire 1 ! a $end $enddefinitions $end 1! #4 0!", "a")
    assert (trace.start, trace.end, trace.signals[0].times) == (0, 4 * NS, [0, 4 * NS])


HEAD = "$timescale 1ns $end $var wire 1 ! a $end $var wire 4 # v $end "


@pytest.mark.parametrize(
    "header",
    [
        "",
        "not a vcd",
        "$var wire 1 ! a $end $enddefinitions $end",  # no timescale
        "$timescale 2ns $end $enddefinitions $end",
        "$timescale 1ns $end $timescale 1ns $end $enddefinitions $end",
        HEAD,  # no $enddefinitions
        HEAD + "$enddefinitions",
        "$timescale 1ns $end $scope module tb $end $enddefinitions $end",
        "$timescale 1ns $end $upscope $end $enddefinitions $end",
        "$timescale 1ns $end $scope tb $end $enddefinitions $end",
        "$timescale 1ns $end $var wire one ! a $end $enddefinitions $end",
        "$timescale 1ns $end $var wire 1 ! $end $enddefinitions $end",
        "$timescale 1ns $end $var wire 8 ! a [3:0] $end $enddefinitions $end",
        "$timescale 1ns $end $var wire 8 ! a [3] $end $enddefinitions $end",
        "$timescale 1ns $end $var wire 1 ! a junk $end $enddefinitions $end",
        HEAD + "$var wire 1 # w $end $enddefinitions $end",  # alias widths differ
    ],
)
def test_malformed_headers_are_rejected(header):
    with pytest.raises(VcdError):
        Vcd(header)


@pytest.mark.parametrize(
    "body",
    [
        "#x",
        "#5 #4",
        "1?",
        "1#",  # scalar change of a vector
        "b1",
        "b1 ?",
        "b10101 #",
        "b2 #",
        "b #",
        "r1.0 ?",
        "2!",
        "$end",
        "$dumpvars 1!",
        "$dumpvars $dumpall $end",
        "$comment never closed",
        "$scope module tb $end",
    ],
)
def test_malformed_value_changes_are_rejected(body):
    with pytest.raises(VcdError):
        _read(HEAD + "$enddefinitions $end " + body, "a")
