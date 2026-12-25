import array
import json
from pathlib import Path

import pytest

from saleae_tools.binexport import DigitalChunk, DigitalExport, write_digital
from saleae_tools.cli import main
from saleae_tools.i2c import (
    INTERVALS,
    Transaction,
    check_limits,
    decode,
    match_transaction,
    parse_expect,
)

SLOT = 4.0  # time units per bit; SCL rises at +1 and falls at +3 inside a slot
# Channel numbers from examples/icepi-i2c.toml, in (scl, sda) order.
CHANNELS = (4, 5)


class _Bus:
    """SCL/SDA transition builder for a conforming I2C capture.

    SDA moves only while SCL is low; the one exception is a START or STOP,
    whose SDA edge lands while SCL is already high. No SCL edge ever shares
    a timestamp with an SDA edge, and STOP/repeated START are preceded by
    one extra rising SCL edge with the group already complete — the sample
    that edge takes is discarded when the condition follows.
    """

    def __init__(self, t0: float = 10.0):
        self.t = t0
        self.scl = 1  # idle high
        self.sda = 1
        self.scl_t: list[float] = []
        self.sda_t: list[float] = []

    def _set(self, line: str, lvl: int) -> None:
        cur = self.scl if line == "scl" else self.sda
        if cur == lvl:
            return
        if line == "scl":
            self.scl = lvl
            self.scl_t.append(self.t)
        else:
            self.sda = lvl
            self.sda_t.append(self.t)

    def start(self):
        # From idle (SCL high, SDA high): SDA falls while SCL high.
        self._set("sda", 0)
        self.t += 1.0
        self._set("scl", 0)  # ready the first bit slot
        self.t += 3.0

    def clock(self, bit: int):
        # One data-clock slot: SDA set while SCL low, sampled on the rise,
        # committed on the fall. Enters and leaves with SCL low.
        self._set("sda", bit)
        self.t += 1.0
        self._set("scl", 1)
        self.t += 2.0
        self._set("scl", 0)
        self.t += 1.0

    def byte(self, value: int, ack: bool):
        for k in range(7, -1, -1):
            self.clock((value >> k) & 1)
        self.clock(0 if ack else 1)

    def restart(self):
        # From a completed byte group (SCL low): release SDA high, raise the
        # clock, then drop SDA while SCL is high. Leaves SCL low.
        self._set("sda", 1)
        self.t += 1.0
        self._set("scl", 1)
        self.t += 1.0
        self._set("sda", 0)
        self.t += 1.0
        self._set("scl", 0)
        self.t += 1.0

    def stop(self):
        # From a completed byte group (SCL low): pull SDA low, raise the
        # clock, then release SDA while SCL is high. Leaves the bus idle.
        self._set("sda", 0)
        self.t += 1.0
        self._set("scl", 1)
        self.t += 1.0
        self._set("sda", 1)
        self.t += SLOT

    def chunk_pair(self, begin: float, end: float) -> tuple[DigitalChunk, DigitalChunk]:
        return (
            DigitalChunk(1, begin, end, array.array("d", self.scl_t), 1e6),
            DigitalChunk(1, begin, end, array.array("d", self.sda_t), 1e6),
        )

    def exports(self, version: int = 1) -> tuple[DigitalExport, DigitalExport]:
        scl, sda = self.chunk_pair(0.0, self.t)
        return DigitalExport(version, [scl]), DigitalExport(version, [sda])


def _write_txn(bus: _Bus, addr: int, data: list[int], *, ack: bool = True, addr_ack: bool = True):
    bus.start()
    bus.byte(addr << 1, addr_ack)
    for b in data:
        bus.byte(b, ack)
    bus.stop()


def _read_txn(bus: _Bus, addr: int, data: list[int], *, addr_ack: bool = True):
    bus.start()
    bus.byte((addr << 1) | 1, addr_ack)
    for i, b in enumerate(data):
        # The controller NACKs the final byte of a read to end the transfer.
        bus.byte(b, i < len(data) - 1)
    bus.stop()


def _write(tmp_path: Path, sig: tuple[DigitalExport, DigitalExport]) -> Path:
    for num, export in zip(CHANNELS, sig, strict=True):
        write_digital(tmp_path / f"digital_{num}.bin", export)
    return tmp_path


