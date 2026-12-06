"""Comprehensive tests verifying all 10 architectural decisions end-to-end."""

import json
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from src.arabic import generate_arabic_ass_subtitles, load_glossary, translate_to_arabic
from src.audio import (
    STRATEGY_KEEP_ORIGINAL,
    STRATEGY_SEPARATED_VOCALS,
    STRATEGY_TTS_ONLY,
    STRATEGY_TTS_WITH_DUCKED_SFX,
    SeparationResult,
    build_ducking_filter_chain,
    resolve_audio_for_job,
)
from src.credit import format_caption_credit, generate_credit_text, render_attribution_markdown
from src.db import LifecycleError, SqliteCandidateRepository
from src.dedup import canonicalize_source_url, normalize_evidence_list, normalize_topic_key
from src.find_feed import SAMPLE_CANDIDATE, save_candidate_record, triage_candidate
from src.hook_agent import run_hook_agent
from src.ingestion import IngestionRegistry
from src.job import PASSTHROUGH_FIELDS, job_from_candidate, normalise_job
from src.paths import project_root, to_relative_path
from src.pipeline import STATUS_SUCCESS, render_job
from src.qa import run_qa
from src.scout_agent import YouTubeScout, parse_youtube_rss, scout_items
from src.tts import TTSResult, resolve_narrator_voice

REPO_ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# Decision 1: Credit polymorphism & dynamic email
# ---------------------------------------------------------------------------


def test_credit_text_polymorphism(sandbox):
    assert generate_credit_text("Me", source_type="operator_original") is None
    assert generate_credit_text("Anyone", source_type="official_rockstar") == "Source: Rockstar Games"
    assert (
        generate_credit_text(
            "ViceCityExplorer",
            "https://youtube.com/@ViceCityExplorer",
            source_type="creator_clip",
        )
        == "Source: ViceCityExplorer"
    )
    assert (
        generate_credit_text(
            "Vice City",
            "https://youtube.com/@ViceCityExplorer",
            source_type="creator_clip",
        )
        == "Source: Vice City (@ViceCityExplorer)"
    )


def test_dynamic_removal_email_injection(sandbox):
    captions = format_caption_credit(
        {"source_type": "creator_clip", "creator_name": "Alex", "source_url": "https://youtu.be/1"}
    )
    assert "beeecherbeecher@gmail.com" in captions["en"]
    assert "beeecherbeecher@gmail.com" in captions["ar"]
    rendered_doc = render_attribution_markdown(REPO_ROOT / "docs" / "attribution.md")
    assert "{removal_contact_email}" not in rendered_doc
    assert "beeecherbeecher@gmail.com" in rendered_doc


# ---------------------------------------------------------------------------
# Decision 2: Scouting & Ingestion
# ---------------------------------------------------------------------------


