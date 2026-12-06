# Attribution & Credit Standards

Templates below use `{removal_contact_email}`, which is dynamically injected at runtime from `REMOVAL_CONTACT_EMAIL` (`.env`) or `governance.removal_contact_email` in `config/platform_rules.yaml` via `src/credit.py` (`format_caption_credit()` / `render_attribution_markdown()`). Never hardcode static placeholder emails.

## 1. On-Screen Overlay by Source Type

- **`operator_original`:** Bypasses third-party creator attribution overlays (`None`).
- **`official_rockstar`:** Always displays `Source: Rockstar Games` for the full duration inside the universal safe zone.
- **`creator_clip`:** Displays `Source: [Creator Name]` (with `@handle` when distinct) for the full duration inside the universal safe zone (`top_margin_pct: 15`, `bottom_margin_pct: 22`, `right_margin_pct: 15`).

## 2. Dynamic Caption Templates

### English (`_en.mp4`)
```text
Clip from {creator_label} — {source_url}. Credit to the creator.
Game: Grand Theft Auto VI by Rockstar Games.
Want a clip removed? Contact {removal_contact_email}.
```

### Arabic (`_ar.mp4` — Modern Standard Arabic)
```text
المقطع من {creator_label} — {source_url}. الفضل لصاحب المقطع.
اللعبة: Grand Theft Auto VI من Rockstar Games.
لطلب إزالة المقطع تواصل معنا: {removal_contact_email}.
```

*(For `official_rockstar`, `{creator_label}` resolves to `Rockstar Games`. For `operator_original`, only the game identification and removal contact line are included if needed.)*

## 3. Pinned Comments & Takedown SLA
- Where supported (YouTube Shorts, TikTok), pin a comment repeating the source link and creator credit.
- Removal SLA: **24 hours** across all platforms upon request sent to `{removal_contact_email}`.