def test_write_transaction():
    bus = _Bus()
    _write_txn(bus, 0x3C, [0x01, 0x02, 0x03])
    r = decode(*bus.exports())
    assert r.truncated == 0
    [t] = r.transactions
    assert (t.address, t.read, t.address_ack) == (0x3C, False, True)
    assert t.data == [0x01, 0x02, 0x03] and t.acks == [True, True, True]
    assert not t.repeated_start


def test_read_transaction():
    bus = _Bus()
    _read_txn(bus, 0x3C, [0xA5, 0x5A])
    r = decode(*bus.exports())
    [t] = r.transactions
    assert (t.address, t.read, t.address_ack) == (0x3C, True, True)
    assert t.data == [0xA5, 0x5A]
    # The controller NACKs the final byte of a read to end the transfer.
    assert t.acks == [True, False]


def test_repeated_start_closes_the_open_transaction():
    bus = _Bus()
    bus.start()
    bus.byte(0x3C << 1, True)
    bus.byte(0x01, True)
    bus.restart()  # from the completed group, with no STOP in between
    bus.byte((0x3C << 1) | 1, True)
    bus.byte(0, False)  # read one byte, NACKed to end it
    bus.stop()
    r = decode(*bus.exports())
    assert r.truncated == 0 and len(r.transactions) == 2
    first, second = r.transactions
    assert not first.repeated_start and first.data == [0x01]
    assert second.repeated_start and second.read and second.data == [0]
    assert first.end_s == second.start_s


def test_nacked_address():
    bus = _Bus()
    bus.start()
    bus.byte(0x3C << 1, False)  # no device answers
    bus.stop()
    r = decode(*bus.exports())
    [t] = r.transactions
    assert t.address == 0x3C and not t.address_ack and t.data == []


def test_transaction_cut_by_chunk_end_is_truncated():
    bus = _Bus()
    bus.start()
    bus.byte(0x3C << 1, True)
    bus.byte(0x01, True)  # the capture ends before the STOP
    r = decode(*bus.exports())
    assert r.truncated == 1 and r.transactions == []


def test_incomplete_final_byte_group_is_truncated():
    bus = _Bus()
    bus.start()
    bus.byte(0x3C << 1, True)
    for k in range(7, -1, -1):  # eight data bits, but the ACK clock never comes
        bus.clock((0x55 >> k) & 1)
    r = decode(*bus.exports())
    assert r.truncated == 1 and r.transactions == []


def test_no_start_gives_no_transactions():
    bus = _Bus()
    r = decode(*bus.exports())
    assert r.transactions == [] and r.truncated == 0


def test_chunk_count_mismatch_raises():
    bus = _Bus()
    _write_txn(bus, 0x3C, [0x01])
    scl, sda = bus.exports()
    sda.chunks.append(sda.chunks[0])
    with pytest.raises(ValueError, match="different chunk counts"):
        decode(scl, sda)


def test_v0_single_chunk_and_multichunk_v1_decode(tmp_path):
    bus = _Bus()
    _write_txn(bus, 0x3C, [0x01])
    d = _write(tmp_path, (bus.exports(version=0)))
    assert main(["i2c", str(d), "--channels", "4,5", "--expect", "3c:w:01"]) == 0

    b1, b2 = _Bus(), _Bus(t0=500.0)
    _write_txn(b1, 0x10, [0x01])
    _read_txn(b2, 0x11, [0xFF])
    scl = DigitalExport(1, [*b1.chunk_pair(0.0, 400.0)[:1], *b2.chunk_pair(400.0, 800.0)[:1]])
    sda = DigitalExport(1, [b1.chunk_pair(0.0, 400.0)[1], b2.chunk_pair(400.0, 800.0)[1]])
    r = decode(scl, sda)
    assert [(t.address, t.read) for t in r.transactions] == [(0x10, False), (0x11, True)]
    assert r.truncated == 0


