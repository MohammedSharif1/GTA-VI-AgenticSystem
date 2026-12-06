"""Pipeline runner and SQLite lifecycle CLI.

    python -m src.run check                       # environment + universal safe-zone + governance
    python -m src.run job jobs/example_job.yaml   # render dual _en.mp4 + _ar.mp4
    python -m src.run job JOB --dry-run           # gate + plan, no encoding
    python -m src.run approve <ID> [--proof PATH] # record human permission approval
    python -m src.run takedown <ID> --reason "..."# record takedown & revoke clearance
    python -m src.run flag-patch <PATCH_TAG>      # flag stale guides from older patches
    python -m src.run export-sheet out/sheet.csv  # export SQLite ledger to CSV
"""

import argparse
import json
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.db import LifecycleError, SqliteCandidateRepository  # noqa: E402
from src.job import JobError, load_job  # noqa: E402
from src.paths import db_path  # noqa: E402
from src.pipeline import (  # noqa: E402
    STATUS_BLOCKED,
    STATUS_SUCCESS,
    RenderResult,
    environment_report,
    render_job,
)


def _print_environment() -> int:
    report = environment_report()
    print("The Find Feed — environment")
    print("=" * 64)
    for tool, version in report["ffmpeg"].items():
        print(f"  {tool:<12} {version}")
    limits = report["limits"]
    if "error" in limits:
        print(f"  policy       ERROR: {limits['error']}")
        return 1
    print(f"  excerpt      max {limits['max_excerpt_seconds']:.0f}s (R2)")
    print(f"  cutscene     max {limits['max_cutscene_ratio']:.0%} of excerpt (R9)")
    print(
        f"  universal    {limits['universal_width']}x{limits['universal_height']} "
        f"(<= {limits['universal_max_duration']:.0f}s, "
        f"top>={limits['top_safe_pct']:.0f}%, "
        f"bottom>={limits['bottom_safe_pct']:.0f}%, "
        f"right>={limits['right_safe_pct']:.0f}%)"
    )
    print(f"  platforms    {', '.join(report['platforms'])}")
    print(f"  commercial   {limits['commercial_use']} (Option A locked)")
    print(f"  take2 req    {limits['take2_outreach_required']} ({limits['take2_outreach_status']})")
    print(f"  removal mail {limits['removal_contact_email']}")
    print(f"  db           {db_path()}")
    print()
    print("  Publish clearance is never granted automatically by rendering.")
    return 0


def _print_result(result: RenderResult, as_json: bool) -> int:
    if as_json:
        print(json.dumps(result.to_log(), ensure_ascii=False, indent=2))
    else:
        print()
        print("=" * 72)
        print(f"  Job {result.job_id} — {result.status}")
        print("=" * 72)
        for stage in result.stages:
            print(f"  [{stage.status:<8}] {stage.name}: {stage.detail}")
        for warning in result.warnings:
            print(f"  warning: {warning}")
        if result.error:
            print(f"  error: {result.error}")
        if result.output_en_path:
            print(f"  output EN: {result.output_en_path}")
        if result.output_ar_path:
            print(f"  output AR: {result.output_ar_path}")
        print(f"  audio strategy: {result.audio_strategy}")
        print(f"  audio muted:    {'yes' if result.audio_muted else 'no'}")
        print("  publish clearance: NO (requires operator approval)")
        print("=" * 72)

    if result.status == STATUS_SUCCESS:
        return 0
    if result.status == STATUS_BLOCKED:
        return 2
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="The Find Feed pipeline & lifecycle runner",
        epilog="Rendering is not publishing. Creator clips require human approval.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("check", help="Report FFmpeg, safe-zone, and governance status")

    job_parser = subparsers.add_parser("job", help="Render dual EN/AR shorts from a job YAML")
    job_parser.add_argument("job_file", help="Path to a job YAML file")
    job_parser.add_argument("--dry-run", action="store_true", help="Validate and plan without encoding")
    job_parser.add_argument("--json", action="store_true", help="Emit structured JSON output")

    app_parser = subparsers.add_parser("approve", help="Record human permission and approve for publish")
    app_parser.add_argument("candidate_id", help="Candidate ID in SQLite store")
    app_parser.add_argument("--proof", default=None, help="Optional proof URI or relative screenshot path")

    td_parser = subparsers.add_parser("takedown", help="Record takedown and revoke clearance")
    td_parser.add_argument("candidate_id", help="Candidate ID")
    td_parser.add_argument("--reason", required=True, help="Reason for takedown")

    patch_parser = subparsers.add_parser("flag-patch", help="Flag outdated guides from older patches")
    patch_parser.add_argument("patch_tag", help="Current GTA VI patch tag")

    exp_parser = subparsers.add_parser("export-sheet", help="Export SQLite ledger to CSV for Google Sheets")
    exp_parser.add_argument("output_csv", help="Destination CSV path")

    args = parser.parse_args(argv)

    if args.command == "check":
        return _print_environment()

    if args.command == "job":
        try:
            job = load_job(args.job_file)
        except JobError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        result = render_job(job, dry_run=args.dry_run)
        return _print_result(result, as_json=args.json)

    repo = SqliteCandidateRepository()
    try:
        if args.command == "approve":
            repo.record_permission(args.candidate_id, human_approved=True, proof_uri=args.proof)
            updated = repo.transition_status(args.candidate_id, "approved", actor="operator", note="Approved via CLI")
            print(f"Approved {updated['candidate_id']} (publish_clearance={updated['publish_clearance']})")
            return 0
        if args.command == "takedown":
            updated = repo.record_takedown(args.candidate_id, reason=args.reason)
            print(f"Recorded takedown for {updated['candidate_id']} (status={updated['status']})")
            return 0
        if args.command == "flag-patch":
            flagged = repo.flag_outdated_guides(args.patch_tag)
            print(f"Flagged {len(flagged)} outdated candidate(s) against patch {args.patch_tag}: {flagged}")
            return 0
        if args.command == "export-sheet":
            out_csv = repo.export_sheet_csv(args.output_csv)
            print(f"Exported SQLite ledger to {out_csv}")
            return 0
    except LifecycleError as exc:
        print(f"Lifecycle error: {exc}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
