"""Portable bench profiles. Parsing, validation and decoder inputs are stdlib-only."""

from __future__ import annotations

import math
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


def parse_channels(value: str) -> list[int]:
    """Expand ``0-3,7`` while preserving the user's channel/name order."""
    channels: list[int] = []
    for item in value.split(","):
        item = item.strip()
        if not re.fullmatch(r"\d+(?:-\d+)?", item):
            raise ValueError("channels must be comma-separated numbers or ranges, e.g. 0-3,7")
        ends = [int(n) for n in item.split("-")]
        first, last = ends[0], ends[-1]
        if not 0 <= first <= last <= 15:
            raise ValueError("digital channels must be in 0..15, with ascending ranges")
        channels.extend(range(first, last + 1))
    if len(set(channels)) != len(channels):
        raise ValueError("digital channels must not repeat")
    return channels


@dataclass
class Analyzer:
    name: str
    label: str
    settings: dict[str, str | int | float | bool]


@dataclass
class Trigger:
    signal: str
    edge: str = "rising"
    pre_trigger_s: float = 0.01
    post_trigger_s: float = 0.05
    timeout_s: float = 30.0

    def validate(self, signals: dict[str, int]) -> None:
        if not isinstance(self.signal, str) or self.signal not in signals:
            raise ValueError("trigger signal must name an enabled signal")
        if self.edge not in ("rising", "falling"):
            raise ValueError("trigger edge must be rising or falling")
        for name in ("pre_trigger_s", "post_trigger_s", "timeout_s"):
            value = getattr(self, name)
            if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
                raise ValueError(f"{name} must be finite and nonnegative")
        if self.post_trigger_s <= 0 or self.timeout_s <= self.post_trigger_s:
            raise ValueError("require timeout_s > post_trigger_s > 0")
        if not math.isfinite(self.pre_trigger_s + self.post_trigger_s):
            raise ValueError("total trigger window must be finite")


