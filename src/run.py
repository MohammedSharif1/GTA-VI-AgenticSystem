"""Pipeline runner and SQLite lifecycle CLI.

    python -m src.run check                       # environment + universal safe-zone + governance
    python -m src.run job jobs/example_job.yaml   # render dual _en.mp4 + _ar.mp4
    python -m src.run job JOB --dry-run           # gate + plan, no encoding
    python -m src.run agent --candidate <id>      # run full 8-agent graph on existing candidate
    python -m src.run agent --demo                # run full graph with demo candidate
    python -m src.run agent --discover            # live discovery from YouTube/Twitch
    python -m src.run agent --resume <id>         # resume from checkpoint
    python -m src.run approve <ID> [--proof PATH] # record human permission and approve for publish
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
from src.paths import db_path, raw_media_dir  # noqa: E402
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


def _generate_demo_video(output_path: Path) -> None:
    """Generate a synthetic 10-second 16:9 test clip with audio tone using FFmpeg."""
    from src.ffmpeg_tools import run_ffmpeg
    args = [
        "-y",
        "-f", "lavfi",
        "-i", "testsrc=duration=10:size=1280x720:rate=30",
        "-f", "lavfi",
        "-i", "sine=frequency=440:duration=10",
        "-c:v", "libx264",
        "-preset", "fast",
        "-crf", "23",
        "-pix_fmt", "yuv420p",
        "-c:a", "aac",
        "-b:a", "128k",
        "-shortest",
        str(output_path),
    ]
    run_ffmpeg(args, "Generating demo test video")


def _run_agent_command(args) -> int:
    """Run the multi-agent graph on a candidate."""
    from src.agents import run_agent_graph, create_initial_state
    from src.db import SqliteCandidateRepository, LifecycleError

    repo = SqliteCandidateRepository()

    # Handle --discover mode
    if args.discover:
        from src.agents.nodes.scout_agent_node import run_live_discovery, deduplicate_and_store
        candidates = run_live_discovery()
        stored = deduplicate_and_store(candidates, repo)
        print(f"Discovered and stored {len(stored)} new candidates: {stored}")
        return 0

    # Handle --resume mode
    if args.resume:
        candidate_id = args.resume
        candidate = repo.get_candidate(candidate_id)
        if not candidate:
            print(f"Candidate not found: {candidate_id}", file=sys.stderr)
            return 1

        checkpoint = None
        flags = candidate.get("flags", [])
        for flag in reversed(flags):
            if isinstance(flag, dict) and flag.get("type") == "agent_checkpoint":
                checkpoint = flag.get("data")
                break

        if checkpoint:
            initial_state = create_initial_state(candidate_id, candidate)
            initial_state["current_node"] = checkpoint.get("current_node", "scout_agent_node")
            initial_state["retry_count"] = checkpoint.get("retry_count", 0)
            initial_state["gates_passed"] = checkpoint.get("gates_passed", False)
            initial_state["source_resolved"] = checkpoint.get("source_resolved", False)
            initial_state["scout_result"] = checkpoint.get("scout_result")
            initial_state["hook_result"] = checkpoint.get("hook_result")
            initial_state["editor_result"] = checkpoint.get("editor_result")
            initial_state["audio_result"] = checkpoint.get("audio_result")
            initial_state["localization_result"] = checkpoint.get("localization_result")
            initial_state["qa_result"] = checkpoint.get("qa_result")
            initial_state["output_en_path"] = checkpoint.get("output_en_path")
            initial_state["output_ar_path"] = checkpoint.get("output_ar_path")
            initial_state["audio_strategy"] = checkpoint.get("audio_strategy")
            print(f"Resuming {candidate_id} from {initial_state['current_node']}")
        else:
            initial_state = create_initial_state(candidate_id, candidate)
            print(f"No checkpoint found for {candidate_id}; starting fresh")

        try:
            final_state = run_agent_graph(initial_state, repo)
        except Exception as exc:
            print(f"Agent graph failed: {exc}", file=sys.stderr)
            return 1

        print(f"Resumed candidate {candidate_id} — current_node: {final_state['current_node']}")
        return 0 if final_state.get("qa_result", {}).get("passed", False) else 1

    # Handle --demo mode
    if args.demo:
        demo_id = "demo_candidate_001"
        demo_job = {
            "id": demo_id,
            "candidate_id": demo_id,
            "source_type": "operator_original",
            "source_url": "https://example.com/demo",
            "creator_name": "The Find Feed",
            "creator_channel_url": "",
            "topic_summary": "GTA VI Hidden Location Demo",
            "category": "new_discovery",
            "sensitivity": "Green",
            "start_time": 0.0,
            "end_time": 10.0,
            "cutscene_seconds": 0.0,
            "language_spoken": "en",
            "has_creator_speech": False,
            "licensed_music_audible": False,
            "use_ai_voiceover": True,
            "commercial_use": False,
            "human_approved": True,
            "platforms": ["youtube_shorts"],
            "source_file": "demo.mp4",
        }
        demo_path = raw_media_dir() / "demo.mp4"
        if not demo_path.is_file():
            print(f"Demo video not found at {demo_path}; generating synthetic 10s test clip...")
            demo_path.parent.mkdir(parents=True, exist_ok=True)
            try:
                _generate_demo_video(demo_path)
                print(f"Generated demo video: {demo_path}")
            except Exception as exc:
                print(f"Failed to generate demo video: {exc}", file=sys.stderr)
                return 1

        # Save demo candidate to DB
        try:
            repo.save_candidate(demo_job)
        except Exception:
            pass  # May already exist
    else:
        candidate_id = args.candidate
        candidate = repo.get_candidate(candidate_id)
        if not candidate:
            print(f"Candidate not found: {candidate_id}", file=sys.stderr)
            return 1
        demo_id = candidate_id
        demo_job = candidate

    print(f"Running agent graph for candidate: {demo_id}")
    print("=" * 60)

    initial_state = create_initial_state(demo_id, demo_job)

    try:
        final_state = run_agent_graph(initial_state, repo)
    except Exception as exc:
        print(f"Agent graph failed: {exc}", file=sys.stderr)
        import traceback
        traceback.print_exc()
        return 1

    # Print final state summary
    print()
    print("=" * 60)
    print(f"Candidate {demo_id} — Final State")
    print("=" * 60)
    print(f"  Status: {final_state.get('job', {}).get('status', 'unknown')}")
    print(f"  Current Node: {final_state.get('current_node')}")
    print(f"  Retry Count: {final_state.get('retry_count')}")
    print(f"  Gates Passed: {final_state.get('gates_passed')}")
    print(f"  Source Resolved: {final_state.get('source_resolved')}")
    print(f"  Output EN: {final_state.get('output_en_path')}")
    print(f"  Output AR: {final_state.get('output_ar_path')}")
    print(f"  Audio Strategy: {final_state.get('audio_strategy')}")
    if final_state.get("last_error"):
        print(f"  Error: {final_state['last_error']}")
    if final_state.get("qa_result"):
        qa = final_state["qa_result"]
        print(f"  QA Passed: {qa.get('passed')}")
        if qa.get("failures"):
            for f in qa["failures"]:
                print(f"    - {f['check']}: {f['detail']}")
    print("=" * 60)

    return 0 if final_state.get("qa_result", {}).get("passed") else 1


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

    agent_parser = subparsers.add_parser("agent", help="Run full multi-agent graph on a candidate")
    agent_group = agent_parser.add_mutually_exclusive_group(required=True)
    agent_group.add_argument("--candidate", help="Candidate ID to process through the agent graph")
    agent_group.add_argument("--demo", action="store_true", help="Run with a synthetic demo candidate")
    agent_group.add_argument("--discover", action="store_true", help="Run live discovery from YouTube/Twitch")
    agent_group.add_argument("--resume", help="Resume from checkpointed state for a candidate")
    agent_parser.add_argument("--youtube-channel", help="YouTube channel ID for discovery")
    agent_parser.add_argument("--twitch-game", help="Twitch game ID for discovery")
    agent_parser.add_argument("--limit", type=int, default=10, help="Max candidates to discover")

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

    if args.command == "agent":
        return _run_agent_command(args)

    repo = SqliteCandidateRepository()
    try:
        if args.command == "approve":
            candidate_id = args.candidate_id
            candidate = repo.get_candidate(candidate_id)
            if not candidate:
                print(f"Candidate not found: {candidate_id}", file=sys.stderr)
                return 1

            print(f"\n{'='*60}")
            print(f"  Candidate Review: {candidate_id}")
            print(f"{'='*60}")
            print(f"  Source Type:     {candidate.get('source_type')}")
            print(f"  Creator:         {candidate.get('creator_name')}")
            print(f"  Topic:           {candidate.get('topic_summary')}")
            print(f"  Category:        {candidate.get('category')}")
            print(f"  Status:          {candidate.get('status')}")
            print(f"  QA Passed:       {candidate.get('qa_passed')}")
            print(f"  Output EN:       {candidate.get('output_en')}")
            print(f"  Output AR:       {candidate.get('output_ar')}")
            print(f"  Audio Strategy:  {candidate.get('audio_strategy')}")
            print(f"  Publish Clearance: {candidate.get('publish_clearance')}")
            print(f"{'='*60}\n")

            proof = args.proof
            if not proof:
                proof = input("Enter permission proof URI (or press Enter to skip): ").strip() or None

            repo.record_permission(candidate_id, human_approved=True, proof_uri=proof)
            updated = repo.transition_status(candidate_id, "approved", actor="operator", note="Approved via CLI")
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
