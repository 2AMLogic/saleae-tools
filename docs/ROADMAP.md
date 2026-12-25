# saleae-tools roadmap

Agent-friendly tools for the Saleae Logic Pro 16: read Logic 2 exports, bridge
them to VCD, drive captures without a GUI click, and assert on what was
captured, for FPGA bring-up work. The work is driving toward each of the five
bench stages in [`bringup.md`](bringup.md) (pin-through, loader, UART, SPI,
I2C) being captured from the board and passed or failed by an `slt` verb with a
machine-readable result. Each of the five stages has an offline check on
`main` with synthetic tests. All five still await verification on real traffic.

Status as of 2026-12-21, `main` @ `3a47ea5`.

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
  | 3: UART | `slt uart --expect`, `--baud-tolerance` | `uart.py` | #7 via #8; pooled baud measurement #30 via #47, 2026-11-15; worst per-frame drift open in #99 |
  | 4: SPI | `slt spi --expect`, `--min-<interval>` | `spi.py` | #12 via #13, 2026-11-07; per-transaction timing limits #116 via #124 |
  | 5: I2C | `slt i2c --expect`, `--min-<interval>` | `i2c.py` | #27 via #44, 2026-11-15; per-transaction timing limits #125 |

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
  `tests/test_profile_decode.py`.
- **Build step 4, MCP.** `slt mcp-tools` lists Logic 2's MCP tools;
  `docs/mcp.md` records the 15 found.

Not done:

- **No capture of real protocol traffic has been verified.** Every decoder
  result so far comes from exports written by `binexport.write_digital`. The
  README marks the SPI, loader, I2C and pin-through modules "synthetic-tested
  only", and `bringup.md` says the same of `slt uart`.
- **Build step 5** (headless server): `slt capture --headless` exists as a
  flag, but `survey.md` still lists the step as pending, and nothing here
  records a run against Saleae's preview server.
- **Build step 6**: `extensions/` holds only `.gitkeep`.
- The package is `0.1.0` in `pyproject.toml`, with no tag and no release.

Every item the previous roadmap listed under Now has landed, with one gap. Its
stage 3 item asked for the worst per-frame sampling drift, and `slt uart`
derives that figure from the baud pooled over all frames, so frames running
fast and slow can cancel (#99). The two items below are what that roadmap left
unstarted; #100 and #101 now track them. The other open issues are #102, a
proposal to fold `_pin_through_paths` into `_resolve_channel_paths`, and #21,
an automated merge-hold digest.

## Now

Both fit one pull request and need no hardware.

1. **Assertion results in `run.json`.** `bringup.md` is explicit that
   `status: "complete"` does not mean the contents passed, and `session.py`
   writes only `running`, `complete`, `timeout` or `failed`. Done when a run
   can record the offline check that was applied and its outcome next to the
   artifact hashes. Unblocked by profile-driven decode (#87). Tracked in #100.
2. **Refresh the README status paragraph, `survey.md` build order and
   `bringup.md` header**, all still dated 2026-09-22. `survey.md` step 3 still
   calls protocol assertions "follow-on work", which the table above
   contradicts. Done when all three describe the verbs on `main` and say
   what is and is not bench-verified. Tracked in #101.

## Next

`bringup.md` ("Protocol-emulator milestones") names two pieces of follow-on
work left after the aggregate bounds on `slt timing` and the per-transaction
limits on `slt spi` and `slt i2c`. The repository does not rank them; see the
open questions.

- **Simulation alignment.** Compare a capture VCD against a simulation VCD
  from a shared reset or marker edge, as `bringup.md` advises doing by hand.
  Question first: is a stdlib VCD reader enough, and what tolerance model is
  right when the capture is sampled at 10 ns and the simulation is
  cycle-exact?
- **Remote stimulus orchestration.** Coordinating the capture with the device
  that drives the test. Nothing in the repository says what form this takes.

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
  real pin-through, loader, UART, SPI and I2C traffic, and the live
  edge-trigger run all wait on the FPGA board and its wrapper gateware
  (`bringup.md`). Blocker: hardware on the bench; no issue tracks it.
- **Loader readback.** `bringup.md` notes that raw pin captures alone do not
  establish that program memory was written correctly; that needs an exposed
  debug path or a test wrapper in the device under test, outside this
  repository.
- **Build step 5, the headless server.** It needs Saleae's preview server and
  preview client fetched onto a machine with the analyzer attached
  (`survey.md`, "Native headless server"); it cannot be done from a
  hardware-free worker.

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
   and the README still describe it as incoming, as of 2026-09-22. If it has,
   which stage's real capture should be recorded first?
2. With an offline check landed for all five stages, what should hardware-free
   work build next: simulation alignment or remote stimulus orchestration?
   `bringup.md` lists the follow-on work without an order.
3. Is the headless server (build step 5) still wanted, given that bench work
   uses the GUI automation server and the preview needs a machine with the
   analyzer attached?
4. Are HLA extensions (build step 6) still planned now that every bench
   protocol has an offline decoder in the package?
5. What bench-verified surface is the bar for the first tag and PyPI release?
