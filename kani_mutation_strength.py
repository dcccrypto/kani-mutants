#!/usr/bin/env python3
"""kani_mutation_strength.py — measure the BUG-DETECTION strength of the Kani
proof suite by mutation testing the engine it verifies.

WHY. "225/225 PASS" is a binary: every harness verifies. It says nothing about
how much real bug-detection power those proofs have. A cover-parsing gate can
catch proofs whose `kani::cover!` is dead; it does NOT catch a proof whose
assertion is satisfiable but too weak to detect a real defect (the tautology /
wrong-property / welded-fixture class). The standard way to measure that is
mutation testing: inject a bug into the engine code a proof claims to pin, and
see whether any proof FAILS (kills it). A mutant that all mapped proofs still
pass (SURVIVES) is a measurable hole — a real bug the suite cannot detect, or an
equivalent mutant to be triaged out by hand.

A mutation SPEC is a JSON list of mutants:
  [{ "id": "...", "target": "<fn name>", "file": "src/v16.rs",
     "find": "<exact source substring>", "replace": "<mutated substring>",
     "proofs": ["<harness>", ...],
     "expect": "KILLED" | "SURVIVED" | "?"   # optional, for self-test / CI }]

For each mutant the driver applies find->replace (which must match exactly once),
runs `cargo kani --tests --features fuzz` over the mapped harnesses in ONE
invocation, records KILLED if any harness reports `VERIFICATION:- FAILED` else
SURVIVED, then restores the file to its EXACT pre-mutation bytes (it does not use
`git checkout`, so uncommitted changes in the target file are preserved). A
mutant that does not compile yields no verdict and is reported ERROR, never
KILLED; a mutant that exceeds the time budget is reported TIMEOUT and the run
continues. The mapped proofs should be the ones that exercise the mutated code; a
survivor against its own most-relevant proofs is the finding.

Caveats: each mutant is a full CBMC re-solve (slow — run a spec deliberately, not
per commit); equivalent mutants cannot be detected automatically (triage every
survivor); a KILLED verdict means some mapped proof failed, not necessarily via
the intended assertion (confirm the failing check for headline claims).

USAGE
  kani_mutation_strength.py --spec spec.json
  kani_mutation_strength.py --spec spec.json --only position_delta

Exit code = number of UNEXPECTED results (a mutant whose outcome differs from its
explicit "expect"), so a curated spec gates CI.
"""
import argparse
import atexit
import json
import os
import re
import signal
import subprocess
import sys
import time

VERDICT_RE = re.compile(r"VERIFICATION:-\s*(SUCCESSFUL|FAILED)")
TIME_BUDGET_S = 1800

# Safety net: a mutant leaves the target file edited for the duration of one full
# CBMC re-solve (up to TIME_BUDGET_S). If the process is interrupted in that
# window, restore the original bytes so the source is never left mutated.
# (SIGKILL cannot be caught — the one unavoidable gap.)
_pending = None  # (path, original_bytes) of a currently-applied mutant


def _emergency_restore(*_):
    if _pending is not None:
        with open(_pending[0], "wb") as f:
            f.write(_pending[1])
    os._exit(130)


atexit.register(lambda: _pending and _emergency_restore())
for _sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
    try:
        signal.signal(_sig, _emergency_restore)
    except (ValueError, OSError):
        pass  # not in the main thread, or signal unsupported on this platform


def apply_mutant(m):
    """Apply a mutant either by byte SPAN (preferred; emitted by the AST
    generator kani-mutation-gen) or by a unique FIND->REPLACE substring. Return
    (original_bytes, None) so the caller can restore the file exactly, or
    (None, reason) if it cannot apply."""
    global _pending
    path = m["file"]
    with open(path, "rb") as f:
        raw = f.read()
    if "span" in m:
        s, e = m["span"]
        cur = raw[s:e].decode("utf-8", "replace")
        if "original" in m and cur != m["original"]:
            return None, f"span holds {cur!r}, expected {m['original']!r} (stale span — regenerate)"
        if m["replace"] == cur:
            return None, "no-op mutant"
        mutated = raw[:s] + m["replace"].encode("utf-8") + raw[e:]
    else:
        text = raw.decode("utf-8")
        n = text.count(m["find"])
        if n != 1:
            return None, f"find matched {n} times (need exactly 1)"
        if m["replace"] == m["find"]:
            return None, "replace is identical to find (no-op mutant)"
        mutated = text.replace(m["find"], m["replace"], 1).encode("utf-8")
    with open(path, "wb") as f:
        f.write(mutated)
    _pending = (path, raw)
    return raw, None


