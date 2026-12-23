#!/usr/bin/env python3
"""
Confirm a stamped ELF is one Sentry can actually symbolicate against.

Every other step in the release chain reports success whether or not it worked. If the
build-id note failed to land, `objcopy` still exits 0; the upload still succeeds; the
events still arrive. The only symptom is `<unknown>` on every frame, days later, from a
device you no longer have on your desk.

This asks the question directly, with `sentry debug-files check`, which reads the file the
way the upload does and applies the same usability rule sentry-cli always has:

  * is the file usable at all — does it have a debug identifier and debug information?
  * is that identifier the one the firmware was compiled to report?

The second half is the one that matters for a build matrix. Each variant compiles in its
own build-id, and a mismatch means Sentry has debug files for a binary that is not the one
that crashed.

    scripts/check_debug_file.py firmware.elf --expect-debug-id 12345678-...
"""

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Optional

# `sentry debug-files check` exits 1 for a file it can read but Sentry cannot use, and still
# prints the report. Any other non-zero code means it could not read the file at all.
EXIT_NOT_USABLE = 1


def features_of(debug_object: dict[str, object]) -> str:
    names = (("hasSymbols", "symtab"), ("hasDebugInfo", "debug"),
             ("hasUnwindInfo", "unwind"), ("hasSources", "sources"))
    return ", ".join(name for key, name in names if debug_object.get(key) is True) or "none"


def parse_report(stdout: str) -> Optional[tuple[bool, list[dict[str, object]]]]:
    """`usable` and `objects` of a `debug-files check --json` report, or None."""
    try:
        report: object = json.loads(stdout)
    except json.JSONDecodeError:
        return None
    if not isinstance(report, dict):
        return None
    objects: object = report.get("objects")
    if not isinstance(objects, list):
        return None
    return (report.get("usable") is True,
            [entry for entry in objects if isinstance(entry, dict)])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    parser.add_argument("elf", type=Path)
    parser.add_argument("--expect-debug-id",
                        help="fail unless the ELF carries this debug id")
    parser.add_argument("--sentry", default="sentry",
                        help="path to the Sentry CLI (default: `sentry`, found on PATH)")
    parser.add_argument("--optional", action="store_true",
                        help="warn instead of failing when the Sentry CLI is not installed")
    args = parser.parse_args()

    if not args.elf.is_file():
        print(f"error: no such ELF: {args.elf}", file=sys.stderr)
        return 1

    if shutil.which(args.sentry) is None:
        message = (f"{args.sentry} not found, so the debug file was not verified.\n"
                   "       curl -fsSL https://cli.sentry.dev/install | bash, or see "
                   "https://cli.sentry.dev")
        if args.optional:
            print(f"  (skipped: {message})")
            return 0
        print(f"error: {message}", file=sys.stderr)
        return 1

    result = subprocess.run([args.sentry, "debug-files", "check", "--json", str(args.elf)],
                            capture_output=True, text=True, check=False)
    if result.returncode not in (0, EXIT_NOT_USABLE):
        print(f"error: {args.sentry} could not read {args.elf.name}:\n{result.stderr.strip()}",
              file=sys.stderr)
        return 1

    report = parse_report(result.stdout)
    if report is None:
        print(f"error: unexpected output from {args.sentry}:\n{result.stdout[:400]}",
              file=sys.stderr)
        return 1
    usable, objects = report

    if not usable:
        # A missing or all-zero debug id is what an un-stamped ELF reports, and is by far
        # the most common way to get here.
        print(f"error: Sentry cannot use {args.elf.name}: it has no debug id or no debug "
              "information.\n"
              "       The build-id note is missing or the file was stripped; see "
              "scripts/stamp_build_id.py.", file=sys.stderr)
        return 1

    found = [str(debug_object.get("debugId")) for debug_object in objects]
    if args.expect_debug_id and args.expect_debug_id not in found:
        print(f"error: {args.elf.name} carries debug_id {', '.join(found)},\n"
              f"       but the firmware reports {args.expect_debug_id}.\n"
              "       Sentry matches on that id, so nothing would resolve. The ELF was\n"
              "       probably stamped with a different build-id than the one compiled in.",
              file=sys.stderr)
        return 1

    first = objects[0] if objects else {}
    print(f"  usable, features: {features_of(first)}")
    print(f"  debug_id {first.get('debugId')}  arch {first.get('arch')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