def test_parse_expect_forms():
    assert parse_expect("3c:w:01,02,03") == (0x3C, False, [0x01, 0x02, 0x03])
    assert parse_expect("3c:r:a5") == (0x3C, True, [0xA5])
    assert parse_expect("3c:w:") == (0x3C, False, None)  # payload not asserted
    with pytest.raises(ValueError):
        parse_expect("zz:w:00")
    with pytest.raises(ValueError):
        parse_expect("3c:x:00")
    with pytest.raises(ValueError):
        parse_expect("3c")  # missing direction and payload
    with pytest.raises(ValueError):
        parse_expect("80:w:")  # out of 7-bit address range
    with pytest.raises(ValueError):
        parse_expect("3c:w:01,zz")


def test_match_transaction():
    txns = [
        Transaction(0.0, 1.0, 0x3C, False, True, [0x01, 0x02], [True, True]),
        Transaction(2.0, 3.0, 0x3C, True, True, [0xA5], [False]),
    ]
    assert match_transaction(txns, 0x3C, False, [0x01, 0x02])["matched"] is True
    assert match_transaction(txns, 0x3C, True, None)["matched"] is True
    assert match_transaction(txns, 0x3C, True, [0xA5])["index"] == 1
    m = match_transaction(txns, 0x3C, False, [9, 9])
    assert m["matched"] is False and m["mismatch_field"] == "data"
    m = match_transaction(txns, 0x55, False, None)
    assert m["matched"] is False and m["mismatch_field"] == "address"
    assert match_transaction([], 0x3C, False, None)["candidate_index"] is None


def test_cli_expect_pass_fail_and_bad_argument(tmp_path):
    bus = _Bus()
    _write_txn(bus, 0x3C, [0x01, 0x02, 0x03])
    d = _write(tmp_path, bus.exports())
    base = ["i2c", str(d), "--channels", "4,5"]
    assert main([*base, "--expect", "3c:w:01,02,03"]) == 0
    assert main([*base, "--expect", "3c:w:01,02,04"]) == 1
    assert main([*base, "--expect", "3c:w:"]) == 0  # address+direction only
    assert main([*base, "--expect", "zz:w:00"]) == 2
    assert main([*base, "--expect", ""]) == 0  # empty string means no --expect


def test_cli_read_final_nack_exits_zero(tmp_path):
    bus = _Bus()
    _read_txn(bus, 0x3C, [0xA5])
    d = _write(tmp_path, bus.exports())
    assert main(["i2c", str(d), "--channels", "4,5", "--expect", "3c:r:a5"]) == 0


def test_cli_nacked_address_exits_one(tmp_path):
    bus = _Bus()
    bus.start()
    bus.byte(0x3C << 1, False)
    bus.stop()
    d = _write(tmp_path, bus.exports())
    assert main(["i2c", str(d), "--channels", "4,5"]) == 1


def test_cli_truncated_exits_one(tmp_path):
    bus = _Bus()
    bus.start()
    bus.byte(0x3C << 1, True)
    d = _write(tmp_path, bus.exports())
    assert main(["i2c", str(d), "--channels", "4,5"]) == 1


def test_cli_no_transactions_exits_zero(tmp_path):
    d = _write(tmp_path, _Bus().exports())
    assert main(["i2c", str(d), "--channels", "4,5"]) == 0


