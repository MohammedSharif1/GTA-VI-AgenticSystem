# Rights Rules & Source Governance

These rules apply deterministically to every candidate and short processed by **The Find Feed**.

## Source Types & Permission Model

1. **`operator_original`**: Operator's own captured gameplay/tips. Bypasses creator permission checks and creator attribution overlays.
2. **`official_rockstar`**: Official Rockstar material (Newswire, trailers, patch notes) used under published policy. Bypasses creator permission checks and applies `Source: Rockstar Games` attribution.
3. **`creator_clip`**: Third-party creator clips. Requires `human_approved: true` before **public publishing** (`publish_clearance = True`), **but never blocks editing, voiceover, subtitle generation, rendering, or QA** while permission is pending. Optional `permission_proof_uri` may be attached; missing proof emits a warning and keeps `publish_clearance = False`.

## Non-Commercial & Take-Two Governance

- **Commercial use (`commercial_use`):** Hard-locked to `false` across default job templates, gates, and platform metadata until explicit legal clearance is recorded.
- **Take-Two outreach (`take2_outreach_required`):** Set to `false` (`parked_operating_under_published_policy`). Emailing Take-Two is not an active blocker.

## Guardrails (R1–R10)

- **R1. Public sources only:** Skip any creator whose channel or profile states no re-uploads or clipping, or who is listed in `config/do_not_post.csv`.
- **R2. Use the moment, not the video:** Excerpt at most 40 seconds of source footage and never a full video.
- **R3. Add original value:** Every short includes an opening hook banner (1–3s) in EN & AR (`hook_text_en`, `hook_text_ar`), context, labels, or closing line per `config/series_templates.yaml`.
- **R4. Credit and removal contact:** Display source credit (for `creator_clip` / `official_rockstar`) inside the universal safe zone and dynamically inject `REMOVAL_CONTACT_EMAIL` into captions. Never imply permission or endorsement when `human_approved` is false.
- **R5. Permission before posting:** Secure creator approval (`human_approved: true`) before publishing `creator_clip` externally. Rendering may proceed while pending.
- **R6. 24-hour takedown:** On any creator objection via `REMOVAL_CONTACT_EMAIL` or DM, remove across all platforms within 24 hours and add all handles to `config/do_not_post.csv`.
- **R7. Hard stop rule:** Any copyright strike, Content ID match, or notice from Take-Two/Rockstar pauses all posting pending full review.
- **R8. No misleading edits:** Never alter creator intent. Every factual claim requires structured evidence (`evidence: [{id, url, note, game_version}]`).
- **R9. Hard-blocked content:** Strictly adhere to `config/blocked_content.yaml` (cutscenes ≤ 20%, no leaks, no cheats/mods/exploits, no Red sensitivity).
- **R10. Licensed music & speech preservation:** Retain creator speech as subtitles (never overwrite with AI narration). When creator speech overlaps licensed radio/music, attempt local stem separation (`demucs`/`htdemucs`); if separation fails or bleeds, mute contaminated audio and fall back to free `edge-tts` English narration with FFmpeg ducking over safe ambient moments.
