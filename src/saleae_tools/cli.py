"""``slt`` command line. Only acquisition and .sal export need the optional SDK."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import asdict
from decimal import ROUND_FLOOR, Decimal, InvalidOperation, localcontext
from pathlib import Path
from typing import TYPE_CHECKING, Any

from saleae_tools import __version__
from saleae_tools.align import compare
from saleae_tools.binexport import (
    AnalogExport,
    DigitalExport,
    read_digital,
    read_export,
)
from saleae_tools.expect import Match, match_expected
from saleae_tools.profile import (
    Analyzer,
    Profile,
    SpiOptions,
    Trigger,
    UartOptions,
    i2c_channels,
    load_profile,
    loader_channels,
    parse_channels,
    pin_through_channels,
    select_analyzer,
    signal_channels,
    spi_channels,
    spi_options,
    uart_channel,
    uart_options,
)
from saleae_tools.vcd import export_trace, write_vcd
from saleae_tools.vcdread import Selection, Trace, Vcd

if TYPE_CHECKING:
    from saleae_tools.manifest import Recorder
    from saleae_tools.timing import Violation

RECORD_HELP = (
    "append this check's inputs, settings and pass/fail to the run.json beside the exports; "
    "the run must be complete and the exports unchanged since it hashed them"
)
TIMING_RECORD_HELP = RECORD_HELP + "; needs at least one bound, or there is no verdict to keep"


def _print_match(label: str, m: Match, noun: str) -> None:
    if m.matched:
        print(f"{label}: matched from {noun} {m.start_offset}, {m.repeats} repeats")
    elif m.start_offset is None:
        print(f"{label}: pattern not found in decoded stream")
    else:
        print(f"{label}: first mismatch at {noun} offset {m.mismatch_offset}")


def _describe(path: Path) -> dict[str, object]:
    e = read_export(path)
    if isinstance(e, DigitalExport):
        return {
            "path": str(path),
            "kind": "digital",
            "version": e.version,
            "chunks": len(e.chunks),
            "begin_time": e.begin_time,
            "end_time": e.end_time,
            "num_transitions": e.num_transitions,
            "sample_rate": e.chunks[0].sample_rate if e.chunks else None,
        }
    assert isinstance(e, AnalogExport)
    w = e.waveforms[0] if e.waveforms else None
    return {
        "path": str(path),
        "kind": "analog",
        "version": e.version,
        "waveforms": len(e.waveforms),
        "begin_time": w.begin_time if w else None,
        "end_time": w.end_time if w else None,
        "sample_rate": w.sample_rate if w else None,
        "downsample": w.downsample if w else None,
        "num_samples": e.num_samples,
    }


def cmd_info(args: argparse.Namespace) -> int:
    rows = [_describe(Path(p)) for p in args.files]
    if args.json:
        _emit_json(rows)
        return 0
    for r in rows:
        if r["kind"] == "digital":
            print(
                f"{r['path']}: digital v{r['version']} chunks={r['chunks']} "
                f"t={r['begin_time']:.6f}..{r['end_time']:.6f}s "
                f"transitions={r['num_transitions']}"
            )
        else:
            print(
                f"{r['path']}: analog v{r['version']} waveforms={r['waveforms']} "
                f"t={r['begin_time']:.6f}..{r['end_time']:.6f}s "
                f"rate={r['sample_rate']}/{r['downsample']} samples={r['num_samples']}"
            )
    return 0


def _channel_index(path: Path) -> int:
    """``digital_7.bin`` -> 7; anything else sorts last in name order."""
    stem = path.stem
    if "_" in stem and stem.rsplit("_", 1)[1].isdigit():
        return int(stem.rsplit("_", 1)[1])
    return 1 << 30


def _emit_json(payload: object) -> None:
    json.dump(payload, sys.stdout, indent=2)
    sys.stdout.write("\n")


def _resolve_channel_paths(
    args: argparse.Namespace, allowed_counts: tuple[int, ...], channels_desc: str, files_desc: str
) -> list[Path]:
    """Resolve ordered paths from a directory and --channels, or from explicit files."""
    if args.channels is not None:
        channels = parse_channels(args.channels)
        if len(args.files) != 1 or len(channels) not in allowed_counts:
            raise ValueError(f"--channels needs one directory and {channels_desc}")
        return [Path(args.files[0]) / f"digital_{n}.bin" for n in channels]
    if len(args.files) in allowed_counts:
        return [Path(f) for f in args.files]
    raise ValueError(f"give {files_desc} or --channels DIR")


def _run_dir(args: argparse.Namespace) -> Path:
    """The run directory ``--profile`` reads, after rejecting what it replaces."""
    if getattr(args, "channels", None) is not None:
        raise ValueError("--profile takes its channels from the TOML; drop --channels")
    targets = getattr(args, "files", None) or [args.file]  # uart has one `file` positional
    if len(targets) != 1:
        raise ValueError("--profile takes one run directory, not channel files")
    if not Path(targets[0]).is_dir():
        raise ValueError(f"--profile needs a run directory, not {targets[0]!r}")
    return Path(targets[0])


def _decode_profile(args: argparse.Namespace) -> Profile:
    """The ``--profile`` TOML for an offline decoder."""
    try:
        return load_profile(args.profile)
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise ValueError(f"cannot read profile {args.profile}: {e}") from e


def _profile_analyzer(args: argparse.Namespace, name: str) -> tuple[Path, Analyzer] | None:
    """(run directory, the profile's ``name`` analyzer) under ``--profile``, else None."""
    if args.profile is None:
        if args.analyzer is not None:
            raise ValueError("--analyzer selects among a profile's analyzers; give --profile")
        return None
    run = _run_dir(args)
    return run, select_analyzer(_decode_profile(args), name, args.analyzer)


def _resolve_options(
    args: argparse.Namespace, defaults: dict[str, Any], options: UartOptions | SpiOptions
) -> None:
    """Set each decoder option to its explicit flag, else the profile's, else the default."""
    for key, default in defaults.items():
        value = getattr(args, key)
        if value is None:
            value = getattr(options, key, None)
        setattr(args, key, default if value is None else value)


def _parse_hex_words(text: str | None, flag: str, bits: int = 8) -> list[int] | None:
    """Comma-separated hex words -> ints; None when the flag is unset."""
    if not text:
        return None
    vals = [int(x, 16) for x in text.split(",") if x.strip()]
    if not vals or not all(0 <= v < (1 << bits) for v in vals):
        raise ValueError(f"{flag} words must be hex values that fit in --bits")
    return vals


def _timing_inputs(args: argparse.Namespace) -> list[tuple[str, Path]]:
    """(role, export) for each file ``slt timing`` measures, in report order.

    Under ``--profile`` the positional is a run directory and each role is a
    ``--signal`` name, resolved through the profile's ``[signals]``; the two
    flags go together. Otherwise each role is the file's stem, so two files
    that share a stem are refused: the recorder would keep only the last.
    """
    if args.signal is not None and args.profile is None:
        raise ValueError("--signal names a --profile's signals; give --profile")
    if args.profile is not None and args.signal is None:
        raise ValueError("--profile needs --signal: the signals to measure, e.g. uart_tx,uart_rx")
    if args.profile is None:
        inputs = [(Path(p).stem, Path(p)) for p in args.files]
        if len({role for role, _ in inputs}) != len(inputs):
            raise ValueError("--record keeps each export under its file stem; give distinct stems")
        return inputs
    run, profile = _run_dir(args), _decode_profile(args)
    names = [name.strip() for name in args.signal.split(",")]
    if "" in names:
        raise ValueError("--signal must be comma-separated signal names, e.g. uart_tx,uart_rx")
    if len(set(names)) != len(names):
        raise ValueError("--signal names must not repeat")
    channels = signal_channels(profile, names)
    return [(n, run / f"digital_{c}.bin") for n, c in zip(names, channels, strict=True)]


def _recorder(
    args: argparse.Namespace, verb: str, inputs: Mapping[str, Path | None]
) -> Recorder | None:
    """The pending ``--record`` entry for a check about to run; None when read-only.

    ``inputs`` maps each role to the export read for it, None for a role the
    check runs without. Raises ValueError unless they are artifacts of one
    completed run, so a run that cannot take the result is refused before the
    check is evaluated. Read the exports with ``_load``, not ``read_digital``.
    """
    if not args.record:
        return None
    from saleae_tools.manifest import Recorder

    read = {role: path for role, path in inputs.items() if path is not None}
    return Recorder.open(verb, read, args.profile)


def _load(recorder: Recorder | None, role: str, path: str | Path) -> DigitalExport:
    """Read one digital export; under ``--record``, the read whose bytes are hashed."""
    return read_digital(path) if recorder is None else recorder.read_digital(role)


def _load_all(recorder: Recorder | None, inputs: Mapping[str, Path]) -> list[DigitalExport]:
    return [_load(recorder, role, path) for role, path in inputs.items()]


def _conclude(recorder: Recorder | None, passed: bool, settings: dict[str, object]) -> int:
    """Exit status of an evaluated check, appended to run.json first under ``--record``.

    The recorded verdict and the exit status are the same ``passed``. A result
    that could not be written exits 2: neither a pass nor a fail was kept.
    """
    if recorder is not None:
        try:
            recorder.append(passed, settings)
        except (ValueError, OSError) as e:
            print(f"error: check result not recorded: {e}", file=sys.stderr)
            return 2
        verdict = "passed" if passed else "failed"
        print(f"recorded {recorder.verb} check ({verdict}) in {recorder.path}", file=sys.stderr)
    return 0 if passed else 1


def cmd_vcd(args: argparse.Namespace) -> int:
    paths = sorted((Path(p) for p in args.files), key=lambda p: (_channel_index(p), p.name))
    exports = [read_digital(p) for p in paths]
    names = args.names.split(",") if args.names else [p.stem for p in paths]
    if len(names) != len(exports):
        print(f"--names has {len(names)} entries for {len(exports)} files", file=sys.stderr)
        return 2
    n = write_vcd(args.output, exports, names, timescale=args.timescale, module=args.module)
    print(f"wrote {args.output}: {len(exports)} signals, {n} events", file=sys.stderr)
    return 0


def cmd_dump(args: argparse.Namespace) -> int:
    e = read_digital(Path(args.file))
    limit = args.limit
    emitted = 0
    for c in e.chunks:
        for t, s in c.states():
            print(f"{t:.9f}\t{s}")
            emitted += 1
            if limit and emitted >= limit:
                return 0
    return 0


def cmd_devices(args: argparse.Namespace) -> int:
    from saleae_tools import automation

    with automation.connect(port=args.port) as m:
        devs = automation.list_devices(m, include_simulation=args.simulation)
    if args.json:
        _emit_json([d.__dict__ for d in devs])
    else:
        for d in devs:
            tag = " (simulation)" if d.is_simulation else ""
            print(f"{d.device_id}\t{d.device_type}{tag}")
    return 0


def _capture_profile(args: argparse.Namespace) -> Profile:
    if args.profile:
        if args.channels is not None or args.names is not None:
            raise ValueError("edit [signals] in the profile instead of using --channels/--names")
        profile = load_profile(args.profile)
    else:
        channels = parse_channels(args.channels if args.channels is not None else "0-3")
        names = (
            args.names.split(",") if args.names is not None else [f"digital_{c}" for c in channels]
        )
        if len(names) != len(channels) or len(set(names)) != len(names):
            raise ValueError("--names must give one unique name per channel, in --channels order")
        profile = Profile(signals=dict(zip(names, channels, strict=True)))
    for option, field in (
        ("rate", "sample_rate"),
        ("seconds", "duration_s"),
        ("threshold", "threshold_v"),
    ):
        if (value := getattr(args, option, None)) is not None:
            setattr(profile, field, value)
    if getattr(args, "timed", False):
        profile.trigger = None
    if (signal := getattr(args, "trigger", None)) is not None:
        profile.trigger = profile.trigger or Trigger(signal=signal)
        profile.trigger.signal = signal
    for option, field in (
        ("edge", "edge"),
        ("pre", "pre_trigger_s"),
        ("post", "post_trigger_s"),
        ("timeout", "timeout_s"),
    ):
        if (value := getattr(args, option, None)) is not None:
            if profile.trigger is None:
                raise ValueError(f"--{option} requires --trigger or a profile [trigger] table")
            setattr(profile.trigger, field, value)
    if profile.trigger and getattr(args, "seconds", None) is not None:
        raise ValueError("use --post for triggered captures; --seconds is for --timed captures")
    profile.validate()
    return profile


def cmd_capture(args: argparse.Namespace) -> int:
    from saleae_tools.session import run_session

    profile = _capture_profile(args)
    if args.dry_run:
        _emit_json(asdict(profile))
        return 0
    if not args.output:
        raise ValueError("--output is required unless --dry-run is used")
    result = run_session(
        profile,
        args.output,
        device_id=getattr(args, "device", None),
        port=args.port,
        headless=args.headless,
        source=getattr(args, "file", None),
        save=args.save,
        vcd=args.vcd,
        note=args.note,
        on_started=lambda: print(
            "Capture started; waiting for trigger and post-trigger recording.",
            file=sys.stderr,
            flush=True,
        ),
    )
    if args.json:
        _emit_json(result)
    else:
        print(
            f"exported to {result['output']} (run.json records settings and artifacts)",
            file=sys.stderr,
        )
    return 0


def cmd_timing(args: argparse.Namespace) -> int:
    from saleae_tools.timing import BOUNDED, check_bounds, measure, validate_bounds

    bounds = {
        f"{side}_{key}": limit
        for key in BOUNDED
        for side in ("min", "max")
        if (limit := getattr(args, f"{side}_{key}")) is not None
    }
    try:
        validate_bounds(bounds)
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    recorder: Recorder | None = None
    rows: list[dict[str, object]]
    # Under --record, --profile or --signal an export that cannot be read, or a
    # flag that does not fit, is exit 2, so that exit 1 means a measured miss.
    # Plain, a read error is left to main (exit 1), as it always was.
    if args.record or args.profile is not None or args.signal is not None:
        try:
            if args.record and not bounds:
                raise ValueError("--record needs a bound: without one there is no verdict to keep")
            inputs = _timing_inputs(args)
            recorder = _recorder(args, "timing", dict(inputs))
            rows = [
                {
                    "path": str(path),
                    **({"signal": role} if args.profile is not None else {}),
                    **measure(_load(recorder, role, path)),
                }
                for role, path in inputs
            ]
        except (ValueError, OSError) as e:
            print(f"error: {e}", file=sys.stderr)
            return 2
    else:
        rows = [{"path": p, **measure(read_digital(p))} for p in args.files]
    ok = True
    if bounds:
        for row in rows:
            row["violations"] = violations = check_bounds(row, bounds)
            ok = ok and not violations
    _emit_json(rows)
    settings: dict[str, object] = dict(bounds)
    return _conclude(recorder, ok, settings)


def cmd_uart(args: argparse.Namespace) -> int:
    from saleae_tools.uart import decode

    try:
        expected = (
            [int(x, 16) for x in args.expect.split(",") if x.strip()] if args.expect else None
        )
        if expected is not None and not all(0 <= b <= 255 for b in expected):
            raise ValueError("--expect bytes must be 00..ff")
        if expected == []:
            raise ValueError("--expect is empty")
        path, options, analyzer = args.file, UartOptions(), None
        if (selected := _profile_analyzer(args, "Async Serial")) is not None:
            run, analyzer = selected
            path = str(run / f"digital_{uart_channel(analyzer)}.bin")
            options = uart_options(analyzer)
        _resolve_options(args, {"baud": None, "parity": "none", "stop_bits": 1}, options)
        if args.stop_bits not in (1, 2):
            raise ValueError(
                f"Stop Bits = {args.stop_bits} is not supported; the offline decoder needs 1 or 2"
            )
        if args.baud is None:
            if analyzer is None:
                raise ValueError("--baud is required without --profile")
            raise ValueError(
                f'analyzer {analyzer.label!r} sets no "Bit Rate (Bits/s)"; give --baud'
            )
        if args.baud_tolerance is not None and not (
            math.isfinite(args.baud_tolerance) and args.baud_tolerance > 0
        ):
            raise ValueError("--baud-tolerance must be a positive finite relative error")
        if args.max_frame_drift is not None and not (
            math.isfinite(args.max_frame_drift) and 0 < args.max_frame_drift <= 0.5
        ):
            raise ValueError(
                "--max-frame-drift must be a finite number of bits above 0 and at most 0.5"
            )
        recorder = _recorder(args, "uart", {"input": Path(path)})
        result = decode(
            _load(recorder, "input", path),
            args.baud,
            parity=args.parity,
            stop_bits=args.stop_bits,
        )
    except (ValueError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    frames = result.frames
    framing = sum(f.framing_error for f in frames)
    parity = sum(f.parity_error for f in frames)
    n_bits = 1 + 8 + (1 if args.parity != "none" else 0) + args.stop_bits
    measured_baud = None if result.bit_time_s is None else 1.0 / result.bit_time_s
    baud_error = None if measured_baud is None else measured_baud / args.baud - 1.0
    # A fraction of a measured bit period; 0.5 is where the last sampled bit
    # leaves its real bit and decoding starts to fail.
    frame_drifts = [
        ((n_bits - 0.5) * abs((1.0 / f.bit_time_s) / args.baud - 1.0), f.time_s)
        for f in frames
        if f.bit_time_s is not None
    ]
    worst = max(frame_drifts, key=lambda item: item[0], default=None)
    worst_drift = None if worst is None else worst[0]
    report: dict[str, object] = {
        "path": path,
        "baud": args.baud,
        "measured_bit_time_s": result.bit_time_s,
        "measured_baud": measured_baud,
        "baud_error": baud_error,
        "worst_drift_bits": worst_drift,
        "worst_drift_time_s": None if worst is None else worst[1],
        "frames_excluded": result.frames_excluded,
        "frame_count": len(frames),
        "framing_errors": framing,
        "parity_errors": parity,
        "truncated": result.truncated,
        "bytes": " ".join(f"{f.byte:02x}" for f in frames),
        "frames": [asdict(f) for f in frames],
    }
    ok = framing == 0 and parity == 0
    match: Match | None = None
    if args.baud_tolerance is not None:
        ok = ok and baud_error is not None and abs(baud_error) <= args.baud_tolerance
    if args.max_frame_drift is not None:
        ok = ok and worst_drift is not None and worst_drift <= args.max_frame_drift
    if expected is not None:
        match = match_expected([f.byte for f in frames], expected)
        report["expect"] = asdict(match)
        ok = ok and match.matched
    if args.json:
        _emit_json(report)
    else:
        if measured_baud is None or baud_error is None or worst_drift is None:
            meas = "baud not measurable"
        else:
            meas = (
                f"baud {measured_baud:.0f} ({baud_error:+.2%}), worst drift {worst_drift:.3f} bits"
            )
        print(
            f"{len(frames)} frames, {framing} framing errors, {parity} parity errors, "
            f"{result.truncated} truncated, {meas}, {result.frames_excluded} frames excluded"
        )
        if match is not None:
            _print_match("expect", match, "byte")
    return _conclude(
        recorder,
        ok,
        {
            "baud": args.baud,
            "parity": args.parity,
            "stop_bits": args.stop_bits,
            "baud_tolerance": args.baud_tolerance,
            "max_frame_drift": args.max_frame_drift,
            "expect": expected,
        },
    )


def _print_timing(
    violations: Sequence[Violation], limits: Mapping[str, float], decoded: int
) -> None:
    """Text report of the ``--min-<interval>`` limits: a line per violation, else that they were met.

    ``decoded`` is the number of transactions the limits were checked against.
    """
    if not violations:
        print(f"timing: {len(limits)} limit{'s' if len(limits) != 1 else ''} met")
    for v in violations:
        flag = f"--min-{v.interval.replace('_', '-')}"
        interval = v.interval.replace("_", " ")
        if v.transaction is None:
            missing = f"no {interval} observed" if decoded else "no transaction decoded"
            print(f"timing violation: {missing} for {flag} {v.limit_s:.6g} s")
        elif v.observed_s is None:
            print(
                f"timing violation: transaction {v.transaction} never has a "
                f"{interval} for {flag} {v.limit_s:.6g} s"
            )
        elif v.lower_bound:
            print(
                f"timing violation: transaction {v.transaction} at {v.at_s:.6g} s: "
                f"{interval} is at least {v.observed_s:.6g} s, "
                f"which does not prove {flag} {v.limit_s:.6g} s"
            )
        else:
            print(
                f"timing violation: transaction {v.transaction} at {v.at_s:.6g} s: "
                f"{interval} {v.observed_s:.6g} s is below {flag} {v.limit_s:.6g} s"
            )


def cmd_spi(args: argparse.Namespace) -> int:
    from saleae_tools.spi import INTERVALS, check_limits, decode, validate_limits

    try:
        limits = {
            f"min_{name}": limit
            for name in INTERVALS
            if (limit := getattr(args, f"min_{name}")) is not None
        }
        validate_limits(limits)
        options, miso_path = SpiOptions(), None
        if (selected := _profile_analyzer(args, "SPI")) is not None:
            run, analyzer = selected
            sclk_c, mosi_c, miso_c, cs_c = spi_channels(analyzer)
            paths = [run / f"digital_{n}.bin" for n in (sclk_c, mosi_c, cs_c)]
            miso_path = None if miso_c is None else run / f"digital_{miso_c}.bin"
            options = spi_options(analyzer)
        else:
            paths = _resolve_channel_paths(
                args, (4,), "four names", "four files (sclk mosi miso cs_n)"
            )
            miso_path = paths.pop(2)
        _resolve_options(args, {"mode": 0, "bits": 8, "lsb_first": False}, options)
        expected = _parse_hex_words(args.expect, "--expect", bits=args.bits)
        expected_miso = _parse_hex_words(args.expect_miso, "--expect-miso", bits=args.bits)
        # A directory (--channels, --profile) may omit the MISO file: that means
        # no MISO. Four explicit files must all exist.
        if miso_path is not None and not (
            miso_path.exists() or (args.channels is None and args.profile is None)
        ):
            miso_path = None
        sclk_path, mosi_path, cs_n_path = paths
        miso_limits = [name for name in limits if name.startswith("min_miso_")]
        if miso_limits and miso_path is None:
            flags = ", ".join("--" + name.replace("_", "-") for name in miso_limits)
            raise ValueError(f"{flags} need{'s' if len(miso_limits) == 1 else ''} a MISO capture")
        recorder = _recorder(
            args,
            "spi",
            {"sclk": sclk_path, "mosi": mosi_path, "miso": miso_path, "cs_n": cs_n_path},
        )
        sclk = _load(recorder, "sclk", sclk_path)
        mosi = _load(recorder, "mosi", mosi_path)
        cs_n = _load(recorder, "cs_n", cs_n_path)
        miso = None if miso_path is None else _load(recorder, "miso", miso_path)
        if expected_miso is not None and miso is None:
            raise ValueError("--expect-miso needs a MISO capture")
        result = decode(
            sclk,
            mosi,
            miso,
            cs_n,
            mode=args.mode,
            bits=args.bits,
            msb_first=not args.lsb_first,
            cs_active_low=options.cs_active_low,
        )
    except (ValueError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    txns = result.transactions
    leftover = result.leftover_bits
    report: dict[str, object] = {
        "mode": args.mode,
        "transaction_count": len(txns),
        "truncated": result.truncated,
        "leftover_bits": leftover,
        "transactions": [asdict(t) for t in txns],
    }
    ok = result.truncated == 0 and leftover == 0
    matches: list[tuple[str, Match]] = []
    for key, want, stream in (
        ("expect", expected, [w for t in txns for w in t.mosi]),
        ("expect_miso", expected_miso, [w for t in txns for w in (t.miso or [])]),
    ):
        if want is not None:
            m = match_expected(stream, want)
            report[key] = asdict(m)
            matches.append((key, m))
            ok = ok and m.matched
    violations: list[Violation] = []
    if limits:
        violations = check_limits(txns, limits)
        report["violations"] = [asdict(v) for v in violations]
        ok = ok and not violations
    if args.json:
        _emit_json(report)
    else:
        print(f"{len(txns)} transactions, {leftover} leftover bits, {result.truncated} truncated")
        if limits:
            _print_timing(violations, limits, len(txns))
        for key, m in matches:
            _print_match(key, m, "word")
    return _conclude(
        recorder,
        ok,
        {
            "mode": args.mode,
            "bits": args.bits,
            "lsb_first": args.lsb_first,
            "cs_active_low": options.cs_active_low,
            "expect": expected,
            "expect_miso": expected_miso,
            **{f"min_{name}": getattr(args, f"min_{name}") for name in INTERVALS},
        },
    )


def cmd_syncserial(args: argparse.Namespace) -> int:
    from saleae_tools.syncserial import decode

    try:
        if args.profile is not None:
            run = _run_dir(args)
            paths = [run / f"digital_{n}.bin" for n in loader_channels(_decode_profile(args))]
        else:
            paths = _resolve_channel_paths(
                args, (3,), "three channel numbers", "three files (clk data enable)"
            )
        expected = _parse_hex_words(args.expect, "--expect", bits=args.bits)
        inputs = dict(zip(("clk", "data", "enable"), paths, strict=True))
        recorder = _recorder(args, "syncserial", inputs)
        clk, data, enable = _load_all(recorder, inputs)
        result = decode(
            clk,
            data,
            enable,
            bits=args.bits,
            msb_first=not args.lsb_first,
            edge=args.edge,
            enable_active_high=not args.enable_active_low,
        )
    except (ValueError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    intervals = result.transactions
    leftover = result.leftover_bits
    report: dict[str, object] = {
        "edge": args.edge,
        "bits": args.bits,
        "interval_count": len(intervals),
        "truncated": result.truncated,
        "leftover_bits": leftover,
        # "words", not spi.Transaction's "mosi": the loader is not SPI, and has
        # one data direction, so the SPI field names stay out of this report.
        "intervals": [
            {
                "start_s": t.start_s,
                "end_s": t.end_s,
                "words": list(t.mosi),
                "leftover_bits": t.leftover_bits,
            }
            for t in intervals
        ],
    }
    ok = result.truncated == 0 and leftover == 0
    match: Match | None = None
    if expected is not None:
        stream = [w for t in intervals for w in t.mosi]
        match = match_expected(stream, expected)
        report["expect"] = asdict(match)
        ok = ok and match.matched
    if args.json:
        _emit_json(report)
    else:
        print(f"{len(intervals)} intervals, {leftover} leftover bits, {result.truncated} truncated")
        if match is not None:
            _print_match("expect", match, "word")
    return _conclude(
        recorder,
        ok,
        {
            "bits": args.bits,
            "lsb_first": args.lsb_first,
            "edge": args.edge,
            "enable_active_high": not args.enable_active_low,
            "expect": expected,
        },
    )


def cmd_i2c(args: argparse.Namespace) -> int:
    from saleae_tools.i2c import INTERVALS, check_limits, decode, match_transaction, parse_expect
    from saleae_tools.timing import validate_limit

    try:
        limits = {
            f"min_{name}": limit
            for name in INTERVALS
            if (limit := getattr(args, f"min_{name}")) is not None
        }
        for name, limit in limits.items():
            validate_limit(name, limit)
        if (selected := _profile_analyzer(args, "I2C")) is not None:
            run, analyzer = selected
            paths = [run / f"digital_{n}.bin" for n in i2c_channels(analyzer)]
        else:
            paths = _resolve_channel_paths(args, (2,), "two channel numbers", "two files (scl sda)")
        expected = parse_expect(args.expect) if args.expect else None
        inputs = dict(zip(("scl", "sda"), paths, strict=True))
        recorder = _recorder(args, "i2c", inputs)
        scl, sda = _load_all(recorder, inputs)
        result = decode(scl, sda)
    except (ValueError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    txns = result.transactions
    # Unexpected NACK: an address NACK, or a data NACK on a write. The final
    # byte of a read is normally NACKed by the controller to end the
    # transfer, so read data NACKs are not failures.
    unexpected = 0
    for t in txns:
        if not t.address_ack:
            unexpected += 1
        if not t.read:
            unexpected += sum(1 for a in t.acks if not a)
    report: dict[str, object] = {
        "transaction_count": len(txns),
        "truncated": result.truncated,
        "unexpected_nacks": unexpected,
        "transactions": [asdict(t) for t in txns],
    }
    ok = result.truncated == 0 and unexpected == 0
    if expected is not None:
        address, read, data = expected
        report["expect"] = match = match_transaction(txns, address, read, data)
        ok = ok and bool(match["matched"])
    violations: list[Violation] = []
    if limits:
        violations = check_limits(txns, limits)
        report["violations"] = [asdict(v) for v in violations]
        ok = ok and not violations
    if args.json:
        _emit_json(report)
    else:
        print(
            f"{len(txns)} transactions, {unexpected} unexpected NACKs, {result.truncated} truncated"
        )
        for t in txns:
            payload = " ".join(f"{b:02x}" for b in t.data) or "-"
            print(f"  {'read' if t.read else 'write'} 0x{t.address:02x}: {payload}")
        if limits:
            _print_timing(violations, limits, len(txns))
        m = report.get("expect")
        if isinstance(m, dict):
            if m["matched"]:
                print(f"expect: matched transaction {m['index']}")
            elif m["candidate_index"] is None:
                print("expect: no decoded transaction to match")
            else:
                print(
                    f"expect: no match; closest transaction {m['candidate_index']} differs in {m['mismatch_field']}"
                )
    asserted = (
        None if expected is None else dict(zip(("address", "read", "data"), expected, strict=True))
    )
    return _conclude(
        recorder,
        ok,
        {"expect": asserted, **{f"min_{name}": getattr(args, f"min_{name}") for name in INTERVALS}},
    )


def cmd_pin_through(args: argparse.Namespace) -> int:
    from saleae_tools.pinthrough import check

    try:
        if args.latency < 1:
            raise ValueError("--latency must be at least 1")
        if args.profile is not None:
            run = _run_dir(args)
            clk_c, in_c, out_c, rst_c, ena_c = pin_through_channels(_decode_profile(args))
            paths = [run / f"digital_{n}.bin" for n in (clk_c, in_c, out_c, rst_c)]
            enable_path = None if ena_c is None else run / f"digital_{ena_c}.bin"
        else:
            paths = _resolve_channel_paths(
                args,
                (4, 5),
                "four or five channel numbers",
                "four or five files (clk input output reset [enable])",
            )
            enable_path = paths.pop() if len(paths) == 5 else None
        inputs = dict(zip(("clk", "input", "output", "reset"), paths, strict=True))
        recorder = _recorder(args, "pin-through", {**inputs, "enable": enable_path})
        clk, inp, out, rst = _load_all(recorder, inputs)
        enable = _load(recorder, "enable", enable_path) if enable_path is not None else None
        result = check(
            clk,
            inp,
            out,
            rst,
            enable,
            edge=args.edge,
            latency=args.latency,
            reset_active_high=args.reset_active_high,
            reset_level=args.reset_level,
            enable_active_high=not args.enable_active_low,
        )
    except (ValueError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    report: dict[str, object] = {
        "edge": args.edge,
        "latency": args.latency,
        "reset_active_high": args.reset_active_high,
        "reset_level": args.reset_level,
        "enable_active_high": None if enable is None else not args.enable_active_low,
        "active_edges": result.active_edges,
        "checked_edges": result.checked_edges,
        "reset_checks": result.reset_checks,
        "tracking_checks": result.tracking_checks,
        "mismatches": result.mismatches,
        "first_mismatch": asdict(result.first_mismatch) if result.first_mismatch else None,
        "passed": result.passed,
    }
    if args.json:
        _emit_json(report)
    else:
        print(
            f"{result.active_edges} active edges, {result.reset_checks} reset checks, "
            f"{result.tracking_checks} tracking checks, {result.mismatches} mismatches"
        )
        m = result.first_mismatch
        if m is not None:
            where = f"chunk {m.chunk}, edge {m.edge} at t={m.time_s:.6f}s: output {m.actual}, expected {m.expected}"
            if m.kind == "reset":
                print(f"first mismatch, {where}, with reset asserted at edge {m.source_edge}")
            else:
                print(
                    f"first mismatch, {where}, from the input sampled at edge "
                    f"{m.source_edge} (t={m.source_time_s:.6f}s)"
                )
        elif not result.passed:
            print("no checked edges: idle or unclocked capture, or never out of reset and enabled")
    settings = ("edge", "latency", "reset_active_high", "reset_level", "enable_active_high")
    return _conclude(recorder, result.passed, {key: report[key] for key in settings})


def _decimal(text: str) -> Decimal:
    """A timing flag as written: a float would already have rounded it."""
    try:
        return Decimal(text)
    except InvalidOperation:
        raise argparse.ArgumentTypeError(f"invalid number: {text!r}") from None


def _seconds_fs(value: Decimal, flag: str, limit: bool = False) -> int:
    """Seconds as a whole number of femtoseconds, computed exactly.

    An inclusive upper ``limit`` rounds down, so it never admits more than asked.
    Any other time bounds an interval, so one that is not whole is rejected.
    """
    if not value.is_finite() or (value and value.adjusted() > 9):
        raise ValueError(f"{flag} must be a finite number of seconds, below 1e10")
    with localcontext(prec=50):
        floor = value.quantize(Decimal("1e-15"), rounding=ROUND_FLOOR)
        if floor != value and not limit:
            raise ValueError(f"{flag} must be a whole number of femtoseconds")
        return int(floor.scaleb(15))


def _name_pair(text: str, flag: str, required: bool) -> tuple[str, str]:
    """``SIM=CAP``; where ``=CAP`` may be left out, the capture name is SIM."""
    parts = text.split("=")
    if len(parts) > 2 or "" in parts or (required and len(parts) != 2):
        raise ValueError(f"{flag} takes SIM{'=CAP' if required else '[=CAP]'}, not {text!r}")
    return parts[0], parts[-1]


def _align_names(
    args: argparse.Namespace, profile: Profile | None
) -> tuple[list[tuple[str, str]], tuple[str, str]]:
    """The (simulation, capture) name pairs to compare, and the anchor's pair."""
    if args.map:
        pairs = [_name_pair(text, "--map", required=True) for text in args.map]
    elif profile is not None:
        pairs = [(name, name) for name in profile.signal_names]
    else:
        raise ValueError("give --map SIM=CAP, or --profile to compare its signals by name")
    return pairs, _name_pair(args.anchor, "--anchor", required=False)


def _align_settings(args: argparse.Namespace) -> dict[str, int | None]:
    """The timing flags in femtoseconds, after rejecting combinations that mean nothing."""
    if args.occurrence < 1:
        raise ValueError("--occurrence must be a positive number")
    if args.clock is None:
        if args.tolerance is None:
            raise ValueError("without --clock, --tolerance is required")
        if args.setup is not None or args.clock_edge is not None:
            raise ValueError("--setup and --clock-edge need --clock")
    elif args.tolerance is not None:
        raise ValueError("--tolerance does not apply with --clock; use --setup")
    times: dict[str, int | None] = {"after": _seconds_fs(args.after, "--after"), "window": None}
    if args.window is not None:
        times["window"] = window = _seconds_fs(args.window, "--window")
        if window <= 0:
            raise ValueError("--window must be positive")
    for name in ("tolerance", "setup"):
        value = getattr(args, name)
        times[name] = None
        if value is not None:
            times[name] = _seconds_fs(value, f"--{name}", name == "tolerance")
            if value < 0:
                raise ValueError(f"--{name} must not be negative")
    return times


def _read_vcd(data: bytes, path: Path) -> Vcd:
    try:
        return Vcd(data.decode("utf-8"))
    except ValueError as e:
        raise ValueError(f"{path}: {e}") from e


def _vcd_trace(
    vcd: Vcd, path: Path, names: Sequence[str], scope: str | None = None
) -> tuple[list[Selection], Trace]:
    """Resolve ``names`` in one VCD and read them; an error names the file."""
    try:
        selected = [vcd.select(name, scope) for name in names]
        return selected, vcd.trace(selected)
    except ValueError as e:
        raise ValueError(f"{path}: {e}") from e


def _capture_vcd(
    args: argparse.Namespace, names: Sequence[str]
) -> tuple[list[str], Trace, Recorder | None]:
    """The named signals of a capture VCD, and their declared paths."""
    path = Path(args.capture)
    recorder = _recorder(args, "align", {"capture": path})
    data = path.read_bytes() if recorder is None else recorder.read_bytes("capture")
    selected, trace = _vcd_trace(_read_vcd(data, path), path, names)
    return [s.name for s in selected], trace, recorder


def _capture_exports(
    args: argparse.Namespace, profile: Profile, names: Sequence[str]
) -> tuple[list[str], Trace, Recorder | None]:
    """The named profile signals of a run directory's ``digital_<n>.bin`` exports."""
    run = Path(args.capture)
    unique = list(dict.fromkeys(names))
    channels = signal_channels(profile, unique)
    inputs = {n: run / f"digital_{c}.bin" for n, c in zip(unique, channels, strict=True)}
    recorder = _recorder(args, "align", dict(inputs))
    exports = {name: _load(recorder, name, path) for name, path in inputs.items()}
    return list(names), export_trace([exports[name] for name in names]), recorder


def _print_align(report: dict[str, Any], shift_fs: int) -> None:
    """``shift_fs`` is the first discrepancy's capture edge minus its simulation edge."""
    window = report["compared_window_s"]
    span = "" if window is None else f" over [{window[0]:g}, {window[1]:g}) s from the anchor"
    if report["passed"]:
        unit = "edges" if report["clock"] is None else "sample points"
        print(f"match: {len(report['mappings'])} signals, {report['compared']} {unit}{span}")
        return
    first = report["first_discrepancy"]
    if report["missing_anchor"]:
        anchor = report["anchor"]
        sides = " and ".join(report["missing_anchor"])
        print(
            f"fail: missing_anchor: no {anchor['edge']} edge {anchor['occurrence']} "
            f"in the {sides} trace"
        )
    elif first is None:
        print(f"fail: {report['reason']}{span}")
    else:
        line = (
            f"fail: {first['reason']} on {first['sim']}"
            + ("" if first["capture"] is None else f"={first['capture']}")
            + f" at {first['time_s']:+.9g} s from the anchor"
            f" (simulation t={first['sim_time_s']:.12g} s,"
            f" capture t={first['capture_time_s']:.12g} s)"
        )
        if first["reason"] == "edge_shift":
            line += f": the edge to {first['expected']} moved {shift_fs / 10**15:+.6g} s"
        elif first["expected"] is not None:
            line += f": expected {first['expected']}, observed {first['observed']}"
        print(line)


def cmd_align(args: argparse.Namespace) -> int:
    try:
        times = _align_settings(args)
        profile = None if args.profile is None else _decode_profile(args)
        pairs, anchor = _align_names(args, profile)
        sim_names = [sim for sim, _ in pairs] + [anchor[0]]
        cap_names = [cap for _, cap in pairs] + [anchor[1]]
        if args.clock is not None:
            sim_names.append(args.clock)

        sim_path = Path(args.sim)
        sim_data = sim_path.read_bytes()
        sim_vcd = _read_vcd(sim_data, sim_path)
        selected, sim = _vcd_trace(sim_vcd, sim_path, sim_names, args.scope)

        if Path(args.capture).is_dir():
            if profile is None:
                raise ValueError("a capture directory needs --profile to name its exports")
            cap_paths, cap, recorder = _capture_exports(args, profile, cap_names)
        else:
            cap_paths, cap, recorder = _capture_vcd(args, cap_names)

        clock = None if args.clock is None else sim.signals.pop()
        anchors = (sim.signals.pop(), cap.signals.pop())
        result = compare(
            sim,
            cap,
            anchors,
            rising=args.anchor_edge == "rising",
            occurrence=args.occurrence,
            after=times["after"] or 0,
            window=times["window"],
            tolerance=times["tolerance"] or 0,
            clock=clock,
            clock_rising=args.clock_edge != "falling",
            setup=times["setup"] or 0,
        )
    except (ValueError, OSError, ArithmeticError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2

    def seconds(fs: int | None) -> float | None:
        return None if fs is None else fs / 10**15

    count = len(pairs)
    mappings = [
        {"sim": sim_bit.name, "capture": cap_path}
        for sim_bit, cap_path in zip(selected[:count], cap_paths[:count], strict=True)
    ]
    clock_name = None if args.clock is None else selected[-1].name
    settings: dict[str, object] = {
        "simulation": {"file": sim_path.name, "sha256": hashlib.sha256(sim_data).hexdigest()},
        "scope": args.scope,
        "mappings": mappings,
        "anchor": {
            "sim": selected[count].name,
            "capture": cap_paths[count],
            "edge": args.anchor_edge,
            "occurrence": args.occurrence,
        },
        "after_s": seconds(times["after"]),
        "window_s": seconds(times["window"]),
        "tolerance_s": seconds(times["tolerance"]),
        "clock": clock_name,
        "clock_edge": None if args.clock is None else args.clock_edge or "rising",
        "setup_s": None if args.clock is None else seconds(times["setup"] or 0),
    }
    at_sim, at_cap = result.anchors
    discrepancy = None
    if (first := result.first) is not None:
        assert at_sim is not None and at_cap is not None
        named = (
            {"sim": clock_name, "capture": None} if first.index is None else mappings[first.index]
        )
        discrepancy = {
            **named,
            "reason": first.reason,
            "time_s": seconds(min(first.sim_fs, first.capture_fs)),
            "sim_time_s": seconds(at_sim + first.sim_fs),
            "capture_time_s": seconds(at_cap + first.capture_fs),
            "expected": first.expected,
            "observed": first.observed,
        }
    report: dict[str, Any] = {
        "passed": result.reason is None,
        "reason": result.reason,
        **settings,
        "anchor_times_s": {"simulation": seconds(at_sim), "capture": seconds(at_cap)},
        "missing_anchor": [
            side for side, time in (("simulation", at_sim), ("capture", at_cap)) if time is None
        ],
        "compared_window_s": None if result.window is None else [seconds(t) for t in result.window],
        "compared": result.compared,
        "first_discrepancy": discrepancy,
    }
    if args.json:
        _emit_json(report)
    else:
        first = result.first
        _print_align(report, 0 if first is None else first.capture_fs - first.sim_fs)
    return _conclude(recorder, result.reason is None, {**settings, "reason": result.reason})


def cmd_mcp_tools(args: argparse.Namespace) -> int:
    from saleae_tools.mcp import McpError, list_tools

    try:
        tools = list_tools(args.url)
    except McpError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    if args.json:
        _emit_json(tools)
        return 0
    for t in tools:
        desc = (t.get("description") or "").strip().splitlines()
        print(f"{t['name']}\t{desc[0] if desc else ''}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="slt", description="Saleae Logic tools")
    p.add_argument("--version", action="version", version=f"slt {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("info", help="describe binary export files")
    s.add_argument("files", nargs="+")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_info)

    s = sub.add_parser("vcd", help="convert digital_*.bin exports to one VCD")
    s.add_argument("files", nargs="+")
    s.add_argument("-o", "--output", required=True)
    s.add_argument("--names", help="comma-separated signal names in channel order")
    s.add_argument("--timescale", default="1ns", choices=["1s", "1ms", "1us", "1ns", "1ps"])
    s.add_argument("--module", default="saleae")
    s.set_defaults(fn=cmd_vcd)

    s = sub.add_parser("dump", help="print (time, state) rows for one digital export")
    s.add_argument("file")
    s.add_argument("-n", "--limit", type=int, default=0)
    s.set_defaults(fn=cmd_dump)

    s = sub.add_parser("devices", help="list devices via a running automation server")
    s.add_argument("--port", type=int, default=10430)
    s.add_argument("--simulation", action="store_true", help="include simulation devices")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_devices)

    for verb, help_text in (
        ("capture", "timed or edge-triggered capture with decoding and VCD"),
        ("export", "re-export a saved .sal through Logic 2 (no device needed)"),
    ):
        s = sub.add_parser(verb, help=help_text)
        if verb == "export":
            s.add_argument("file", help="saved .sal capture")
        else:
            s.add_argument("--rate", type=int, help="digital sample rate (default: 100000000 S/s)")
            s.add_argument("--seconds", type=float, help="timed duration (default: 1 s)")
            s.add_argument(
                "--threshold", type=float, help="Logic Pro preset: 1.2, 1.8, 3.3 (default)"
            )
            s.add_argument("--device", help="device ID (default: the only real device)")
            mode = s.add_mutually_exclusive_group()
            mode.add_argument(
                "--trigger", metavar="SIGNAL", help="trigger on a named enabled signal"
            )
            mode.add_argument("--timed", action="store_true", help="disable the profile trigger")
            s.add_argument(
                "--edge", choices=["rising", "falling"], help="trigger edge (default: rising)"
            )
            s.add_argument(
                "--pre", type=float, help="requested pre-trigger history in seconds (default: .01)"
            )
            s.add_argument("--post", type=float, help="post-trigger seconds (default: .05)")
            s.add_argument(
                "--timeout",
                type=float,
                help="trigger + recording deadline in seconds (default: 30)",
            )
        s.add_argument("-o", "--output", help="new or empty export directory")
        s.add_argument("--profile", help="TOML bench profile")
        s.add_argument("--channels", help="digital channels, e.g. 0-3,7 (default: 0-3)")
        s.add_argument("--names", help="signal names in --channels order")
        s.add_argument("--port", type=int)
        s.add_argument("--headless", action="store_true", help="launch the native headless server")
        s.add_argument("--save", action="store_true", help="also save capture.sal with analyzers")
        s.add_argument("--vcd", action="store_true", help="also write capture.vcd")
        s.add_argument(
            "--note", default="", help="record firmware revision, wiring or test case in run.json"
        )
        s.add_argument(
            "--dry-run",
            action="store_true",
            help="validate/print profile without Logic 2 or file writes",
        )
        s.add_argument("--json", action="store_true", help="print the completed run manifest")
        s.set_defaults(fn=cmd_capture)

    s = sub.add_parser(
        "timing", help="JSON pulse/period measurements from digital exports (offline)"
    )
    s.add_argument(
        "files", nargs="+", help="digital export files, or one run directory with --profile"
    )
    from saleae_tools.timing import BOUNDED

    for key in BOUNDED:
        flag, label = key.replace("_", "-"), key.replace("_", " ")
        s.add_argument(
            f"--min-{flag}", type=float, metavar="S", help=f"shortest allowed {label}, in seconds"
        )
        s.add_argument(
            f"--max-{flag}", type=float, metavar="S", help=f"longest allowed {label}, in seconds"
        )
    s.add_argument(
        "--profile",
        help="TOML bench profile: take the exports from its [signals], named with --signal",
    )
    s.add_argument(
        "--signal",
        help="comma-separated signal names in the --profile to measure, e.g. uart_tx,uart_rx",
    )
    s.add_argument("--record", action="store_true", help=TIMING_RECORD_HELP)
    s.set_defaults(fn=cmd_timing)

    s = sub.add_parser("uart", help="decode UART bytes from a digital export (offline)")
    s.add_argument("file", help="digital export file, or a run directory with --profile")
    s.add_argument(
        "--baud", type=float, help="bits/s; required unless the profile analyzer sets it"
    )
    s.add_argument(
        "--parity", choices=["none", "even", "odd"], help="default: none, or the profile's"
    )
    s.add_argument("--stop-bits", type=int, choices=[1, 2], help="default: 1, or the profile's")
    s.add_argument("--expect", help="comma-separated hex bytes expected to repeat, e.g. 55,00,ff")
    s.add_argument(
        "--baud-tolerance",
        type=float,
        metavar="ERR",
        help="exit 1 when |measured baud error| exceeds this relative tolerance (e.g. 0.02)",
    )
    s.add_argument(
        "--max-frame-drift",
        type=float,
        metavar="BITS",
        help="exit 1 when the worst single frame's sampling drift exceeds this many bits "
        "(at most 0.5, where decoding breaks); a capture with no measurable frame fails",
    )
    s.add_argument(
        "--profile",
        help="TOML bench profile: take the channel and settings from its Async Serial analyzer",
    )
    s.add_argument(
        "--analyzer", help="label of the profile analyzer to decode with, when it has several"
    )
    s.add_argument("--json", action="store_true")
    s.add_argument("--record", action="store_true", help=RECORD_HELP)
    s.set_defaults(fn=cmd_uart)

    s = sub.add_parser("spi", help="decode SPI words from digital exports (offline)")
    s.add_argument(
        "files",
        nargs="+",
        help="sclk mosi miso cs_n files, one directory with --channels, or a run directory with --profile",
    )
    s.add_argument(
        "--channels",
        help="channel numbers sclk,mosi,miso,cs_n of digital_N.bin in the directory "
        "(examples/icepi-spi.toml: 0,1,2,3); a missing MISO file means no MISO",
    )
    s.add_argument(
        "--profile", help="TOML bench profile: take the channels and settings from its SPI analyzer"
    )
    s.add_argument(
        "--analyzer", help="label of the profile analyzer to decode with, when it has several"
    )
    s.add_argument("--mode", type=int, choices=[0, 1, 2, 3], help="default: 0, or the profile's")
    s.add_argument("--bits", type=int, help="bits per word (default: 8, or the profile's)")
    s.add_argument(
        "--lsb-first",
        action="store_true",
        default=None,
        help="default: MSB first, or the profile's",
    )
    s.add_argument(
        "--expect", help="comma-separated hex MOSI words expected to repeat, e.g. 9f,00,00"
    )
    s.add_argument("--expect-miso", help="comma-separated hex MISO words expected to repeat")
    from saleae_tools.spi import INTERVALS

    for name, label in zip(
        INTERVALS,
        (
            "SCLK high time inside a transaction",
            "SCLK low time inside a transaction",
            "time from CS assertion to the first SCLK edge",
            "time from the last SCLK edge to CS deassertion",
            "MOSI setup before a sampling edge",
            "MOSI hold after a sampling edge",
            "MISO setup before a sampling edge (needs a MISO capture)",
            "MISO hold after a sampling edge (needs a MISO capture)",
        ),
        strict=True,
    ):
        s.add_argument(
            f"--min-{name.replace('_', '-')}",
            type=float,
            metavar="S",
            help=f"shortest allowed {label}, in seconds; every transaction must meet it (exit 1)",
        )
    s.add_argument("--json", action="store_true")
    s.add_argument("--record", action="store_true", help=RECORD_HELP)
    s.set_defaults(fn=cmd_spi)

    s = sub.add_parser(
        "syncserial",
        help="decode clocked-serial words from digital exports (offline; the loader, not SPI)",
    )
    s.add_argument(
        "files",
        nargs="+",
        help="clk data enable files, one directory with --channels, or a run directory with --profile",
    )
    s.add_argument(
        "--channels",
        help="channel numbers clk,data,enable of digital_N.bin in the directory "
        "(examples/icepi-loader.toml: 12,11,10)",
    )
    s.add_argument(
        "--profile",
        help="TOML bench profile with the loader's clk, serial_data and mode signals "
        "(examples/icepi-loader.toml)",
    )
    s.add_argument("--bits", type=int, default=16)
    s.add_argument("--lsb-first", action="store_true")
    s.add_argument(
        "--edge",
        choices=["rising", "falling"],
        default="rising",
        help="clock edge that samples data (default: rising)",
    )
    s.add_argument(
        "--enable-active-low",
        action="store_true",
        help="the enable line is asserted low (default: asserted high)",
    )
    s.add_argument("--expect", help="comma-separated hex words expected to repeat, e.g. a5a5,1234")
    s.add_argument("--json", action="store_true")
    s.add_argument("--record", action="store_true", help=RECORD_HELP)
    s.set_defaults(fn=cmd_syncserial)

    s = sub.add_parser("i2c", help="decode I2C transactions from digital exports (offline)")
    s.add_argument(
        "files",
        nargs="+",
        help="scl sda files, one directory with --channels, or a run directory with --profile",
    )
    s.add_argument(
        "--channels",
        help="channel numbers scl,sda of digital_N.bin in the directory "
        "(examples/icepi-i2c.toml: 4,5)",
    )
    s.add_argument("--profile", help="TOML bench profile: take the channels from its I2C analyzer")
    s.add_argument(
        "--analyzer", help="label of the profile analyzer to decode with, when it has several"
    )
    s.add_argument(
        "--expect",
        help="expected transaction ADDR:w|r:BYTES, e.g. 3c:w:01,02,03; ADDR is hex, "
        "BYTES a comma-separated hex list, empty BYTES asserts address and direction only",
    )
    from saleae_tools.i2c import INTERVALS as I2C_INTERVALS

    for name, label in zip(
        I2C_INTERVALS,
        (
            "SCL low time inside a transaction",
            "SCL high time inside a transaction",
            "data setup, from an SDA change to the next SCL rise",
            "data hold, from an SCL fall to the next SDA change",
            "START hold, from a START or repeated START to the SCL fall",
            "repeated START setup, from the SCL rise to the SDA fall",
            "STOP setup, from the SCL rise to the SDA rise",
            "bus free time, from a STOP to the next START",
        ),
        strict=True,
    ):
        s.add_argument(
            f"--min-{name.replace('_', '-')}",
            type=float,
            metavar="S",
            help=f"shortest allowed {label}, in seconds (exit 1 if missed or never observed)",
        )
    s.add_argument("--json", action="store_true")
    s.add_argument("--record", action="store_true", help=RECORD_HELP)
    s.set_defaults(fn=cmd_i2c)

    s = sub.add_parser("pin-through", help="check the stage-1 pin-through exports (offline)")
    s.add_argument(
        "files",
        nargs="+",
        help="clk input output reset [enable] files, one directory with --channels, "
        "or a run directory with --profile",
    )
    s.add_argument(
        "--channels",
        help="channel numbers clk,input,output,reset[,enable] of digital_N.bin in the directory "
        "(examples/icepi-pin-through.toml: 12,11,15,8,9). Every selected export is required",
    )
    s.add_argument(
        "--profile",
        help="TOML bench profile with the clk, ui_in_0, uo_out_0 and rst_n signals, and ena "
        "when the DUT has an enable (examples/icepi-pin-through.toml)",
    )
    s.add_argument(
        "--edge",
        choices=["rising", "falling"],
        default="rising",
        help="clock edge that clocks the register (default: rising)",
    )
    s.add_argument(
        "--latency",
        type=int,
        default=1,
        help="register stages from input to output, in clock edges (default: 1)",
    )
    s.add_argument(
        "--reset-active-high",
        action="store_true",
        help="reset is asserted high (default: low, for rst_n)",
    )
    s.add_argument(
        "--reset-level",
        type=int,
        choices=[0, 1],
        default=0,
        help="output level while reset is asserted (default: 0)",
    )
    s.add_argument(
        "--enable-active-low",
        action="store_true",
        help="the enable line is asserted low (default: high, for ena)",
    )
    s.add_argument("--json", action="store_true")
    s.add_argument("--record", action="store_true", help=RECORD_HELP)
    s.set_defaults(fn=cmd_pin_through)

    s = sub.add_parser(
        "align",
        help="compare a simulation VCD with a capture, aligned on an anchor edge (offline)",
    )
    s.add_argument("sim", help="simulation VCD")
    s.add_argument("capture", help="capture VCD, or a run directory with --profile")
    s.add_argument(
        "--anchor",
        required=True,
        metavar="SIM[=CAP]",
        help="signal whose edge is time zero in each trace",
    )
    s.add_argument(
        "--anchor-edge", choices=["rising", "falling"], default="rising", help="default: rising"
    )
    s.add_argument(
        "--occurrence", type=int, default=1, help="which such edge, counting from 1 (default: 1)"
    )
    s.add_argument(
        "--map",
        action="append",
        metavar="SIM=CAP",
        help="signals to compare, repeatable (default: every --profile signal by the same name)",
    )
    s.add_argument("--scope", help="simulation scope the simulation names are under, e.g. tb.dut")
    s.add_argument("--profile", help="TOML bench profile: names a run directory's exports")
    s.add_argument(
        "--after",
        type=_decimal,
        default=Decimal(0),
        metavar="S",
        help="start comparing this many seconds after the anchor, inclusive (default: 0)",
    )
    s.add_argument(
        "--window",
        type=_decimal,
        metavar="S",
        help="compare this many seconds, end excluded (default: until either trace ends)",
    )
    s.add_argument(
        "--tolerance",
        type=_decimal,
        metavar="S",
        help="furthest an edge may move, in seconds, inclusive; required without --clock",
    )
    s.add_argument(
        "--clock", metavar="SIM", help="compare levels at this simulation clock's edges instead"
    )
    s.add_argument("--clock-edge", choices=["rising", "falling"], help="default: rising")
    s.add_argument(
        "--setup",
        type=_decimal,
        metavar="S",
        help="read both traces this many seconds before each clock edge (default: 0)",
    )
    s.add_argument("--json", action="store_true")
    s.add_argument("--record", action="store_true", help=RECORD_HELP)
    s.set_defaults(fn=cmd_align)

    s = sub.add_parser("mcp-tools", help="list tools exposed by the Logic 2 MCP server")
    s.add_argument("--url", default="http://127.0.0.1:10530")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_mcp_tools)
    return p


def main(argv: list[str] | None = None) -> int:
    from saleae_tools.automation import AutomationError

    args = build_parser().parse_args(argv)
    try:
        return int(args.fn(args))
    except (ValueError, OSError, AutomationError) as e:
        print(f"error: {e}", file=sys.stderr)
        for note in getattr(e, "__notes__", []):
            print(note, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