@dataclass
class Profile:
    name: str = "capture"
    signals: dict[str, int] = field(default_factory=lambda: {f"digital_{i}": i for i in range(4)})
    sample_rate: int = 100_000_000
    duration_s: float = 1.0
    threshold_v: float = 3.3
    analyzers: list[Analyzer] = field(default_factory=list)
    trigger: Trigger | None = None

    @property
    def channels(self) -> list[int]:
        return sorted(self.signals.values())

    @property
    def signal_names(self) -> list[str]:
        return sorted(self.signals, key=lambda name: self.signals[name])

    def validate(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("profile name must be a nonempty string")
        if not self.signals:
            raise ValueError("at least one signal is required")
        for name, channel in self.signals.items():
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
                raise ValueError(
                    f"invalid signal name {name!r}; use letters, digits and underscores"
                )
            if type(channel) is not int or not 0 <= channel <= 15:
                raise ValueError(f"signal {name!r}: channel must be an integer in 0..15")
        if len(set(self.signals.values())) != len(self.signals):
            raise ValueError("signals must have distinct channels")
        if type(self.sample_rate) is not int or self.sample_rate <= 0:
            raise ValueError("sample_rate must be a positive integer (samples/s)")
        if (
            type(self.duration_s) not in (int, float)
            or not math.isfinite(self.duration_s)
            or self.duration_s <= 0
        ):
            raise ValueError("duration_s must be finite and positive")
        if type(self.threshold_v) not in (int, float) or self.threshold_v not in (1.2, 1.8, 3.3):
            raise ValueError("threshold_v must be a Logic Pro preset: 1.2, 1.8 or 3.3")
        labels = [a.label for a in self.analyzers]
        if len(set(labels)) != len(labels):
            raise ValueError("analyzer labels must be unique")
        if self.trigger is not None:
            self.trigger.validate(self.signals)


def _table(value: Any, context: str, allowed: set[str] | None = None) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{context} must be a table")
    if allowed is not None and (unknown := value.keys() - allowed):
        raise ValueError(f"unknown {context} field(s): {', '.join(sorted(unknown))}")
    return dict(value)


def load_profile(path: str | Path) -> Profile:
    with open(path, "rb") as stream:
        doc = _table(
            tomllib.load(stream),
            "profile",
            {"version", "name", "signals", "capture", "analyzers", "trigger"},
        )
    if type(doc.get("version")) is not int or doc["version"] != 1:
        raise ValueError("profile version must be 1")
    capture = _table(
        doc.get("capture", {}), "capture", {"sample_rate", "duration_s", "threshold_v"}
    )
    profile = Profile(
        name=doc.get("name", Path(path).stem),
        signals=_table(doc.get("signals", {}), "signals"),
        **capture,
    )
    if "trigger" in doc:
        trigger = _table(
            doc["trigger"],
            "trigger",
            {"signal", "edge", "pre_trigger_s", "post_trigger_s", "timeout_s"},
        )
        if "signal" not in trigger:
            raise ValueError("trigger.signal is required")
        profile.trigger = Trigger(**trigger)
    profile.validate()
    analyzers = doc.get("analyzers", [])
    if not isinstance(analyzers, list):
        raise ValueError("analyzers must be an array of tables ([[analyzers]])")
    for entry in analyzers:
        entry = _table(entry, "analyzer", {"name", "label", "channels", "settings"})
        name = entry.get("name")
        label = entry.get("label", name)
        if not isinstance(name, str) or not name.strip():
            raise ValueError("analyzer name must be a nonempty string")
        if not isinstance(label, str) or not label.strip():
            raise ValueError("analyzer label must be a nonempty string")
        settings = _table(entry.get("settings", {}), "analyzer settings")
        for key, value in settings.items():
            if type(value) not in (str, int, float, bool) or (
                isinstance(value, float) and not math.isfinite(value)
            ):
                raise ValueError(f"analyzer setting {key!r} must be a finite scalar")
        # Separate channel references from literal dropdown values/bit rates.
        for key, signal in _table(entry.get("channels", {}), "analyzer channels").items():
            if key in settings:
                raise ValueError(f"analyzer setting {key!r} is also listed in channels")
            if not isinstance(signal, str) or signal not in profile.signals:
                raise ValueError(f"analyzer channel {key!r} references unknown signal {signal!r}")
            settings[key] = profile.signals[signal]
        profile.analyzers.append(Analyzer(name, label, settings))
    profile.validate()
    return profile


def select_analyzer(profile: Profile, name: str, label: str | None = None) -> Analyzer:
    """The one ``name`` analyzer an offline decoder reads channels and settings from.

    Without ``label`` the profile must hold exactly one such analyzer. A
    ``label`` picks one of several, and must name an analyzer of that type.
    """
    matches = [a for a in profile.analyzers if a.name.casefold() == name.casefold()]
    if label is not None:
        matches = [a for a in matches if a.label == label]
        if matches:
            return matches[0]
        if any(a.label == label for a in profile.analyzers):
            raise ValueError(f"profile {profile.name}: analyzer {label!r} is not a {name} analyzer")
        raise ValueError(f"profile {profile.name} has no analyzer labeled {label!r}")
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise ValueError(f"profile {profile.name} has no {name} analyzer")
    labels = ", ".join(a.label for a in matches)
    raise ValueError(
        f"profile {profile.name} has {len(matches)} {name} analyzers ({labels}); "
        "pick one with --analyzer"
    )


def analyzer_channel(analyzer: Analyzer, key: str) -> int | None:
    """The digital channel wired to analyzer input ``key``, or None when unmapped."""
    channel = analyzer.settings.get(key)
    if channel is None:
        return None
    if type(channel) is not int or not 0 <= channel <= 15:
        raise ValueError(
            f"analyzer {analyzer.label!r}: {key} must name a signal under [analyzers.channels]"
        )
    return channel


def _required_channel(analyzer: Analyzer, key: str) -> int:
    channel = analyzer_channel(analyzer, key)
    if channel is None:
        raise ValueError(f"analyzer {analyzer.label!r} has no {key} channel")
    return channel


def _signal_channel(profile: Profile, name: str) -> int:
    try:
        return profile.signals[name]
    except KeyError:
        raise ValueError(f"profile {profile.name} has no {name} signal") from None


def uart_channel(analyzer: Analyzer) -> int:
    return _required_channel(analyzer, "Input Channel")


def spi_channels(analyzer: Analyzer) -> tuple[int, int, int | None, int]:
    """(sclk, mosi, miso, cs_n) channels; MISO is None when the analyzer has none."""
    return (
        _required_channel(analyzer, "Clock"),
        _required_channel(analyzer, "MOSI"),
        analyzer_channel(analyzer, "MISO"),
        _required_channel(analyzer, "Enable"),
    )


def i2c_channels(analyzer: Analyzer) -> tuple[int, int]:
    return _required_channel(analyzer, "SCL"), _required_channel(analyzer, "SDA")


def loader_channels(profile: Profile) -> tuple[int, int, int]:
    """The program loader's (clk, serial_data, mode) channels, from ``[signals]``.

    The loader has no stock analyzer; MODE gates the decoder's enable input.
    """
    return (
        _signal_channel(profile, "clk"),
        _signal_channel(profile, "serial_data"),
        _signal_channel(profile, "mode"),
    )


def pin_through_channels(profile: Profile) -> tuple[int, int, int, int, int | None]:
    """The pin-through check's (clk, input, output, reset, enable) channels, from ``[signals]``.

    Like the loader, pin-through has no stock analyzer. ``ena`` is optional:
    None when the profile has no enable signal.
    """
    return (
        _signal_channel(profile, "clk"),
        _signal_channel(profile, "ui_in_0"),
        _signal_channel(profile, "uo_out_0"),
        _signal_channel(profile, "rst_n"),
        profile.signals.get("ena"),
    )


def signal_channels(profile: Profile, names: list[str]) -> list[int]:
    """The channels of the named ``[signals]`` entries, in the order given.

    Unlike the fixed sets above, ``slt timing --signal`` names the signals
    it measures on the command line.
    """
    return [_signal_channel(profile, name) for name in names]


@dataclass
class UartOptions:
    """What an ``Async Serial`` analyzer says about decoding; None: it does not say."""

    baud: float | None = None
    parity: str | None = None
    stop_bits: float | None = None


@dataclass
class SpiOptions:
    """What an ``SPI`` analyzer says about decoding; None: it does not say."""

    mode: int | None = None
    bits: int | None = None
    lsb_first: bool | None = None
    cs_active_low: bool = True  # no CLI flag; only the profile can change it


def _matches_label(value: object, label: str) -> bool:
    """Accept the complete dropdown label with or without its known parenthetical suffix."""
    return value == label or value == label.partition(" (")[0]


def _choice[T](analyzer: Analyzer, key: str, choices: dict[str, T]) -> T | None:
    value = analyzer.settings.get(key)
    if value is None:
        return None
    for label, result in choices.items():
        if _matches_label(value, label):
            return result
    raise ValueError(f"analyzer {analyzer.label!r}: unrecognised {key} {value!r}")


def uart_options(analyzer: Analyzer) -> UartOptions:
    """``slt uart`` options from an ``Async Serial`` analyzer.

    The offline decoder is fixed at 8 data bits, LSB first, on a non-inverted
    line, so any other analyzer value is an error rather than a decode that
    disagrees with what Logic 2 showed.
    """
    options = UartOptions()
    if (rate := analyzer.settings.get("Bit Rate (Bits/s)")) is not None:
        if type(rate) is not int or not 1 <= rate <= 100_000_000:
            raise ValueError(
                f"analyzer {analyzer.label!r}: Bit Rate (Bits/s) must be an integer "
                f"from 1 to 100,000,000 (got {rate!r})"
            )
        options.baud = float(rate)
    options.parity = _choice(
        analyzer,
        "Parity Bit",
        {
            "No Parity Bit (Standard)": "none",
            "No Parity": "none",
            "Odd Parity Bit": "odd",
            "Odd Parity": "odd",
            "Even Parity Bit": "even",
            "Even Parity": "even",
        },
    )
    options.stop_bits = _choice(
        analyzer, "Stop Bits", {"1 Stop Bit (Standard)": 1, "1.5 Stop Bits": 1.5, "2 Stop Bits": 2}
    )
    for key, supported in (
        ("Bits per Frame", "8 Bits per Transfer (Standard)"),
        ("Significant Bit", "Least Significant Bit Sent First (Standard)"),
        ("Signal inversion", "Non Inverted (Standard)"),
        ("Mode", "Normal"),
    ):
        value = analyzer.settings.get(key)
        if value is not None and not _matches_label(value, supported):
            raise ValueError(
                f"analyzer {analyzer.label!r}: {key} = {value!r} is not supported; "
                f"the offline decoder needs {supported!r}"
            )
    return options


def spi_options(analyzer: Analyzer) -> SpiOptions:
    """``slt spi`` options from an ``SPI`` analyzer.

    ``Clock State`` and ``Clock Phase`` are CPOL and CPHA; a missing one is its
    standard value, 0.
    """
    options = SpiOptions()
    cpol = _choice(
        analyzer,
        "Clock State",
        {
            "Clock is Low when inactive (CPOL = 0)": 0,
            "Clock is High when inactive (CPOL = 1)": 1,
        },
    )
    cpha = _choice(
        analyzer,
        "Clock Phase",
        {
            "Data is Valid on Clock Leading Edge (CPHA = 0)": 0,
            "Data is Valid on Clock Trailing Edge (CPHA = 1)": 1,
        },
    )
    if cpol is not None or cpha is not None:
        options.mode = 2 * (cpol or 0) + (cpha or 0)
    options.bits = _choice(
        analyzer,
        "Bits per Transfer",
        {
            f"{bits} Bits per Transfer" + (" (Standard)" if bits == 8 else ""): bits
            for bits in range(1, 65)
        },
    )
    options.lsb_first = _choice(
        analyzer,
        "Significant Bit",
        {
            "Most Significant Bit First (Standard)": False,
            "Least Significant Bit First": True,
        },
    )
    active_low = _choice(
        analyzer,
        "Enable Line",
        {
            "Enable line is Active Low (Standard)": True,
            "Enable line is Active High": False,
        },
    )
    if active_low is not None:
        options.cs_active_low = active_low
    return options
