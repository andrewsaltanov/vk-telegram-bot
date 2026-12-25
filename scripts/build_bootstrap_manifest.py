#!/usr/bin/env python3
"""Build a metadata-only bootstrap manifest, offline. Dry run by default."""
import argparse
import json
import os
from pathlib import Path
import sys

from bootstrap_history import (
    DEFAULT_CUTOFF, HistoryEvidenceError, parse_bindings, new_manifest,
    build_from_export, validate_operator_manifest, summarize,
)

MAX_JSON_BYTES = 128 * 1024 * 1024


def _load(path):
    path = Path(path)
    if path.stat().st_size > MAX_JSON_BYTES:
        raise HistoryEvidenceError("JSON too large; use a date-limited text-only export")
    with path.open(encoding="utf-8") as file:
        return json.load(file)


def _save_new(path, data):
    # Refuse overwrite, create a private metadata artifact, not a live DB.
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(data, file, ensure_ascii=False, indent=2)
            file.write("\n")
    except Exception:
        Path(path).unlink(missing_ok=True)
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bindings", required=True, help="attested exact group + all six existing topic IDs")
    parser.add_argument("--cutoff", default=DEFAULT_CUTOFF)
    parser.add_argument("--coverage-end", required=True, help="actual verified UTC/offset time through old bot stop")
    parser.add_argument("--coverage-start", help="actual export start (default cutoff), may be later for partial evidence")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--export", help="verified Telegram Desktop JSON export (requires bot_user_id in bindings)")
    mode.add_argument("--operator-map", help="explicit reviewed mapping JSON; not an automatic match")
    mode.add_argument("--template", action="store_true", help="empty six-topic mapping template")
    parser.add_argument("--confirm-operator-mappings", action="store_true",
                        help="attest that exact source and Telegram message IDs were individually checked")
    parser.add_argument("--output", help="new manifest file; omitted means dry run")
    args = parser.parse_args()
    try:
        bindings = parse_bindings(_load(args.bindings))
        if args.export:
            if args.confirm_operator_mappings:
                raise HistoryEvidenceError("Operator attestation flag is only for explicit maps")
            data = build_from_export(_load(args.export), bindings,args.cutoff,args.coverage_end,
                                     coverage_start=args.coverage_start)
        elif args.operator_map:
            if not args.confirm_operator_mappings:
                raise HistoryEvidenceError("Operator mapping requires --confirm-operator-mappings after checking exact IDs")
            if args.coverage_start:
                raise HistoryEvidenceError("Specify each topic's exact coverage in the operator map")
            data = validate_operator_manifest(_load(args.operator_map),bindings,args.cutoff,args.coverage_end,
                                              trust_operator=True)
        else:
            data = new_manifest(bindings,args.cutoff,args.coverage_end,coverage_start=args.coverage_start)
        print(json.dumps(summarize(data), ensure_ascii=False, indent=2))
        if args.output:
            _save_new(args.output, data)
            print("Created private metadata manifest; no DB writes or API calls.")
        else:
            print("Dry run: no files modified, no APIs called. Unmatched/ambiguous sources remain for manual review.")
        return 0
    except HistoryEvidenceError as e:
        print(f"REFUSED: {e}",file=sys.stderr)
        return 2
    except Exception as e:
        # Never echo export contents, token URLs or filenames supplied by an
        # untrusted document. Diagnostics only use exception class.
        print(f"REFUSED: {type(e).__name__}; check JSON, paths and required metadata.",file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