def test_cli_two_files_and_json_shape(tmp_path, capsys):
    bus = _Bus()
    _write_txn(bus, 0x3C, [0x01])
    d = _write(tmp_path, bus.exports())
    files = [str(d / f"digital_{n}.bin") for n in CHANNELS]
    assert main(["i2c", *files, "--json", "--expect", "3c:w:01"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["transaction_count"] == 1 and out["truncated"] == 0
    assert out["unexpected_nacks"] == 0
    [t] = out["transactions"]
    assert t["address"] == 0x3C and t["read"] is False and t["data"] == [0x01]
    assert out["expect"]["matched"] is True and out["expect"]["index"] == 0


def test_cli_text_report(tmp_path, capsys):
    bus = _Bus()
    _write_txn(bus, 0x3C, [0x01])
    d = _write(tmp_path, bus.exports())
    base = ["i2c", str(d), "--channels", "4,5"]
    assert main([*base, "--expect", "3c:w:01"]) == 0
    out = capsys.readouterr().out
    assert "1 transactions, 0 unexpected NACKs, 0 truncated" in out
    assert "expect: matched transaction 0" in out
    assert main([*base, "--expect", "3c:r:01"]) == 1
    assert "no match" in capsys.readouterr().out


def test_cli_wrong_number_of_files(tmp_path):
    d = _write(tmp_path, _Bus().exports())
    assert main(["i2c", str(d / f"digital_{CHANNELS[0]}.bin")]) == 2
    three = [str(d / f"digital_{n}.bin") for n in (*CHANNELS, 6)]
    assert main(["i2c", *three]) == 2
    assert main(["i2c", str(d), "--channels", "4"]) == 2


@pytest.mark.parametrize(
    ("channels", "error"),
    [
        ("4,4", "must not repeat"),
        ("16,5", "0..15"),
        ("x,5", "comma-separated numbers"),
    ],
)
def test_cli_rejects_invalid_channels(tmp_path, capsys, channels, error):
    d = _write(tmp_path, _Bus().exports())
    assert main(["i2c", str(d), "--channels", channels]) == 2
    assert error in capsys.readouterr().err


def test_cli_channel_range(tmp_path):
    bus = _Bus()
    _write_txn(bus, 0x3C, [0x01])
    d = _write(tmp_path, bus.exports())
    assert main(["i2c", str(d), "--channels", "4-5", "--expect", "3c:w:01"]) == 0


# Per-transaction timing: one distinct duration per interval, so that a value
# measured between the wrong edges cannot pass for the right one.
HOLD, SETUP, HIGH = 3.0, 5.0, 11.0
START_HOLD, RESTART_SETUP, STOP_SETUP, BUS_FREE = 13.0, 17.0, 19.0, 23.0
BUILT = {
    "scl_low": HOLD + SETUP,
    "scl_high": HIGH,
    "data_setup": SETUP,
    "data_hold": HOLD,
    "start_hold": START_HOLD,
    "restart_setup": RESTART_SETUP,
    "stop_setup": STOP_SETUP,
    "bus_free": BUS_FREE,
}


class _TimedBus(_Bus):
    """A bus with the durations above. Every method leaves ``t`` on its last edge,
    except ``stop``, which leaves it where the next START is due."""

    def start(self):
        self._set("sda", 0)
        self.t += START_HOLD
        self._set("scl", 0)

    def _rise_with(self, bit: int):
        self.t += HOLD
        self._set("sda", bit)
        self.t += SETUP
        self._set("scl", 1)

    def clock(self, bit: int):
        self._rise_with(bit)
        self.t += HIGH
        self._set("scl", 0)

    def restart(self):
        self._rise_with(1)
        self.t += RESTART_SETUP
        self.start()

    def stop(self):
        self._rise_with(0)
        self.t += STOP_SETUP
        self._set("sda", 1)
        self.t += BUS_FREE


def _three_transactions() -> _TimedBus:
    """A write, a read on a repeated START, and a second write after a STOP."""
    bus = _TimedBus()
    bus.start()
    bus.byte(0x3C << 1, True)
    bus.byte(0x01, True)
    bus.restart()
    bus.byte((0x3C << 1) | 1, True)
    bus.byte(0xA5, False)
    bus.stop()
    _write_txn(bus, 0x3C, [0x5A])
    return bus


def _minimum_values(t: Transaction) -> dict[str, float | None]:
    return {name: m.min_s for name, m in t.timing.items()}


def _all_limits(values: dict[str, float]) -> list[str]:
    return [a for name, v in values.items() for a in (f"--min-{name.replace('_', '-')}", str(v))]


def _run(tmp_path: Path, sig, *flags: str) -> int:
    d = _write(tmp_path, sig)
    return main(["i2c", str(d), "--channels", "4,5", *flags])


def test_every_interval_matches_the_constructed_value():
    r = decode(*_three_transactions().exports())
    assert r.truncated == 0
    first, second, third = r.transactions
    assert list(first.timing) == list(INTERVALS)
    assert _minimum_values(first) == BUILT | dict.fromkeys(
        ("restart_setup", "stop_setup", "bus_free")
    )
    assert _minimum_values(second) == BUILT | {"bus_free": None}
    assert _minimum_values(third) == BUILT | {"restart_setup": None}
    # The time of each minimum: an SCL edge, or the condition itself.
    assert first.timing["start_hold"].at_s == first.start_s == 10.0
    assert first.timing["scl_low"].at_s == 23.0  # the fall after the START
    assert first.timing["scl_high"].at_s == 31.0
    assert first.timing["data_hold"].at_s == 42.0  # address 0x78: SDA first moves in bit two
    assert first.timing["data_setup"].at_s == 50.0
    assert second.timing["restart_setup"].at_s == second.start_s
    assert second.timing["start_hold"].at_s == second.start_s
    assert second.timing["stop_setup"].at_s == second.end_s
    assert third.timing["bus_free"].at_s == third.start_s == second.end_s + BUS_FREE
    assert not any(m.lower_bound for t in r.transactions for m in t.timing.values())


def test_the_edges_of_a_start_and_stop_are_not_data_edges():
    # Address 0x00, write, all ACK: SDA is low from the START to the STOP, so
    # the only SDA edges in the capture are those two conditions.
    bus = _TimedBus()
    _write_txn(bus, 0x00, [0x00])
    scl, sda = bus.exports()
    assert sda.chunks[0].num_transitions == 2
    [t] = decode(scl, sda).transactions
    assert t.timing["data_setup"].min_s is None and t.timing["data_hold"].min_s is None
    violations = check_limits([t], {"min_data_setup": 1.0, "min_data_hold": 1.0})
    assert [(v.transaction, v.interval) for v in violations] == [
        (None, "data_setup"),
        (None, "data_hold"),
    ]


@pytest.mark.parametrize("condition", ["restart", "stop"])
def test_the_sda_change_preparing_a_condition_is_a_data_change(condition):
    # The only data change is the one made while SCL is low before the condition.
    bus = _TimedBus()
    bus.start()
    if condition == "restart":
        bus.byte(0x00, True)
        bus.restart()  # releases SDA high while SCL is low
        bus.byte(0x00, True)
        bus.stop()
    else:
        bus.byte(0x00, False)  # NACK leaves SDA high, so STOP must pull it low
        bus.stop()
    first = decode(*bus.exports()).transactions[0]
    assert first.timing["data_setup"].min_s == SETUP
    assert first.timing["data_hold"].min_s == HOLD


def test_sda_edge_on_an_scl_edge_reads_the_new_level():
    bus = _TimedBus()
    _write_txn(bus, 0x3C, [0x01])
    scl, sda = bus.exports()
    changes = sda.chunks[0].transitions
    # Move the first data change back onto the SCL fall before it: zero hold.
    changes[1] -= HOLD
    [t] = decode(scl, sda).transactions
    assert (t.timing["data_hold"].min_s, t.timing["data_hold"].at_s) == (0.0, changes[1])
    # Move the STOP edge back onto the SCL rise before it: a STOP with zero setup.
    changes[-1] -= STOP_SETUP
    [t] = decode(scl, sda).transactions
    assert t.timing["stop_setup"].min_s == 0.0


def test_a_stop_without_a_start_begins_a_bus_free_time():
    bus = _TimedBus()
    bus._set("scl", 0)  # the capture opens inside a transaction
    bus.stop()
    _write_txn(bus, 0x3C, [0x01])
    [t] = decode(*bus.exports()).transactions
    assert t.timing["bus_free"].min_s == BUS_FREE


def test_a_chunk_gap_is_not_bus_free_time(tmp_path):
    b1, b2 = _TimedBus(), _TimedBus(t0=5000.0)
    _write_txn(b1, 0x10, [0x01])
    _write_txn(b2, 0x11, [0x02])
    (c1, d1), (c2, d2) = b1.chunk_pair(0.0, b1.t), b2.chunk_pair(4000.0, b2.t)
    sig = (DigitalExport(1, [c1, c2]), DigitalExport(1, [d1, d2]))
    r = decode(*sig)
    assert [t.timing["bus_free"].min_s for t in r.transactions] == [None, None]
    assert _run(tmp_path, sig, "--min-bus-free", "1") == 1


def test_cli_every_limit_met_exits_zero(tmp_path, capsys):
    sig = _three_transactions().exports()
    assert _run(tmp_path, sig, *_all_limits({n: v - 0.5 for n, v in BUILT.items()})) == 0
    assert "timing: 8 limits met" in capsys.readouterr().out
    # A value equal to its limit meets it.
    assert _run(tmp_path, sig, *_all_limits(BUILT)) == 0


@pytest.mark.parametrize("name", INTERVALS)
def test_cli_each_limit_fails_on_its_own_interval(tmp_path, capsys, name):
    sig = _three_transactions().exports()
    flag = f"--min-{name.replace('_', '-')}"
    assert _run(tmp_path, sig, flag, str(BUILT[name] + 0.5), "--json") == 1
    violations = json.loads(capsys.readouterr().out)["violations"]
    assert violations
    assert {(v["interval"], v["observed_s"]) for v in violations} == {(name, BUILT[name])}


def test_cli_negative_control_a_late_sda_change_fails_setup_but_still_decodes(tmp_path, capsys):
    bus = _TimedBus()
    _write_txn(bus, 0x3C, [0x01])
    bus.start()
    bus.byte(0x3C << 1, True)
    mark = bus.t  # an SCL fall: the second bit of 0x5a raises SDA one slot later
    bus.byte(0x5A, True)
    bus.stop()
    slot = HOLD + SETUP + HIGH
    change, rise = mark + slot + HOLD, mark + slot + HOLD + SETUP
    bus.sda_t[bus.sda_t.index(change)] = rise - 0.5
    flags = ("--expect", "3c:w:5a", "--min-data-setup", "1")
    assert _run(tmp_path, bus.exports(), *flags, "--json") == 1
    out = json.loads(capsys.readouterr().out)
    assert out["expect"]["matched"] is True and out["unexpected_nacks"] == 0
    assert out["violations"] == [
        {
            "transaction": 1,
            "interval": "data_setup",
            "limit_s": 1.0,
            "observed_s": 0.5,
            "at_s": rise,
            "lower_bound": False,
        }
    ]
    assert out["transactions"][1]["timing"]["data_setup"] == {
        "min_s": 0.5,
        "at_s": rise,
        "lower_bound": False,
    }
    assert _run(tmp_path, bus.exports(), *flags) == 1
    text = capsys.readouterr().out
    assert (
        f"timing violation: transaction 1 at {rise:.6g} s: "
        "data setup 0.5 s is below --min-data-setup 1 s"
    ) in text
    assert "expect: matched transaction 1" in text


def test_cli_without_limits_keeps_its_text_output(tmp_path, capsys):
    assert _run(tmp_path, _three_transactions().exports(), "--expect", "3c:r:a5") == 0
    assert capsys.readouterr().out.splitlines() == [
        "3 transactions, 0 unexpected NACKs, 0 truncated",
        "  write 0x3c: 01",
        "  read 0x3c: a5",
        "  write 0x3c: 5a",
        "expect: matched transaction 1",
    ]
    assert _run(tmp_path, _three_transactions().exports(), "--json") == 0
    assert "violations" not in json.loads(capsys.readouterr().out)


def test_cli_bus_free_limit_with_one_transaction_is_not_observed(tmp_path, capsys):
    bus = _TimedBus()
    _write_txn(bus, 0x3C, [0x01])
    assert _run(tmp_path, bus.exports(), "--min-bus-free", "1e-6") == 1
    assert "timing violation: no bus free observed for --min-bus-free 1e-06 s" in (
        capsys.readouterr().out
    )


def test_cli_limit_without_a_decoded_transaction_exits_one(tmp_path, capsys):
    assert _run(tmp_path, _Bus().exports(), "--min-scl-high", "1e-6") == 1
    assert "timing violation: no transaction decoded for --min-scl-high 1e-06 s" in (
        capsys.readouterr().out
    )


@pytest.mark.parametrize("limit", ["nan", "inf", "-1"])
def test_cli_rejects_an_impossible_limit_before_reading_a_file(tmp_path, capsys, limit):
    missing = str(tmp_path / "missing")
    assert main(["i2c", missing, "--channels", "4,5", "--min-stop-setup", limit]) == 2
    assert "--min-stop-setup must " in capsys.readouterr().err
