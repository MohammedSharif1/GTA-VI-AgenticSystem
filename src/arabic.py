"""Modern Standard Arabic localization, glossary lookup, and RTL ASS styling.

Designed for $0 / local or free-tier execution:
- Uses ``config/glossary_ar.yaml`` for consistent GTA VI terminology.
- Uses an optional local LLM (e.g. Ollama) or deterministic glossary substitution
  when offline / without external API keys.
- Formats ASS subtitles with ``Noto Sans Arabic`` and right-to-left shaping
  markers inside the universal safe zone (top 15%, bottom 22%, right 15%).
"""

import json
import os
import re
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Protocol

import yaml

from src.paths import config_path
from src.subtitles import format_ass_ts, wrap_caption_lines

GLOSSARY_FILE = "glossary_ar.yaml"
DEFAULT_ARABIC_FONT = "Noto Sans Arabic"
RLM = "\u200F"


class Translator(Protocol):
    """Pluggable translation interface."""

    def translate_en_to_ar(self, text: str, glossary: dict[str, Any]) -> str: ...
    def translate_ar_to_en(self, text: str, glossary: dict[str, Any]) -> str: ...


def load_glossary(glossary_path: Path | str | None = None) -> dict[str, Any]:
    """Load ``config/glossary_ar.yaml`` via repository-anchored paths."""
    path = Path(glossary_path) if glossary_path is not None else config_path(GLOSSARY_FILE)
    if not path.exists():
        return {}
    with open(path, "r", encoding="utf-8") as handle:
        return yaml.safe_load(handle) or {}


def _flat_glossary_pairs(glossary: dict[str, Any]) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    for section, mapping in glossary.items():
        if section == "game_title" and isinstance(mapping, dict):
            en = mapping.get("en")
            ar = mapping.get("ar")
            if en and ar:
                pairs.append((str(en), str(ar)))
        elif isinstance(mapping, dict):
            for en_term, ar_term in mapping.items():
                pairs.append((str(en_term), str(ar_term)))
    # Replace longest phrases first so partial words don't clobber multi-word names
    pairs.sort(key=lambda pair: len(pair[0]), reverse=True)
    return pairs


def apply_glossary_en_to_ar(text: str, glossary: dict[str, Any]) -> str:
    """Apply deterministic glossary replacements from English into Arabic."""
    result = str(text or "")
    for en_term, ar_term in _flat_glossary_pairs(glossary):
        pattern = re.compile(rf"\b{re.escape(en_term)}\b", flags=re.IGNORECASE)
        result = pattern.sub(ar_term, result)
    return result


def apply_glossary_ar_to_en(text: str, glossary: dict[str, Any]) -> str:
    """Reverse glossary replacement from Arabic terms back to canonical English."""
    result = str(text or "")
    for en_term, ar_term in _flat_glossary_pairs(glossary):
        if ar_term and ar_term in result:
            result = result.replace(ar_term, en_term)
    return result


class OllamaTranslator:
    """Free local LLM translator using Ollama if running, with glossary fallback."""

    def __init__(self, host: str | None = None, model: str | None = None) -> None:
        self.host = (host or os.getenv("OLLAMA_HOST") or "").strip()
        self.model = (model or os.getenv("OLLAMA_MODEL") or "llama3.1").strip()

    def _query_ollama(self, prompt: str) -> str | None:
        if not self.host:
            return None
        url = f"{self.host.rstrip('/')}/api/generate"
        payload = json.dumps({"model": self.model, "prompt": prompt, "stream": False}).encode("utf-8")
        req = urllib.request.Request(
            url, data=payload, headers={"Content-Type": "application/json"}, method="POST"
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                return str(data.get("response") or "").strip() or None
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError):
            return None

    def translate_en_to_ar(self, text: str, glossary: dict[str, Any]) -> str:
        glossary_yaml = yaml.dump(glossary, allow_unicode=True)
        llm_out = self._query_ollama(
            "Translate the following GTA VI text to natural Modern Standard Arabic. "
            f"Use this glossary strictly:\n{glossary_yaml}\nText: {text}\n"
            "Output ONLY the Arabic translation."
        )
        return llm_out if llm_out else apply_glossary_en_to_ar(text, glossary)

    def translate_ar_to_en(self, text: str, glossary: dict[str, Any]) -> str:
        glossary_yaml = yaml.dump(glossary, allow_unicode=True)
        llm_out = self._query_ollama(
            "Translate the following Arabic GTA VI text to concise natural English. "
            f"Use this glossary strictly:\n{glossary_yaml}\nText: {text}\n"
            "Output ONLY the English translation."
        )
        return llm_out if llm_out else apply_glossary_ar_to_en(text, glossary)


def translate_to_arabic(
    text: str,
    glossary: dict[str, Any] | None = None,
    translator: Translator | None = None,
) -> str:
    """Translate text into Modern Standard Arabic using ``glossary_ar.yaml``."""
    active_glossary = glossary if glossary is not None else load_glossary()
    active_translator = translator or OllamaTranslator()
    return active_translator.translate_en_to_ar(text, active_glossary)


def translate_to_english(
    text: str,
    glossary: dict[str, Any] | None = None,
    translator: Translator | None = None,
) -> str:
    """Translate Arabic source text into English (used when ``language_spoken == 'ar'``)."""
    active_glossary = glossary if glossary is not None else load_glossary()
    active_translator = translator or OllamaTranslator()
    return active_translator.translate_ar_to_en(text, active_glossary)


def shape_rtl_text(text: str) -> str:
    """Prefix lines with RTL directional mark so punctuation and Latin words stay aligned."""
    cleaned = " ".join((text or "").split())
    if not cleaned:
        return ""
    wrapped = wrap_caption_lines(cleaned, max_chars=35, max_lines=2)
    parts = wrapped.split(r"\N")
    return r"\N".join(f"{RLM}{part}" for part in parts if part)


def generate_arabic_ass_subtitles(
    segments: list[dict[str, Any]],
    output_path: str | Path,
    font_name: str = DEFAULT_ARABIC_FONT,
    width: int = 1080,
    height: int = 1920,
    bottom_margin_pct: float = 22.0,
    right_margin_pct: float = 15.0,
) -> Path:
    """Generate ASS subtitle file formatted for RTL Arabic via FFmpeg ``libass``.

    Enforces universal safe-zone margins (bottom >= 22%, right >= 15%).
    """
    out_p = Path(output_path)
    out_p.parent.mkdir(parents=True, exist_ok=True)
    margin_v = int(round(height * (bottom_margin_pct / 100.0))) + 20
    margin_r = int(round(width * (right_margin_pct / 100.0)))
    margin_l = 48

    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {width}
PlayResY: {height}
WrapStyle: 2

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: ArabicDefault,{font_name},50,&H00FFFFFF,&H000000FF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,3,2,2,{margin_l},{margin_r},{margin_v},178

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    events = []
    for seg in segments:
        start = format_ass_ts(float(seg["start"]))
        end = format_ass_ts(float(seg["end"]))
        shaped = shape_rtl_text(str(seg.get("text") or ""))
        if shaped:
            events.append(f"Dialogue: 0,{start},{end},ArabicDefault,,0,0,0,,{shaped}")

    out_p.write_text(header + "\n".join(events) + "\n", encoding="utf-8")
    return out_p
