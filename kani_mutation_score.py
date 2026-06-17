#!/usr/bin/env python3
"""kani_mutation_score.py — one command from a function list to a per-function
mutation-score TABLE.

For each target {function, file, proofs}, it calls the AST generator
(kani-mutation-gen) to enumerate every mutant for that function across a
principled operator set (ROR/LCR/AOR/BOOL/COND/SDL), runs each mutant against the
function's covering proofs via the kani_mutation_strength driver, and reports

    function                          score   survivors
    position_delta_increases_risk     5/5     -
    consume_domain_insurance_neg_pnl  12/13   1  (SDL L#### survived)

where score = killed / (killed + survived) over EVERY generated mutant — a real
per-function mutation score, not a hand-picked sample. Survivors are
auto-discovered gaps (a fault the function's proofs do not catch) or equivalent
mutants, to be triaged. Unviable (non-compiling) mutants are excluded.

  targets.json:  [{"function": "...", "file": "src/v16.rs", "proofs": ["..."]}, ...]
  kani_mutation_score.py --targets targets.json --gen path/to/kani-mutation-gen
"""
import argparse
import json
import os
import subprocess
import sys

import kani_mutation_strength as drv  # the driver lives alongside this file


def generate(gen_bin, file, fn, proofs):
    try:
        r = subprocess.run([gen_bin, file, fn, *proofs], capture_output=True, text=True)
    except (FileNotFoundError, PermissionError) as ex:
        sys.exit(f"generator not runnable at --gen {gen_bin!r}: {ex}")
    if r.returncode != 0:
        print(f"  ! generator failed for {fn}: {r.stderr.strip()}", file=sys.stderr)
        return []
    muts = json.loads(r.stdout) if r.stdout.strip() else []
    if not muts:
        print(f"  ! no mutants for {fn} (function not found, or no mutable sites?)", file=sys.stderr)
    return muts


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--targets", required=True, help="JSON list of {function, file, proofs}")
    ap.add_argument("--gen", default="kani-mutation-gen", help="path to the AST generator binary")
    ap.add_argument("--features", default="fuzz", help="cargo kani --features (default: fuzz)")
    ap.add_argument("--coverage-map", default=None,
                    help="coverage_map.json from kani_coverage_map.py; when set, each mutant "
                         "is mapped to the harnesses covering its line automatically, and a "
                         "mutant on a line no harness covers is reported UNCOVERED without running")
    args = ap.parse_args()

    covmap = json.load(open(args.coverage_map)) if args.coverage_map else None
    targets = json.load(open(args.targets))
    by_fn = {}  # function -> list of (outcome, mutant)
    for t in targets:
        muts = generate(args.gen, t["file"], t["function"], t.get("proofs", []))
        by_fn.setdefault(t["function"], [])
        for m in muts:
            if covmap is not None:
                # coverage-map keys are absolute paths (from Kani's output);
                # normalize so relative paths in targets.json still match.
                key_abs = f"{os.path.abspath(m['file'])}:{m['line']}"
                m["proofs"] = covmap.get(key_abs, covmap.get(f"{m['file']}:{m['line']}", []))
                if not m["proofs"]:
                    by_fn[t["function"]].append(("UNCOVERED", m))
                    print(f"  [{'UNCOVERED':18}] {m['id']} (no harness covers line {m['line']})")
                    continue
            original, why = drv.apply_mutant(m)
            if original is None:
                by_fn[t["function"]].append(("SKIP", m))
                continue
            try:
                verdicts = drv.kani(m["proofs"], args.features)
            finally:
                drv.restore(m["file"], original)
            outcome, _ = drv.classify(verdicts)
            by_fn[t["function"]].append((outcome, m))
            print(f"  [{outcome:18}] {m['id']} -> {','.join(m['proofs'])}")

    print("\n" + "=" * 78)
    print(f"{'FUNCTION':46} {'SCORE':>7}  SURVIVORS")
    print("-" * 78)
    tot_killed = tot_scored = 0
    survivor_lines = []
    for fn, outs in by_fn.items():
        killed = sum(1 for o, _ in outs if o == "KILLED")
        survived = [m for o, m in outs if o == "SURVIVED"]
        uncovered = [m for o, m in outs if o == "UNCOVERED"]
        not_killed = survived + uncovered
        scored = killed + len(not_killed)
        tot_killed += killed
        tot_scored += scored
        score = f"{killed}/{scored}" if scored else "n/a"
        gaps = (f"{len(not_killed)}" + (f" ({len(uncovered)} uncovered)" if uncovered else "")) \
            if not_killed else "-"
        print(f"{fn:46} {score:>7}  {gaps}")
        for tag, lst in (("SURVIVED ", survived), ("UNCOVERED", uncovered)):
            for m in lst:
                survivor_lines.append(
                    f"  [{tag}] {fn}: {m['op']} L{m.get('line','?')} "
                    f"`{m['original'].strip()[:48]}` -> `{m['replace'].strip()[:24]}`")
    print("-" * 78)
    overall = f"{tot_killed}/{tot_scored} ({100*tot_killed/tot_scored:.0f}%)" if tot_scored else "n/a"
    print(f"{'OVERALL mutation score':46} {overall}")
    if survivor_lines:
        print(f"\nSURVIVORS ({len(survivor_lines)}) — auto-discovered faults no mapped proof "
              f"caught (triage: real gap vs equivalent mutant):")
        print("\n".join(survivor_lines))
    return len(survivor_lines)


if __name__ == "__main__":
    sys.exit(main())
