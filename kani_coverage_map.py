#!/usr/bin/env python3
"""kani_coverage_map.py — build a (file, line) -> [harnesses] coverage map from
Kani source-based coverage, so mutants can be mapped to their covering proofs
AUTOMATICALLY instead of by hand.

A mutant at source line L is catchable only by a harness whose symbolic execution
reaches L. Kani's `--coverage` (-Z source-coverage) records, per harness, every
COVERED source region. This runs coverage over a set of harnesses in one
invocation, parses the per-harness `*_kaniraw.json` regions, and writes a cached
map { "file:line": ["harness", ...] }. The mutation driver then maps each
generated mutant to exactly the harnesses that cover its line — and a mutant on a
line NO harness covers is a guaranteed survivor (uncovered code) without running.

  kani_coverage_map.py --harnesses H1 H2 ...  --out coverage_map.json
  kani_coverage_map.py --harness-file harnesses.txt --out coverage_map.json
"""
import argparse
import glob
import json
import os
import subprocess
import sys


def run_coverage(harnesses, features):
    flags = " ".join(f"--harness {h}" for h in harnesses)
    cmd = (f"cargo kani --tests --features {features} "
           f"-Z source-coverage -Z unstable-options --coverage {flags}")
    print(f"  running coverage over {len(harnesses)} harness(es) ...", file=sys.stderr)
    subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=7200)


def latest_kanicov_dir():
    dirs = glob.glob("target/kani/*/kanicov_*")
    return max(dirs, key=os.path.getmtime) if dirs else None


def covered_lines(rawfile):
    """Return {(file, line)} marked COVERED in one harness's raw coverage."""
    d = json.load(open(rawfile))
    out = set()
    for _fpath, regions in d.get("data", {}).items():
        for r in regions:
            if r.get("status") != "COVERED":
                continue
            reg = r["region"]
            f, s, e = reg["file"], reg["start"][0], reg["end"][0]
            for ln in range(s, e + 1):
                out.add((f, ln))
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--harnesses", nargs="*", default=[])
    ap.add_argument("--harness-file", default=None, help="file with one harness name per line")
    ap.add_argument("--features", default="fuzz")
    ap.add_argument("--out", default="coverage_map.json")
    args = ap.parse_args()

    harnesses = list(args.harnesses)
    if args.harness_file:
        harnesses += [l.strip() for l in open(args.harness_file) if l.strip()]
    if not harnesses:
        ap.error("provide --harnesses or --harness-file")

    run_coverage(harnesses, args.features)
    d = latest_kanicov_dir()
    if not d:
        print("no kanicov dir produced", file=sys.stderr)
        return 1

    # Match each *_kaniraw.json to its harness. The harness name is a suffix of
    # the mangled stem; pick the LONGEST matching name so that `foo` does not
    # claim `foo_extended`'s file. Kani may emit several raw files per harness;
    # union their lines and count distinct owners (not files).
    line_map = {}  # "file:line" -> set(harness)
    owners_seen = set()
    for raw in glob.glob(os.path.join(d, "*_kaniraw.json")):
        stem = os.path.basename(raw)
        if stem.endswith("_kaniraw.json"):
            stem = stem[: -len("_kaniraw.json")]
        cands = [h for h in harnesses if stem.endswith(h)]
        owner = max(cands, key=len) if cands else None
        if owner is None:
            continue
        owners_seen.add(owner)
        for (f, ln) in covered_lines(raw):
            line_map.setdefault(f"{f}:{ln}", set()).add(owner)

    out = {k: sorted(v) for k, v in line_map.items()}
    json.dump(out, open(args.out, "w"))
    missing = sorted(set(harnesses) - owners_seen)
    print(f"coverage map: {len(out)} covered lines from {len(owners_seen)}/{len(harnesses)} "
          f"harnesses -> {args.out}", file=sys.stderr)
    if missing:
        print(f"  WARNING: no coverage parsed for {len(missing)} harness(es): "
              f"{', '.join(missing[:5])}{' ...' if len(missing) > 5 else ''}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
