# saleae-tools roadmap

Agent-friendly tools for the Saleae Logic Pro 16: read Logic 2 exports, bridge
them to VCD, drive captures without a GUI click, and assert on what was
captured, for FPGA bring-up work. The work is driving toward each of the five
bench stages in [`bringup.md`](bringup.md) (pin-through, loader, UART, SPI,
I2C) being captured from the board and passed or failed by an `slt` verb with a
machine-readable result. Each of the five stages has an offline check on
`main` with synthetic tests. All five still await verification on real traffic.

Status as of 2026-12-29, reviewed against `main` @ `db55a64`.

`WORK_PLAN.md` is a generated view of tracker labels; this file says what comes
next and why, using the build order in [`survey.md`](survey.md) and the five
bench stages in [`bringup.md`](bringup.md). The evidence of record is the code
and `tests/`, the README's table of pieces, and the two documents above.

## Where it stands

Done, with tests that need no hardware (`tests/`, CI on macOS and Ubuntu,
Python 3.12 and 3.13, `.github/workflows/ci.yml`):

- **Build step 1, export parser and VCD bridge.** `binexport.py`, `vcd.py`;
  `slt info`, `slt dump`, `slt vcd`.
- **Build step 2, capture and re-export over the automation API.**
  `automation.py`, `profile.py`, `session.py`; `slt devices`, `slt capture`,
  `slt export`; TOML profiles in `examples/`; `run.json` manifests with
  artifact hashes. Smoke-tested once against a real Logic Pro 16 through
  Logic 2.4.46 on flat probe inputs (`bringup.md`, "Validation before hardware
  arrival").
- **Edge-triggered capture** with pre/post windows and a bounded wait, plus
  `scripts/capture-board.py`. Covered by a synthetic gRPC server; the live API
  timed out on 2026-09-22, so a live trigger run is still owed.
- **An offline check for every bench stage.** Each check uses a stdlib-only
  module. All five `slt` verbs print JSON with `--json` and exit 1 on a failed
  assertion.

  | Bench stage | Verb | Module | Landed |
  |---|---|---|---|
  | 1: pin-through | `slt pin-through` | `pinthrough.py` | #91 via #93, 2026-12-15 |
  | 2: loader | `slt syncserial --expect` | `syncserial.py` | #28 via #38, 2026-11-14 |
  | 3: UART | `slt uart --expect`, `--baud-tolerance`, `--max-frame-drift` | `uart.py` | #7 via #8; pooled baud measurement #30 via #47, 2026-11-15; drift of the worst frame #99 via #104, 2026-12-21; `--max-frame-drift` #118 via #122, 2026-12-25 |
  | 4: SPI | `slt spi --expect`, `--min-<interval>` | `spi.py` | #12 via #13, 2026-11-07; per-transaction timing limits #116 via #124 |
  | 5: I2C | `slt i2c --expect`, `--min-<interval>` | `i2c.py` | #27 via #44, 2026-11-15; per-transaction timing limits #125 |

- **Two separate rate assertions on `slt uart`.** `--baud-tolerance` judges the
  baud pooled over all frames, so frames running fast and slow can cancel.
  `--max-frame-drift BITS` instead judges the worst measurable individual
  frame, and fails a capture in which no frame is measurable. It does not check
  truncated frames or frames with too few edges to measure, such as `ff`
  (`bringup.md`, "What a recorded pass rules out").
- **Bounds on `slt timing`** (`timing.py`), so a pulse-width or period
  measurement can fail a run (#29 via #35, 2026-11-15).
- **Per-transaction timing limits on `slt spi`** (`spi.py`): each decoded
  transaction carries its shortest SCLK high and low time, CS lead and lag,
  and MOSI/MISO setup and hold, and eight `--min-<interval>` limits fail a run
  when any transaction misses one or never shows it (#116 via #124,
  2026-12-25). Ties the stage-4 high/low times to a decoded transaction, which
  the aggregate bounds cannot.
- **Per-transaction timing limits on `slt i2c`** (`i2c.py`): each decoded
  transaction carries its shortest SCL low and high time, data setup and hold,
  START hold, repeated START setup, STOP setup and the bus free time before it,
  and eight `--min-<interval>` limits fail a run when a transaction misses one
  or no transaction shows it (#125). Covers the stage-5 high/low and
  setup/hold intervals.
- **Profile-driven offline decode.** `slt uart`, `slt spi`, `slt syncserial`
  and `slt i2c` take `--profile` plus a run directory and resolve channels and
  analyzer settings from the TOML (#87 via #88). `slt pin-through` gained
  profile support in #93. Both landed on 2026-12-15 and are covered by
  `tests/test_profile_decode.py`. `slt timing` takes `--profile` with
  `--signal` (#117 via #120).
- **Check verdicts in `run.json`** (`manifest.py`, #100 via #108). With
  `--record`, a stage check, a bounded `slt timing` or `slt align` appends its
  inputs, settings and pass/fail to the `checks` list of a completed run, beside
  the artifact hashes. `status: "complete"` still means only that acquisition
  and export finished; whether a check passed is that entry's `passed`
  (`bringup.md`, "Recording check results"; `tests/test_record.py`).
- **Simulation alignment** (`slt align`, #138 via #139, 2026-12-29). A
  stdlib-only reader for a documented VCD subset (`vcdread.py`) and comparator
  (`align.py`) check a simulation VCD against either a capture VCD or a run
  directory's `digital_<n>.bin` exports named by `--profile`. Each trace is
  timed from its own anchor edge, such as a shared reset release or event
  marker. It compares either edges within `--tolerance` or levels sampled at a
  simulation clock's edges (`--clock`). Usage and limits are in
  [`bringup.md`, "Compare a capture with a simulation"](bringup.md#compare-a-capture-with-a-simulation).
  Tested on synthetic data only (`tests/test_align.py`,
  `tests/test_vcdread.py`): no comparison with a capture from hardware or with
  output from a real simulator is on file.
- **Build step 4, MCP.** `slt mcp-tools` lists Logic 2's MCP tools;
  `docs/mcp.md` records the 15 found.

Not done:

- **No capture of real protocol traffic has been verified.** Every decoder
  result so far comes from exports written by `binexport.write_digital`. The
  README marks the SPI, loader, I2C and pin-through modules "synthetic-tested
  only", and `bringup.md` says the same of `slt uart`.
- **No live edge-trigger capture has been confirmed to complete.** The only
  hardware run on file is the flat-input smoke test, made with
  `logic2-automation` 1.0.11; `uv.lock` has since moved to 2.4.51 (#137).
- **Build step 5** (headless server): `slt capture --headless` exists as a
  flag, but `survey.md` still lists the step as pending, and nothing here
  records a run against a headless server.
- **Build step 6**: `extensions/` holds only `.gitkeep`.
- The package is `0.1.0` in `pyproject.toml`, with no tag and no release.

Everything the previous roadmap (2026-12-21) listed under Now has landed:
`run.json` verdicts (#100) and the status summaries naming the five checks
(#101 via #106). So have the worst-frame drift gap it noted (#99), the channel
parser cleanup (#102 via #105) and, from its Next section, simulation alignment.
`survey.md` build step 3 still calls alignment follow-on work; `bringup.md`
describes it as landed. Besides this refresh (#141), the open issues are #21,
an automated merge-hold digest (blocked), and #140, a proposal to remove unused
`uart.decode` options (awaiting approval). Neither sets a bench priority.

## Now

No agreed, actionable hardware-free bench task is open. What should come next
is a direction decision (open question 2).

## Next

Not yet approved or specified:

- **Remote stimulus orchestration.** Coordinating the capture with the device
  that drives the test. `bringup.md` ("Protocol-emulator milestones") names it
  as follow-on work, but nothing in the repository says what form it takes, what
  it must do or how it ranks. Those wait on a direction decision.

## Later

- **HLA extensions in `extensions/` (build step 6).** Question first: with
  offline decoders in the package, which bench protocols still need an
  in-viewer decoder, and can one share its core with the offline module?
- **`slt decode` through libsigrokdecode.** Question first: which bench
  protocol do neither Logic 2 nor the offline decoders here cover?
- **First tagged release and PyPI publication.** The README's install line
  reads "once published". Question first: what is the minimum bench-verified
  surface that justifies moving off pre-alpha?

## Blocked and waiting

- **Everything that needs the bench.** Verifying pin assignments, capturing
  real pin-through, loader, UART, SPI and I2C traffic, comparing such a capture
  with its simulation, and the live edge-trigger run all need the FPGA board and
  its wrapper gateware (`bringup.md`). No run with them is on file. Blocker:
  hardware on the bench; no issue tracks it.
- **Loader readback.** `bringup.md` notes that raw pin captures alone do not
  establish that program memory was written correctly; that needs an exposed
  debug path or a test wrapper in the device under test, outside this
  repository.
- **Build step 5, the headless server.** `survey.md` (2026-09-21, "Native
  headless server") describes a 1.1.0 preview whose server and client are
  fetched by hand. The `logic2-automation` 2.4.51 in `uv.lock` documents
  `headless=True` as launching a server bundled with the package, so that fetch
  may no longer be needed. No run of either is on file, and capturing with it
  needs a machine with the analyzer attached; a hardware-free worker cannot do
  that.

## Not planned

- A replacement capture driver. `survey.md` records that the sigrok driver for
  this analyzer is digital-only and experimental; capture stays on Logic 2's
  automation API.
- Third-party dependencies in the core package. It is stdlib-only by design
  (`CLAUDE.md`); anything importing `saleae.automation` stays behind the
  `automation` extra.
- Committed captures. `*.bin`, `*.sal`, `*.vcd` and `*.csv` are gitignored;
  tests use synthetic exports (`CLAUDE.md`).

## Open direction questions

1. Has the FPGA board arrived, and has any bench stage been run? `bringup.md`
   and the README, whose status dates still read 2026-12-21, record no iCEPi
   capture. If a stage can be run, which one's real capture should be recorded
   first?
2. With the five stage checks and simulation alignment landed, what should
   hardware-free work build next, if anything? Is remote stimulus orchestration
   wanted, and if so, what must it do?
3. Is the headless server (build step 5) still wanted, given that bench work
   uses the GUI automation server and a headless capture still needs a machine
   with the analyzer attached?
4. Are HLA extensions (build step 6) still planned now that every bench
   protocol has an offline decoder in the package?
5. What bench-verified surface is the bar for the first tag and PyPI release?