def restore(path, original_bytes):
    global _pending
    with open(path, "wb") as f:
        f.write(original_bytes)
    _pending = None


def kani(proofs, features="fuzz"):
    """Run the mapped harnesses. Return a list of verdict strings, or None if the
    run exceeded the time budget (TIMEOUT)."""
    flags = " ".join(f"--harness {p}" for p in proofs)
    try:
        r = subprocess.run(f"cargo kani --tests --features {features} {flags}",
                           shell=True, capture_output=True, text=True,
                           timeout=TIME_BUDGET_S)
    except subprocess.TimeoutExpired:
        return None
    return VERDICT_RE.findall(r.stdout + r.stderr)


def classify(verdicts):
    if verdicts is None:
        return "TIMEOUT", "timed out"
    if not verdicts:
        return "ERROR(no verdict)", "no verdict (did not compile or no such harness)"
    passed = sum(v == "SUCCESSFUL" for v in verdicts)
    detail = f"{passed}/{len(verdicts)} proofs passed"
    return ("KILLED" if "FAILED" in verdicts else "SURVIVED"), detail


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--spec", required=True)
    ap.add_argument("--only", default=None, help="substring filter on mutant id/target")
    ap.add_argument("--features", default="fuzz",
                    help="cargo kani --features value (default: fuzz; e.g. fuzz,closure)")
    args = ap.parse_args()

    with open(args.spec) as f:
        spec = json.load(f)
    if args.only:
        spec = [m for m in spec if args.only in m["id"] or args.only in m["target"]]

    results = []
    for m in spec:
        original, why = apply_mutant(m)
        if original is None:
            results.append((m, "SKIP", why, 0.0))
            print(f"  [{'SKIP':18}] {m['id']:42} ({why})")
            continue
        try:
            t0 = time.time()
            verdicts = kani(m["proofs"], args.features)
            dt = time.time() - t0
        finally:
            restore(m["file"], original)
        outcome, detail = classify(verdicts)
        results.append((m, outcome, detail, dt))
        print(f"  [{outcome:18}] {m['id']:42} ({dt:.0f}s) "
              f"target={m['target']} proofs={','.join(m['proofs'])}")

    killed = sum(1 for _, o, _, _ in results if o == "KILLED")
    survived = sum(1 for _, o, _, _ in results if o == "SURVIVED")
    scored = killed + survived
    print("\n" + "=" * 70)
    print(f"MUTATION SCORE: {killed}/{scored} killed  ({100*killed/scored:.0f}%)"
          if scored else "MUTATION SCORE: n/a (no scored mutants)")
    inconclusive = [(m, o) for m, o, _, _ in results if o in ("SKIP", "TIMEOUT", "ERROR(no verdict)")]
    if inconclusive:
        print(f"INCONCLUSIVE ({len(inconclusive)}): "
              + ", ".join(f"{m['id']}={o}" for m, o in inconclusive))

    survivors = [(m, d) for m, o, d, _ in results if o == "SURVIVED"]
    if survivors:
        print(f"\nSURVIVORS ({len(survivors)}) — no mapped proof detected the mutant "
              f"(each is a real bug the suite does not catch, OR an equivalent "
              f"mutant — triage manually):")
        for m, d in survivors:
            shown = m.get("original", m.get("find", "?"))
            print(f"  - {m['id']}: `{shown.strip()}` -> `{m['replace'].strip()}` "
                  f"in {m['target']} ({d})")

    # exit = count of results that defied an explicit expectation
    unexpected = 0
    for m, o, _, _ in results:
        exp = m.get("expect")
        if exp in ("KILLED", "SURVIVED") and o != exp:
            unexpected += 1
            print(f"\n  ! UNEXPECTED: {m['id']} expected {exp}, got {o}")
    return unexpected


if __name__ == "__main__":
    sys.exit(main())
