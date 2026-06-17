#!/usr/bin/env python3
"""kani_mutation_gate.py — a build-failing proof-strength regression gate.

Runs a curated set of MUST-KILL mutants (operator swaps and a dropped guard on
safety-critical functions whose proofs are known to pin them) and fails if any
survives — i.e. if a proof was weakened so it no longer catches that fault. This
is the mutation analog of a coverage floor: cheap enough for CI (a handful of
fast-proof controls), and it catches the proof-strength regressions that
"N/N SUCCESSFUL" hides.

The gate spec is a list of mutants with `"expect": "KILLED"`. Keep it to controls
whose mapped proofs run in seconds, so the gate finishes in a few minutes. (For a
broader, slower measurement use kani_mutation_score.py instead.)

  kani_mutation_gate.py --spec gate_spec.json
  exit 0 = every control killed (gate passes); nonzero = a control survived.
"""
import argparse
import json
import sys

import kani_mutation_strength as drv  # the driver lives alongside this file


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--spec", required=True, help="JSON list of must-kill control mutants")
    ap.add_argument("--features", default="fuzz")
    args = ap.parse_args()

    spec = json.load(open(args.spec))
    failures = []
    for m in spec:
        original, why = drv.apply_mutant(m)
        if original is None:
            print(f"  [SKIP] {m.get('id', '?')}: {why}")
            failures.append((m.get("id", "?"), f"SKIP ({why})"))
            continue
        try:
            verdicts = drv.kani(m["proofs"], args.features)
        finally:
            drv.restore(m["file"], original)
        outcome, _ = drv.classify(verdicts)
        ok = outcome == "KILLED"
        print(f"  [{'PASS' if ok else 'FAIL'}] {m.get('id', '?')} ({outcome})")
        if not ok:
            failures.append((m.get("id", "?"), outcome))

    print("=" * 64)
    if failures:
        print(f"GATE FAIL: {len(failures)}/{len(spec)} control(s) not killed — a proof "
              f"no longer catches the injected fault:")
        for cid, outcome in failures:
            print(f"  - {cid}: {outcome}")
        return 1
    print(f"GATE PASS: all {len(spec)} controls killed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