def test_scout_youtube_rss_velocity_and_opt_out_filter(sandbox):
    recent_ts = (datetime.now(timezone.utc) - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    rss_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
    <feed xmlns:yt="http://www.youtube.com/xml/schemas/2015"
          xmlns:media="http://search.yahoo.com/mrss/"
          xmlns="http://www.w3.org/2005/Atom">
      <title>GTA VI Explorer</title>
      <entry>
        <yt:videoId>vid123</yt:videoId>
        <title>Secret Easter Egg in GTA VI Vice Beach!</title>
        <link rel="alternate" href="https://www.youtube.com/watch?v=vid123"/>
        <published>{recent_ts}</published>
        <media:group>
          <media:description>01:10 Hidden cave discovery</media:description>
          <media:community><media:statistics views="5000"/></media:community>
        </media:group>
      </entry>
    </feed>"""
    items = parse_youtube_rss(rss_xml, channel_url="https://youtube.com/@GTAExplorer")
    discoveries = scout_items(items)
    assert len(discoveries) == 1
    d = discoveries[0]
    assert d.category == "new_discovery"
    assert d.is_velocity_spike is True
    assert d.suggested_window == (70.0, 100.0)
    cand = d.to_candidate()
    assert cand["source_type"] == "creator_clip"
    assert cand["commercial_use"] is False


def test_ingestion_records_method_sha256_and_relative_path(sandbox):
    clip = sandbox / "data" / "raw" / "dropped_clip.mp4"
    clip.write_bytes(b"fake-video-bytes-for-hash")
    registry = IngestionRegistry()
    receipt = registry.ingest(
        {"id": "job1", "source_file": str(clip), "original_duration_seconds": 25.0},
        probe_duration=False,
    )
    assert receipt is not None
    assert receipt.source_file_relative == "data/raw/dropped_clip.mp4"
    assert receipt.source_acquisition_method == "local_drop"
    assert len(receipt.source_sha256) == 64
    assert receipt.original_duration_seconds == 25.0


# ---------------------------------------------------------------------------
# Decision 3 & 4: Audio Separation / Ducking Fallback, Free TTS, Bilingual Flip
# ---------------------------------------------------------------------------


class _FailingSeparator:
    def separate_vocals(self, media_path, output_dir):
        return SeparationResult(succeeded=False, detail="mock separation failure")


class _BleedSeparator:
    def separate_vocals(self, media_path, output_dir):
        p = output_dir / "vocals.wav"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"RIFF")
        return SeparationResult(succeeded=True, vocals_path=p, bleed_detected=True, detail="music bleed")


class _SuccessSeparator:
    def separate_vocals(self, media_path, output_dir):
        p = output_dir / "vocals.wav"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"RIFF")
        return SeparationResult(succeeded=True, vocals_path=p, bleed_detected=False, detail="clean vocals")


class _FakeTTS:
    def synthesize(self, text, output_path, voice=None):
        p = Path(output_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"ID3-mock-mp3")
        return TTSResult(audio_path=p, voice=resolve_narrator_voice(voice), text=text)


def test_audio_separation_success_vs_tts_fallback(sandbox):
    cut_vid = sandbox / "out" / "cut.mp4"
    cut_vid.parent.mkdir(parents=True, exist_ok=True)
    cut_vid.write_bytes(b"mp4")
    work_dir = sandbox / "out" / "j1"

    job = {
        "id": "j1",
        "has_licensed_music": True,
        "has_creator_speech": True,
        "topic_summary": "Hidden submarine in Vice Beach",
    }

    ok_res = resolve_audio_for_job(job, cut_vid, work_dir, separator=_SuccessSeparator(), tts_provider=_FakeTTS())
    assert ok_res.strategy == STRATEGY_SEPARATED_VOCALS
    assert ok_res.source_muted is False
    assert ok_res.expect_audio_stream is True

    fallback_res = resolve_audio_for_job(job, cut_vid, work_dir, separator=_BleedSeparator(), tts_provider=_FakeTTS())
    assert fallback_res.strategy == STRATEGY_TTS_ONLY
    assert fallback_res.source_muted is True
    assert fallback_res.expect_audio_stream is True
    assert any("fallback" in w.lower() for w in fallback_res.warnings)


def test_ducking_filter_chain_syntax():
    chain = build_ducking_filter_chain(ambient_windows=[(0.0, 2.0), (10.0, 14.0)])
    assert "sidechaincompress" in chain
    assert "between(t,0.00,2.00)+between(t,10.00,14.00)" in chain


def test_arabic_glossary_and_universal_safe_zone_ass(sandbox):
    glossary = load_glossary()
    ar = translate_to_arabic("Hidden easter egg in Vice Beach", glossary=glossary)
    assert "فايس بيتش" in ar
    ass_path = generate_arabic_ass_subtitles(
        [{"start": 0.0, "end": 3.0, "text": ar}],
        sandbox / "out" / "test.ass",
        bottom_margin_pct=22.0,
        right_margin_pct=15.0,
    )
    ass_text = ass_path.read_text(encoding="utf-8")
    assert "Noto Sans Arabic" in ass_text
    assert "\u200F" in ass_text
    assert ",162,442," in ass_text  # MarginR=162 (15% of 1080), MarginV=442 (>22% of 1920)


# ---------------------------------------------------------------------------
# Decision 6: Passthrough Fields & Hook Agent
# ---------------------------------------------------------------------------


def test_passthrough_fields_and_hook_agent(sandbox):
    for required_field in ("hook_text_en", "hook_text_ar", "context_line", "closing_line"):
        assert required_field in PASSTHROUGH_FIELDS

    cand = {
        "source_type": "new_discovery",  # wait, category
        "source_type": "creator_clip",
        "source_url": "https://youtube.com/watch?v=abc",
        "creator_name": "Explorer",
        "topic_summary": "Hidden bunker in Vice Beach",
        "category": "new_discovery",
        "sensitivity": "Green",
        "context_line": "Found near Vice Beach pier",
        "closing_line": "Follow for more finds",
    }
    enriched, pair = run_hook_agent(cand)
    assert enriched["hook_text_en"]
    assert enriched["hook_text_ar"]
    assert "فايس بيتش" in enriched["hook_text_ar"]
    assert pair.end_seconds <= 3.0

    job = job_from_candidate(enriched, source_file="data/raw/clip.mp4", job_id="job-hook-1")
    assert job["hook_text_en"] == enriched["hook_text_en"]
    assert job["hook_text_ar"] == enriched["hook_text_ar"]
    assert job["context_line"] == "Found near Vice Beach pier"
    assert job["closing_line"] == "Follow for more finds"


# ---------------------------------------------------------------------------
# Decision 7 & 8: SQLite Canonical Store, Lifecycle, Relative Paths, Dedup
# ---------------------------------------------------------------------------


def test_sqlite_lifecycle_relative_paths_and_dedup(sandbox):
    repo = SqliteCandidateRepository()
    abs_source = sandbox / "data" / "raw" / "clip_a.mp4"
    abs_source.write_bytes(b"123")

    cand = dict(SAMPLE_CANDIDATE)
    cand["source_file"] = str(abs_source)
    cand["source_url"] = "https://youtu.be/XYZ123?si=track&t=10"
    rec = triage_candidate(cand)
    assert rec["publish_clearance"] is False
    assert rec["canonical_source_url"] == "youtube.com/watch?v=XYZ123"
    assert rec["topic_key"]
    save_candidate_record(rec)

    cid = rec["candidate_id"]
    stored = repo.get_candidate(cid)
    assert stored is not None
    assert stored["source_file"] == "data/raw/clip_a.mp4"  # Stored strictly relative!
    assert stored["commercial_use"] is False
    assert stored["status"] == "permission_pending"
    assert len(stored["evidence"]) == 1

    # Duplicate detection via canonical URL across URL shorteners/params
    rec2 = triage_candidate(
        {
            **SAMPLE_CANDIDATE,
            "source_url": "https://www.youtube.com/shorts/XYZ123",
            "topic_summary": "Completely different title wording",
        }
    )
    assert len(rec2["possible_duplicates"]) >= 1
    assert "exact canonical source_url match" in rec2["possible_duplicates"][0]["overlap"]

    # Cannot skip directly from permission_pending to published
    with pytest.raises(LifecycleError):
        repo.transition_status(cid, "published")

    # Render outputs -> QA pass -> human approve -> publish -> takedown
    repo.record_render_outputs(
        cid,
        output_en=str(sandbox / "out" / cid / f"{cid}_en.mp4"),
        output_ar=str(sandbox / "out" / cid / f"{cid}_ar.mp4"),
        audio_strategy=STRATEGY_KEEP_ORIGINAL,
        qa_passed=True,
    )
    with pytest.raises(LifecycleError, match="human_approved=True"):
        repo.transition_status(cid, "approved")

    repo.record_permission(cid, human_approved=True, proof_uri=str(sandbox / "data" / "proof.png"))
    approved = repo.transition_status(cid, "approved", actor="operator")
    assert approved["publish_clearance"] is True
    assert approved["permission_proof_uri"] == "data/proof.png"
    assert approved["output_en"] == f"out/{cid}/{cid}_en.mp4"
    assert approved["output_ar"] == f"out/{cid}/{cid}_ar.mp4"

    repo.record_publication(cid, "youtube_shorts", "en", "https://youtube.com/shorts/pub1")
    after_pub = repo.get_candidate(cid)
    assert after_pub["status"] == "published"
    assert len(after_pub["publications"]) == 1

    # Patch staleness check
    stale_ids = repo.flag_outdated_guides("patch-1.02")
    assert cid in stale_ids

    # Takedown revokes clearance
    td = repo.record_takedown(cid, "Creator requested removal")
    assert td["status"] == "taken_down"
    assert td["publish_clearance"] is False

    csv_path = repo.export_sheet_csv(sandbox / "out" / "export.csv")
    assert csv_path.is_file()


# ---------------------------------------------------------------------------
# End-to-End Dual-Variant FFmpeg Integration Test (uses real sample video)
# ---------------------------------------------------------------------------


def test_end_to_end_dual_variant_ffmpeg_render(sandbox):
    sample_src = REPO_ROOT / "data" / "raw" / "test_lowres.mp4"
    if not sample_src.is_file():
        pytest.skip("Sample test_lowres.mp4 not present")

    dest_src = sandbox / "data" / "raw" / "test_lowres.mp4"
    shutil.copy2(sample_src, dest_src)

    job = normalise_job(
        {
            "id": "e2e_ar_flip",
            "source_type": "official_rockstar",
            "source_url": "https://www.rockstargames.com/newswire/example",
            "source_file": "data/raw/test_lowres.mp4",
            "topic_summary": "Vice Beach update inspection",
            "category": "patch_change",
            "sensitivity": "Green",
            "start_time": 0.0,
            "end_time": 4.0,
            "cutscene_seconds": 0.0,
            "language_spoken": "ar",
            "has_creator_speech": True,
            "licensed_music_audible": False,
            "hook_text_en": "PATCH UPDATE IN VICE BEACH",
            "hook_text_ar": "تحديث جديد في فايس بيتش",
            "transcript_segments": [
                {"start": 0.2, "end": 3.5, "text": "تحديث جديد في فايس بيتش"}
            ],
        }
    )

    result = render_job(job)
    assert result.status == STATUS_SUCCESS, f"Render failed: {result.error}; qa_en={result.qa_en}; qa_ar={result.qa_ar}"
    assert result.output_en_path == "out/e2e_ar_flip/e2e_ar_flip_en.mp4"
    assert result.output_ar_path == "out/e2e_ar_flip/e2e_ar_flip_ar.mp4"
    assert (sandbox / result.output_en_path).is_file()
    assert (sandbox / result.output_ar_path).is_file()
    assert result.qa_en.passed and result.qa_ar.passed
    assert "beeecherbeecher@gmail.com" in result.captions["en"]
