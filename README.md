# kani-mutants

Mutation testing for [Kani](https://github.com/model-checking/kani) proof suites:
measure how much bug-detection strength a set of proofs actually has, by injecting
faults into the verified code and checking whether some proof *fails*.

`cargo kani` reporting `N/N SUCCESSFUL` tells you the proofs verify, not that any
of them would catch a bug in the code they verify. A harness can pass while its
`kani::cover!` is dead, or while its assertion is a tautology, the wrong property,
or welded true by a fixture constant. Coverage and cover-reachability tell you a
line was *executed*; only mutation testing tells you the assertion is *strong
enough to catch a fault on that line*.

There is no off-the-shelf option for Kani specifically. `cargo-mutants` (the
standard Rust mutation tool) runs `cargo test`/`cargo nextest`, and
`#[kani::proof]` harnesses execute only under `cargo kani`, with no hook to
substitute it, so a `cargo test`-driven mutator never touches a Kani proof. The
thesis (mutate the verified program, require a proof to fail) is
falsification-driven verification — Groce et al., *How Verified is My Code?
Falsification-Driven Verification*, ASE 2015, for C/CBMC. Certora's Gambit is the
analog for their Solidity verifier: mutation generation to assess CVL
formal-verification specs. This is a reusable, coverage-mapped realization for
Rust + Kani.

## How it works

Four pieces, each usable on its own:

- **`gen/`** (`kani-mutation-gen`, Rust + `syn`) — parses a target function and
  emits every mutant across a principled operator set, as exact byte-span edits:
  ROR (relational), LCR (`&&`/`||`), AOR (arithmetic), BOOL (literal flip),
  COND (force an `if` guard true/false, to check rejection clauses are pinned),
  and SDL (statement deletion, to check side-effecting statements are pinned).
- **`kani_coverage_map.py`** — runs Kani's `--coverage` (`-Z source-coverage`)
  over a set of harnesses and builds a `(file, line) → [harness]` map. A mutant
  at line L is catchable only by a harness whose symbolic execution reaches L.
- **`kani_mutation_score.py`** — generates mutants for each target function, maps
  each to its covering harnesses *from the coverage map*, runs them, and reports a
  per-function score table. A mutant on a line no harness reaches is reported
  `UNCOVERED` (a guaranteed survivor) without being run. Triaging the survivors
  is left to you.
- **`kani_mutation_strength.py`** — the driver underneath: applies a mutant
  (byte-span or unique find/replace), runs the mapped harnesses in one
  `cargo kani` invocation, records KILLED (some harness `FAILED`) / SURVIVED /
  TIMEOUT / ERROR (no verdict, e.g. does not compile), and restores the exact
  bytes (including on `SIGINT`/`SIGTERM`; `SIGKILL` is the one uncatchable gap).
- **`kani_mutation_gate.py`** — a build-failing CI gate: runs a curated set of
  must-kill controls (operator swaps on functions whose proofs pin them) and
  exits non-zero if any survives — i.e. if a proof was weakened so it no longer
  catches that fault. The mutation analog of a coverage floor; keep the controls
  fast-proof so it finishes in a few minutes.

## Quickstart

```sh
# build the generator
cargo build --release --manifest-path gen/Cargo.toml

# run the rest from the target Kani project root, so `cargo kani` runs there.

# 1. build the coverage map once. harnesses.txt is one harness name per line —
#    the harnesses whose coverage should inform the mapping.
python3 kani_coverage_map.py --harness-file harnesses.txt --out coverage_map.json

# 2. score. targets.json is [{"function": "...", "file": "src/..."}, ...]
python3 kani_mutation_score.py \
    --targets targets.json \
    --gen path/to/gen/target/release/kani-mutation-gen \
    --coverage-map coverage_map.json

# as a CI gate: exit non-zero if any must-kill control survives (a proof weakened).
# gate_spec.json is a curated list of mutants with "expect": "KILLED".
python3 kani_mutation_gate.py --spec examples/gate_spec.json
```

With a coverage map, no proof mapping is done by hand. (To pin harnesses manually
instead, add `"proofs": ["harness", ...]` to a target and omit `--coverage-map`.)

## What it produces

Run against seven hand-selected functions of the percolator v16 risk engine's
gate/arithmetic core (52 AST-generated mutants, mapped automatically). This is a
per-function demonstration on those functions, not a whole-suite score:

```
FUNCTION                                         SCORE  SURVIVORS
position_delta_increases_risk                      5/5  -
loss_stale_trade_scope_allowed                     3/3  -
liquidation_uncovered_loss_after_principal         4/7  3
trade_preflight_risk_gate                          5/5  -
target_effective_lag_adverse_delta               10/12  2
adjust_u128                                        8/9  1
scaled_adl_delta_fast                            11/11  -
OVERALL                                         46/52 (88%)
```

The survivors are reported for triage. Most are equivalent mutants — boundary
shifts whose boundary value is a no-op (e.g. `a >= b → a > b`, which returns the
same result at `a == b`). A few expose conservative, safe-direction branches that
no proof pins exactly. That is the signal mutation testing is for: a concrete
score plus a short list of survivors to inspect.

Pointed at the value-conservation / no-loss-of-funds core (the lien and insurance
paths) the same way:

```
FUNCTION                                         SCORE  SURVIVORS
prepare_insurance_lien_terminal_release_delta    35/36  1
liquidation_uncovered_loss_after_principal         4/7  3
consume_domain_insurance_for_negative_pnl         8/13  5
OVERALL                                         47/56 (84%)
```

One function in this set is effectively bulletproof — its only survivor is an
equivalent `if x == 0` no-op guard. The rest triage to equivalent mutants and
conservative branches, plus a small number of unpinned state-updates worth a
closer look: a field one path writes but no proof in the mapped set checks. That
cross-property kind of gap is exactly what mutation testing surfaces for follow-up.

## Limitations

- Each mutant is a full CBMC re-solve. This measures function-by-function on the
  functions you point it at; it does not brute-force thousands of mutants over a
  whole codebase the way `cargo test`-based tools do — that model does not
  transfer to a bounded model checker.
- Equivalent mutants cannot be detected automatically (it is undecidable in
  general). Every survivor needs a human glance; the boundary-shift survivors
  above are the common shape.
- A KILLED verdict means some mapped proof failed, not necessarily via the
  intended assertion. For a headline claim, confirm the failing check.
- An `UNCOVERED` result reflects the completeness of the coverage map, not proof
  strength: build the map from every harness that could reach the target lines,
  or a covering proof may be missed.
