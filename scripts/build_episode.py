#!/usr/bin/env python3
"""
Builds one podcast episode from a language-tagged script, and updates feed.xml.

EDITIONS: env EDITION (default "en") selects which podcast to build. "en" uses
episode/script.txt -> docs/; any other id uses episode/<id>/script.txt ->
docs/<id>/ (own feed.xml, episodes/, transcripts/). Optional
editions/<id>/profile.json may set title, description, language, author, cover
and voice_map overrides.

INPUT FORMAT (episode/script.txt):
  Each paragraph starts with a language tag, [EN], [ES], or [SV], followed by
  one or more lines of text in that language. The tag may sit alone on its
  own line or share the line with the start of the paragraph text. Example:

    [EN]
    Good morning. Here are today's top stories.

    [ES] Los mercados bursátiles cerraron con fuertes ganancias hoy.

    [SV]
    Vädret idag väntas vara soligt över hela landet.

  An optional section marker on its own line, one of
  [SECTION news], [SECTION connecting_dots], [SECTION hypothesis_watch],
  [SECTION intro], switches the background bed for the paragraphs that follow.
  Markers are never spoken and are stripped from the archived transcript. When
  absent, sections are detected heuristically from the spoken heading lines
  ("Top Stories.", "Connecting the Dots.", "Hypothesis Watch.", ...).

Requires env vars:
  GOOGLE_APPLICATION_CREDENTIALS - path to a Google service account JSON key
  PODCAST_BASE_URL - e.g. https://username.github.io/reponame
  PODCAST_TITLE - e.g. "My Daily News Brief"
  PODCAST_AUTHOR - e.g. "Jane Doe" (optional, defaults to "Patricio Sobrado")
  PODCAST_EMAIL - owner contact email (optional, defaults to
    "patricio.sobrado@gmail.com"); shown to podcast platforms, not published
    in the feed's visible fields

Outputs:
  docs/episodes/<date>.mp3
  docs/transcripts/<date>.txt  (raw script, linked from the feed as a transcript)
  docs/feed.xml  (updated, newest episode first; also carries cover art,
    author, and owner-email tags pointing at docs/cover.jpg)
"""

import calendar
import json
import os
import re
import sys
import time
import unicodedata
import urllib.parse
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from google.cloud import texttospeech
from pydub import AudioSegment
from feedgen.feed import FeedGenerator
from feedgen.ext.base import BaseExtension, BaseEntryExtension
from feedgen.util import xml_elem
import feedparser

from spoken_numbers import spell_numbers

try:
    import numpy as np
    import pyloudnorm as pyln
except ImportError:  # loudness normalization is an optional layer, like the assets
    np = None
    pyln = None

REPO_ROOT = Path(__file__).resolve().parent.parent

# Editions: one pipeline, N independent podcasts. The default edition ("en")
# keeps the original flat layout (episode/script.txt -> docs/feed.xml) so the
# existing feed URL never moves; every other edition lives in its own subfolder
# (episode/<id>/script.txt -> docs/<id>/feed.xml). Per-edition settings come
# from editions/<id>/profile.json (optional), see _load_profile.
DEFAULT_EDITION = "en"
EDITION = (os.environ.get("EDITION") or DEFAULT_EDITION).strip().lower()
if not re.fullmatch(r"[a-z0-9-]{1,16}", EDITION):
    sys.exit(f"Invalid EDITION {EDITION!r}: use lowercase letters, digits, '-'.")


def _load_profile(edition: str) -> dict:
    path = REPO_ROOT / "editions" / edition / "profile.json"
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


PROFILE = _load_profile(EDITION)

DOCS_DIR = REPO_ROOT / "docs"
if EDITION == DEFAULT_EDITION:
    SCRIPT_PATH = REPO_ROOT / "episode" / "script.txt"
    EDITION_DIR = DOCS_DIR
    EDITION_URL_PREFIX = ""
else:
    SCRIPT_PATH = REPO_ROOT / "episode" / EDITION / "script.txt"
    EDITION_DIR = DOCS_DIR / EDITION
    EDITION_URL_PREFIX = f"/{EDITION}"
EPISODES_DIR = EDITION_DIR / "episodes"
TRANSCRIPTS_DIR = EDITION_DIR / "transcripts"
FEED_PATH = EDITION_DIR / "feed.xml"

# Podcasting 2.0 <podcast:transcript> tag (https://podcastindex.org/namespace/1.0).
# feedgen's own "podcast" extension only covers the older iTunes tags, so this
# adds just enough of the newer namespace for one element.
PODCAST_NS = "https://podcastindex.org/namespace/1.0"
EPISODE_DATE_RE = re.compile(r"/episodes/(\d{4}-\d{2}-\d{2})\.mp3$")

# Audio hosting. GitHub Pages caps the published site at 1 GB, so MP3s live in
# a public Google Cloud Storage bucket; Pages keeps only feeds + transcripts.
# Object keys mirror the old Pages paths (episodes/<date>.mp3,
# es/episodes/<date>.mp3) so EPISODE_DATE_RE still matches. An episode's
# <guid> keeps its original Pages-style URL — only the enclosure moves — so
# podcast apps see the same episodes, not duplicates. Unset AUDIO_BUCKET
# (local / MOCK_TTS runs) → no upload, enclosure falls back to Pages.
AUDIO_BUCKET = os.environ.get("AUDIO_BUCKET", "").strip()
AUDIO_BASE_URL = (
    os.environ.get("AUDIO_BASE_URL", "").strip().rstrip("/")
    or (f"https://storage.googleapis.com/{AUDIO_BUCKET}" if AUDIO_BUCKET else "")
)


class TranscriptExtension(BaseExtension):
    def extend_ns(self):
        return {"podcast": PODCAST_NS}


class TranscriptEntryExtension(BaseEntryExtension):
    def __init__(self):
        self.__url = None
        self.__mime_type = "text/plain"

    def transcript(self, url=None, mime_type=None):
        if url is not None:
            self.__url = url
        if mime_type is not None:
            self.__mime_type = mime_type
        return self.__url

    def extend_rss(self, entry):
        if self.__url:
            tag = xml_elem("{%s}transcript" % PODCAST_NS, entry)
            tag.attrib["url"] = self.__url
            tag.attrib["type"] = self.__mime_type
        return entry

# Map tags to Google Cloud TTS language codes + voice names.
# Standard voices are used by default to maximize free-tier headroom.
# Swap in WaveNet/Neural2 voice names later if you want higher quality
# and don't mind smaller monthly free allowance.
VOICE_MAP = {
    "EN": {"language_code": "en-US", "name": "en-US-Chirp3-HD-Algenib"},
    "ES": {"language_code": "es-US", "name": "es-US-Chirp3-HD-Algenib"},
    "SV": {"language_code": "sv-SE", "name": "sv-SE-Chirp3-HD-Algenib"},
}
# An edition profile may override the voice for any tag ("voice_map" key).
for _tag, _voice in PROFILE.get("voice_map", {}).items():
    VOICE_MAP[_tag] = {**VOICE_MAP.get(_tag, {}), **_voice}

TAG_RE = re.compile(r"^\[(EN|ES|SV)\]\s*(.*)$")

# ---------------------------------------------------------------------------
# Audio production: opening jingle, per-section background beds, section
# stingers and inter-item plings. Every asset below is optional; a missing
# file just disables that one layer (see build_audio).
# ---------------------------------------------------------------------------
ASSETS_DIR = REPO_ROOT / "assets" / "audio"
INTRO_JINGLE = ASSETS_DIR / "intro_jingle.mp3"
SECTION_STINGER = ASSETS_DIR / "section_stinger.mp3"
ITEM_PLING = ASSETS_DIR / "item_pling.mp3"
BED_FILES = {
    "intro": ASSETS_DIR / "bed_intro.mp3",
    "news": ASSETS_DIR / "bed_news.mp3",
    "connecting_dots": ASSETS_DIR / "bed_connecting_dots.mp3",
    "hypothesis_watch": ASSETS_DIR / "bed_hypothesis_watch.mp3",
}

BED_GAIN_DB = -28          # looping bed level relative to the voice
STINGER_GAIN_DB = -4        # trim the section stinger without re-rendering it
PLING_GAIN_DB = -6          # trim the item pling without re-rendering it
BED_FADE_MS = 800          # fade in/out at each bed span boundary
BED_LOOP_CROSSFADE_MS = 200  # seam crossfade when tiling a short loop
INTRO_JINGLE_LEAD_MS = 4000   # jingle plays solo before the first words
INTRO_JINGLE_DUCK_MS = 2500   # jingle fades down into the bed under first words
STINGER_GAP_MS = 350         # silence after a section stinger, before speech
PLING_GAP_MS = 250           # silence after an item pling, before speech
SEGMENT_PAUSE_MS = 500       # pause between spoken paragraphs
OUTRO_PRE_PAUSE_MS = 1200     # breath between the last section and the sign-off
OUTRO_JINGLE_OVERLAP_MS = 2500  # jingle swells in under the last words of the sign-off
OUTRO_JINGLE_TAIL_MS = 6000   # jingle keeps playing after the voice, then fades out
OUTRO_JINGLE_FADE_MS = 5000   # length of the closing fade-out (ends the episode)
OUTRO_JINGLE_GAIN_DB = -8     # outro jingle level relative to its normalized level

# Spoken sign-off, appended by the build (not the agent) so it is identical every
# day and always credits how the episode was made. An edition profile may
# override it with an "outro" string; its tag comes from prompt.lang_tag.
OUTRO_TEXT = {
    "EN": "That's all for today's brief. This episode was put together by an "
          "automated pipeline created by Patricio Sobrado, which uses Claude, "
          "an AI, to research and write the news from public sources, and a "
          "synthetic voice to read it aloud. It can make mistakes, so check the "
          "sources before relying on anything you heard. Thanks for listening, "
          "and see you tomorrow.",
    "ES": "Eso es todo por hoy. Este episodio fue elaborado por un sistema "
          "automatizado creado por Patricio Sobrado, que usa a Claude, una "
          "inteligencia artificial, para investigar y redactar las noticias a "
          "partir de fuentes públicas, y una voz sintética para leerlas. Puede "
          "cometer errores, así que contrasta las fuentes antes de fiarte de lo "
          "que escuchaste. Gracias por escuchar, y hasta mañana.",
    "SV": "Det var allt för i dag. Det här avsnittet har tagits fram av ett "
          "automatiserat system skapat av Patricio Sobrado, som använder Claude, "
          "en AI, för att undersöka och skriva nyheterna från offentliga källor, "
          "och en syntetisk röst för att läsa upp dem. Den kan ha fel, så "
          "kontrollera källorna innan du förlitar dig på något. Tack för att du "
          "lyssnade, vi hörs i morgon.",
}

# Loudness normalization (ITU-R BS.1770 integrated loudness, via pyloudnorm).
# Two layers: every spoken segment is leveled to VOICE_TARGET_LUFS before the
# mix, so the EN/ES/SV voices enter equally loud regardless of how hot each
# language's TTS renders; the finished episode is then brought to
# MASTER_TARGET_LUFS and pulled back below MASTER_PEAK_DBFS if a transient
# still pokes above the ceiling. All of this no-ops if pyloudnorm is missing
# or the audio is too short/quiet to measure.
VOICE_TARGET_LUFS = -20.0    # per-segment speech level, pre-mix
MASTER_TARGET_LUFS = -16.0   # finished-episode level (Apple Podcasts target)
MASTER_PEAK_DBFS = -1.0      # peak ceiling applied after the master pass
LOUDNORM_MIN_MS = 400        # BS.1770 needs at least one 400 ms block

# Static assets are leveled on load too - a file dropped into assets/audio/ is
# not trusted to already sit at the right level. jingle / beds / stinger are
# brought to ASSET_TARGET_LUFS; this is the bed's *standalone* level, BED_GAIN_DB
# is still applied on top to push it under the voice. The pling is a sub-second
# one-shot with too little audio for BS.1770 gating, so it's peak-normalized
# instead. If pyloudnorm is missing the jingle/beds/stinger fall back to the
# same peak target.
ASSET_TARGET_LUFS = -16.0        # ~4 LU above the -20 LUFS voice
ASSET_PEAK_FALLBACK_DBFS = -2.0  # jingle/beds/stinger when LUFS can't be measured
PLING_TARGET_PEAK_DBFS = -8.0    # mid of the -6..-10 dBFS guide in the assets README

OUTPUT_FRAME_RATE = 44100
# Spoken-word standard: mono 64 kbps is half the size of 128 kbps stereo with
# no audible loss for voice (the music beds just lose their stereo width).
OUTPUT_CHANNELS = 1
OUTPUT_BITRATE = "64k"

# Explicit section marker, e.g. a line reading "[SECTION connecting_dots]".
SECTION_RE = re.compile(r"^\[SECTION\s+([a-z_]+)\]\s*$", re.I)
SECTION_LINE_RE = re.compile(r"(?m)^\[SECTION\s+\S+\]\s*\n?")
SECTIONS = ("intro", "news", "connecting_dots", "hypothesis_watch")

# Explicit item marker: a line reading "[ITEM]" right before a story's headline.
# The inter-item pling plays only at item starts.
ITEM_RE = re.compile(r"^\[ITEM\]\s*$", re.I)
ITEM_LINE_RE = re.compile(r"(?m)^\[ITEM\]\s*\n?")

# Fallback when a script has no [ITEM] markers: a story ends at its sources line.
SOURCES_LINE_RE = re.compile(r"^(sources?|fuentes?|k[aä]llor|quellen)\s*:", re.I)

# Safety net: a voice-over must never read a URL out loud.
URL_RE = re.compile(r"https?://\S+")

# Gmail's plain-text part sometimes autolinks dotted words ("ASP.NET",
# "Node.js") into a redirect: https://www.google.com/url?q=http://ASP.NET&sa=...
# URL_RE would then cut the word out of the sentence entirely.
GMAIL_REDIRECT_RE = re.compile(r"https?://www\.google\.[a-z.]+/url\?q=([^&\s]+)[^\s]*", re.I)
BARE_AUTOLINK_RE = re.compile(r"^https?://([^/?#\s]+)/?$", re.I)


def unwrap_gmail_links(text):
    """Turn Gmail redirect wrappers back into the text the agent wrote.

    A redirect around a bare host (Gmail's autolink of a word) becomes just that
    word; a redirect around a real URL becomes the URL, which URL_RE strips later.
    """
    def repl(m):
        target = urllib.parse.unquote(m.group(1))
        bare = BARE_AUTOLINK_RE.match(target)
        return bare.group(1) if bare else target

    return GMAIL_REDIRECT_RE.sub(repl, text)

# Heuristic fallback: normalized spoken heading -> section id. Used only when
# the script carries no explicit [SECTION ...] markers for that boundary.
HEADING_SECTIONS = {
    "top stories": "news",
    "spain and latin america": "news",
    "espana y america latina": "news",
    "us and international": "news",
    "tech and niche": "news",
    "sverige": "news",
    "sweden": "news",
    "connecting the dots": "connecting_dots",
    "hypothesis watch": "hypothesis_watch",
}

# Spoken sub-dividers inside the news block. They keep the news bed but should
# not get an inter-item pling in front of them.
NEWS_SUBHEADINGS = {h for h, s in HEADING_SECTIONS.items() if s == "news"}


@dataclass
class Segment:
    lang: str
    text: str
    section: str = "intro"
    is_section_start: bool = False
    is_item_start: bool = False


def _normalize_heading(text: str) -> str:
    """Lowercase, strip accents, drop trailing period, collapse whitespace."""
    stripped = "".join(
        c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c)
    )
    return re.sub(r"\s+", " ", stripped.strip().rstrip(".").lower())


def parse_segments(text: str):
    """Split the tagged script into a list of Segment objects.

    Accepts the language tag either alone on its own line, with the paragraph
    text following on subsequent lines, or with the paragraph text starting
    right after the tag on the same line:

        [EN]
        Good morning.

        [EN] Good morning.

    An optional "[SECTION <id>]" line on its own switches the section (and
    background bed) for the paragraphs that follow. When no marker precedes a
    section, the section is inferred from the spoken heading line via
    HEADING_SECTIONS.
    """
    lines = text.splitlines()
    segments: list[Segment] = []
    current_lang = None
    current_lines: list[str] = []
    current_section = "intro"
    pending_section_start = False
    pending_item_start = False
    saw_item_marker = False

    def flush():
        nonlocal pending_section_start, pending_item_start, current_section, current_lines
        if not (current_lang and current_lines):
            return
        body = "\n".join(current_lines).strip()
        current_lines = []  # consumed - don't re-emit on the next flush()
        if not body:
            return
        section = current_section
        is_start = pending_section_start
        heading = HEADING_SECTIONS.get(_normalize_heading(body))
        if heading and heading != section:
            section = heading
            is_start = True
        segments.append(
            Segment(current_lang, body, section, is_start, pending_item_start)
        )
        # keep the heuristic-derived section for following paragraphs
        current_section = section
        pending_section_start = False
        pending_item_start = False

    for line in lines:
        stripped = line.strip()
        sec_m = SECTION_RE.match(stripped)
        if sec_m:
            flush()
            sec = sec_m.group(1).lower()
            if sec in SECTIONS:
                current_section = sec
                pending_section_start = True
            else:
                print(
                    f"[audio] unknown [SECTION {sec}] marker, ignoring", file=sys.stderr
                )
            continue

        if ITEM_RE.match(stripped):
            flush()
            pending_item_start = True
            saw_item_marker = True
            continue

        m = TAG_RE.match(stripped)
        if m:
            flush()
            current_lang = m.group(1)
            current_lines = [m.group(2)] if m.group(2) else []
        else:
            current_lines.append(line)
    flush()

    if not segments:
        raise ValueError(
            "No tagged segments found. Make sure script.txt uses [EN]/[ES]/[SV] "
            "tags on their own line before each paragraph."
        )
    if not saw_item_marker:
        _infer_item_starts(segments)
    return _strip_urls(segments)


def _is_news_subheading(seg: Segment) -> bool:
    return seg.section == "news" and _normalize_heading(seg.text) in NEWS_SUBHEADINGS


def _infer_item_starts(segments) -> None:
    """Fallback for scripts without [ITEM] markers: a news item starts at the
    first paragraph after a section start, a subheading or a sources line."""
    closed = True
    for seg in segments:
        if seg.section != "news" or seg.is_section_start or _is_news_subheading(seg):
            closed = True
            continue
        if closed:
            seg.is_item_start = True
            closed = False
        if SOURCES_LINE_RE.match(seg.text.strip()):
            closed = True


def _strip_urls(segments):
    """Cut URLs out of the spoken text; drop a sources line left with no names."""
    out = []
    for seg in segments:
        if URL_RE.search(seg.text):
            print("[audio] stripped URL from script paragraph", file=sys.stderr)
            seg.text = re.sub(r"\s+([.,;])", r"\1", URL_RE.sub("", seg.text)).strip()
            leftover = SOURCES_LINE_RE.sub("", seg.text).strip(" .,;:")
            if not leftover:
                continue
        out.append(seg)
    return out


def _silence(ms: int) -> AudioSegment:
    """Silence at the module's output format, so nothing depends on pydub's
    default 11025 Hz mono when other layers are absent."""
    return AudioSegment.silent(
        duration=max(0, ms), frame_rate=OUTPUT_FRAME_RATE
    ).set_channels(OUTPUT_CHANNELS)


def _measure_lufs(seg: AudioSegment):
    """Integrated loudness (LUFS, ITU-R BS.1770) of seg, or None when it can't be
    measured: pyloudnorm not installed, segment shorter than one gating block, or
    silent/near-silent (loudness -inf)."""
    if pyln is None or len(seg) < LOUDNORM_MIN_MS:
        return None
    samples = np.array(seg.get_array_of_samples(), dtype=np.float64)
    if seg.channels > 1:
        samples = samples.reshape((-1, seg.channels))
    samples /= 1 << (8 * seg.sample_width - 1)  # integer PCM -> [-1.0, 1.0)
    loudness = pyln.Meter(seg.frame_rate).integrated_loudness(samples)
    return float(loudness) if np.isfinite(loudness) else None


def _normalize_loudness(seg: AudioSegment, target_lufs: float) -> AudioSegment:
    """Gain-shift seg so its integrated loudness sits at target_lufs. No-op when
    the loudness can't be measured (see _measure_lufs)."""
    loudness = _measure_lufs(seg)
    if loudness is None:
        return seg
    return seg.apply_gain(target_lufs - loudness)


def _normalize_peak(seg: AudioSegment, target_dbfs: float) -> AudioSegment:
    """Gain-shift seg so its peak sits at target_dbfs. For one-shots too short
    for BS.1770 loudness gating, and as the fallback when pyloudnorm is absent."""
    if seg.max_dBFS == float("-inf"):
        return seg
    return seg.apply_gain(target_dbfs - seg.max_dBFS)


def _load_asset(path: Path, *, target_lufs=None, peak_dbfs=None):
    """Load an optional audio asset, or return None (with a note) if missing.

    A dropped-in file is not trusted to already sit at the right level: when
    target_lufs is given the asset is leveled to it (integrated loudness), and
    when it can't be measured - or only peak_dbfs is given - the asset is
    peak-normalized to peak_dbfs instead."""
    if not path.exists():
        print(f"[audio] optional asset missing, skipping: {path}", file=sys.stderr)
        return None
    seg = AudioSegment.from_file(path)
    seg = seg.set_frame_rate(OUTPUT_FRAME_RATE).set_channels(OUTPUT_CHANNELS)
    if target_lufs is not None and _measure_lufs(seg) is not None:
        return _normalize_loudness(seg, target_lufs)
    if peak_dbfs is not None:
        return _normalize_peak(seg, peak_dbfs)
    return seg


def _loop_to_length(seg, length_ms: int) -> AudioSegment:
    """Tile a short loop to cover length_ms, joining repeats with a short seam
    crossfade so a slightly imperfect loop trim doesn't tick, then fade the
    span in and out at its boundaries."""
    if seg is None or length_ms <= 0:
        return _silence(length_ms)
    xfade = min(BED_LOOP_CROSSFADE_MS, len(seg) // 4)
    out = seg
    while len(out) < length_ms:
        out = out.append(seg, crossfade=xfade)
    edge = min(BED_FADE_MS, length_ms // 2)
    return out[:length_ms].fade_in(edge).fade_out(edge)


# Google TTS enforces per-minute request/character quotas per voice family, and
# this script makes one call per paragraph back to back, so a long script can
# trip a 429 mid-episode. Quota errors are transient: wait for the window to
# reset and retry the same paragraph instead of losing the whole episode.
TTS_RETRY_DELAYS_S = (10, 20, 40, 60, 60, 60, 60, 60)  # ~6 min total per paragraph
try:
    from google.api_core import exceptions as _gax
    _TTS_TRANSIENT_ERRORS = (_gax.ResourceExhausted, _gax.ServiceUnavailable)
except ImportError:  # stubbed/offline environments
    _TTS_TRANSIENT_ERRORS = ()


def _synthesize_with_retry(client, synthesis_input, voice, audio_config, label=""):
    for attempt, delay in enumerate((*TTS_RETRY_DELAYS_S, None), start=1):
        try:
            return client.synthesize_speech(
                input=synthesis_input, voice=voice, audio_config=audio_config
            )
        except _TTS_TRANSIENT_ERRORS as exc:
            if delay is None:
                raise
            print(
                f"TTS {type(exc).__name__} on attempt {attempt} ({label}); "
                f"retrying in {delay}s",
                file=sys.stderr, flush=True,
            )
            time.sleep(delay)


def synthesize_segment(client, lang: str, text: str) -> AudioSegment:
    if os.environ.get("MOCK_TTS"):
        # Offline mix testing: stand-in speech, roughly length-proportional.
        return _silence(max(1200, len(text) * 55))
    voice_cfg = VOICE_MAP[lang]
    synthesis_input = texttospeech.SynthesisInput(text=spell_numbers(text, lang))
    voice = texttospeech.VoiceSelectionParams(
        language_code=voice_cfg["language_code"], name=voice_cfg["name"]
    )
    audio_config = texttospeech.AudioConfig(
        audio_encoding=texttospeech.AudioEncoding.MP3
    )
    response = _synthesize_with_retry(
        client, synthesis_input, voice, audio_config, label=f"{lang} {len(text)} chars"
    )
    tmp_path = REPO_ROOT / f"_tmp_{lang}_{abs(hash(text)) % 100000}.mp3"
    tmp_path.write_bytes(response.audio_content)
    audio = AudioSegment.from_mp3(tmp_path)
    tmp_path.unlink()
    return audio


def build_audio(segments) -> AudioSegment:
    """Assemble the episode: an opening jingle that settles into a low background
    bed, per-section beds, a stinger at every section change and a soft pling
    between news items. Every audio asset is optional - a missing one just
    disables that layer, and with none present this returns the plain voice
    concatenation, re-encoded at the output format and brought to the standard
    episode loudness (MASTER_TARGET_LUFS)."""
    client = None if os.environ.get("MOCK_TTS") else texttospeech.TextToSpeechClient()

    lvl = dict(target_lufs=ASSET_TARGET_LUFS, peak_dbfs=ASSET_PEAK_FALLBACK_DBFS)
    jingle = _load_asset(INTRO_JINGLE, **lvl)
    stinger = _load_asset(SECTION_STINGER, **lvl)
    pling = _load_asset(ITEM_PLING, peak_dbfs=PLING_TARGET_PEAK_DBFS)
    beds = {sec: _load_asset(path, **lvl) for sec, path in BED_FILES.items()}

    pause = _silence(SEGMENT_PAUSE_MS)
    lead_ms = INTRO_JINGLE_LEAD_MS if jingle is not None else 0

    # 1. Voice track: speech plus diegetic stingers/plings, pushed back by the
    #    solo-jingle lead so the first words land after the intro.
    voice = _silence(lead_ms)
    spans: list[tuple[str, int, int]] = []
    current_section = segments[0].section
    span_start = len(voice)
    news_item_seen = False

    for seg in segments:
        if seg.section != current_section:
            spans.append((current_section, span_start, len(voice)))
            current_section = seg.section
            span_start = len(voice)
            news_item_seen = False

        is_subheading = not seg.is_section_start and _is_news_subheading(seg)
        # Only the first paragraph of a story (headline) can carry a pling;
        # body and sources paragraphs never do.
        is_item_start = (
            seg.section == "news"
            and seg.is_item_start
            and not seg.is_section_start
            and not is_subheading
        )

        if seg.is_section_start and stinger is not None and len(voice) > lead_ms:
            voice += stinger.apply_gain(STINGER_GAIN_DB) + _silence(STINGER_GAP_MS)
        elif is_item_start and news_item_seen and pling is not None:
            voice += pling.apply_gain(PLING_GAIN_DB) + _silence(PLING_GAP_MS)

        # A subheading is a spoken divider, not a news item: it gets no pling
        # of its own, and it resets the "seen an item" flag so the *next*
        # item (the first one under the new subheading) doesn't get a
        # spurious pling either - the pling that already played after the
        # previous item is the only separator this boundary needs.
        if seg.is_section_start or is_subheading:
            news_item_seen = False

        spoken = _normalize_loudness(
            synthesize_segment(client, seg.lang, seg.text), VOICE_TARGET_LUFS
        )
        voice += spoken + pause
        if is_item_start:
            news_item_seen = True

    spans.append((current_section, span_start, len(voice)))

    # Sign-off: spoken credit line, then (below) the jingle swells under its
    # last words and fades out. It sits after the last span, so it has no bed.
    outro_tag = PROFILE.get("prompt", {}).get("lang_tag", "EN").upper()
    outro_text = PROFILE.get("outro") or OUTRO_TEXT.get(outro_tag)
    outro_start = len(voice)
    if outro_text:
        voice += _silence(OUTRO_PRE_PAUSE_MS) + _normalize_loudness(
            synthesize_segment(client, outro_tag, outro_text), VOICE_TARGET_LUFS
        )
    voice_end = len(voice)
    outro_tail_ms = OUTRO_JINGLE_TAIL_MS if (jingle is not None and outro_text) else 0
    total_ms = voice_end + outro_tail_ms

    # 2. Background bed: one looped bed per section span, each fading in/out at
    #    its own boundaries so bed timing never drifts against the voice.
    bed_track = _silence(total_ms)  # includes the outro tail the voice never fills
    for section, start, end in spans:
        span_bed = _loop_to_length(beds.get(section), end - start)
        bed_track = bed_track.overlay(span_bed.apply_gain(BED_GAIN_DB), position=start)

    # 3. Opening jingle: solo for the lead, then fades down into the bed as the
    #    first words come in.
    if jingle is not None:
        intro = jingle[: lead_ms + INTRO_JINGLE_DUCK_MS].fade_out(INTRO_JINGLE_DUCK_MS)
        bed_track = bed_track.overlay(intro, position=0)

    # 3b. Closing jingle: the intro theme returns under the end of the sign-off,
    #     rings on after the voice stops, then fades to silence.
    if outro_tail_ms:
        start = max(outro_start, voice_end - OUTRO_JINGLE_OVERLAP_MS)
        outro = jingle[: total_ms - start].apply_gain(OUTRO_JINGLE_GAIN_DB)
        outro = outro.fade_in(800).fade_out(min(OUTRO_JINGLE_FADE_MS, len(outro)))
        bed_track = bed_track.overlay(outro, position=start)

    # 4. Mix voice over the bed.
    final = bed_track.overlay(voice)
    final = final.set_frame_rate(OUTPUT_FRAME_RATE).set_channels(OUTPUT_CHANNELS)

    # 5. Master: bring the whole episode to a standard podcast loudness, then
    #    pull the level back if a transient still sits above the peak ceiling
    #    (pyloudnorm sets loudness, not true peak, so guard the encode here).
    final = _normalize_loudness(final, MASTER_TARGET_LUFS)
    if final.max_dBFS > MASTER_PEAK_DBFS:
        final = final.apply_gain(MASTER_PEAK_DBFS - final.max_dBFS)
    return final


def upload_episode(mp3_path: Path, episode_date: str):
    """Upload the MP3 to the audio bucket; return its public URL, or None when
    no bucket is configured. Raises on failure, so the feed is never pointed at
    audio that isn't there."""
    if not AUDIO_BUCKET:
        return None
    from google.cloud import storage  # imported lazily: only CI needs it
    from google.cloud.storage.retry import DEFAULT_RETRY

    key = f"{EDITION_URL_PREFIX.lstrip('/')}/episodes/{episode_date}.mp3".lstrip("/")
    blob = storage.Client().bucket(AUDIO_BUCKET).blob(key)
    # Short cache: a same-day re-run overwrites the object.
    blob.cache_control = "public, max-age=3600"
    # The library only retries uploads it can prove idempotent (generation
    # preconditions). Re-uploading the same file to the same key is idempotent
    # here, so opt in: a transient 5xx / connection reset must not throw away
    # an episode whose TTS has already been paid for.
    blob.upload_from_filename(
        str(mp3_path), content_type="audio/mpeg",
        retry=DEFAULT_RETRY.with_deadline(600), timeout=300,
    )
    blob.reload(retry=DEFAULT_RETRY)
    if blob.size != mp3_path.stat().st_size:
        raise RuntimeError(f"Upload size mismatch for gs://{AUDIO_BUCKET}/{key}")
    print(f"Uploaded gs://{AUDIO_BUCKET}/{key} ({blob.size} bytes)")
    return f"{AUDIO_BASE_URL}/{key}"


def update_feed(mp3_path: Path, episode_date: str, duration_seconds: int,
                enclosure_url: str = None):
    site_url = os.environ["PODCAST_BASE_URL"].rstrip("/")
    base_url = site_url + EDITION_URL_PREFIX  # this edition's feed/episode root
    # Profile wins over the env var so one workflow-wide PODCAST_TITLE can't
    # rename every edition; an edition without a title falls back to it.
    title = (
        PROFILE.get("title")
        or os.environ.get("PODCAST_TITLE")
        or "Daily News Brief"
    )
    # `or` rather than a get() default: the workflow passes unset repo
    # variables as empty strings, which get() would return as-is and feedgen
    # would then silently omit the author/owner tags Spotify requires.
    author = (
        PROFILE.get("author")
        or os.environ.get("PODCAST_AUTHOR")
        or "Patricio Sobrado"
    )
    email = os.environ.get("PODCAST_EMAIL") or "patricio.sobrado@gmail.com"
    language = PROFILE.get("language", "en")
    description = PROFILE.get(
        "description", f"{title} — automatically generated multilingual news brief"
    )
    new_entry_id = f"{base_url}/episodes/{episode_date}.mp3"

    fg = FeedGenerator()
    fg.load_extension("podcast")
    fg.register_extension(
        "transcript", TranscriptExtension, TranscriptEntryExtension, atom=False
    )
    fg.title(title)
    fg.link(href=f"{base_url}/feed.xml", rel="self")
    fg.link(href=base_url, rel="alternate")
    fg.description(description)
    fg.language(language)
    fg.author(name=author, email=email)
    # Cover art: Apple/Spotify require a square JPG/PNG of at least 1400x1400px.
    # Editions share the site-level docs/cover.jpg unless the profile names its
    # own file (resolved relative to the site root, e.g. "es/cover.jpg").
    cover_url = f"{site_url}/{PROFILE.get('cover', 'cover.jpg')}"
    fg.image(url=cover_url, title=title, link=base_url)
    fg.podcast.itunes_image(cover_url)
    fg.podcast.itunes_author(author)
    fg.podcast.itunes_owner(name=author, email=email)
    fg.podcast.itunes_category("News")
    fg.podcast.itunes_explicit("no")

    # Today's episode
    today_dt = datetime.now(timezone.utc)
    fe = fg.add_entry()
    fe.id(new_entry_id)
    fe.title(f"{title} — {episode_date}")
    fe.enclosure(enclosure_url or new_entry_id, str(mp3_path.stat().st_size), "audio/mpeg")
    fe.pubDate(today_dt)
    fe.podcast.itunes_duration(str(duration_seconds))
    if (TRANSCRIPTS_DIR / f"{episode_date}.txt").exists():
        fe.transcript.transcript(f"{base_url}/transcripts/{episode_date}.txt")

    # Re-add previous episodes (read via feedparser — feedgen itself can only
    # write feeds, not parse them) so we accumulate history instead of
    # overwriting it. Skip any old entry with today's id in case this is a
    # re-run for the same day.
    if FEED_PATH.exists():
        parsed = feedparser.parse(str(FEED_PATH))
        for old_entry in parsed.entries:
            old_id = old_entry.get("id") or old_entry.get("link")
            if not old_id or old_id == new_entry_id:
                continue

            enclosures = old_entry.get("enclosures") or []
            if not enclosures:
                continue  # skip anything malformed rather than fail the whole run

            old_fe = fg.add_entry()
            old_fe.id(old_id)
            old_fe.title(old_entry.get("title", old_id))
            enc = enclosures[0]
            old_fe.enclosure(
                enc.get("href", old_id),
                str(enc.get("length", "0")),
                enc.get("type", "audio/mpeg"),
            )
            if old_entry.get("published_parsed"):
                ts = calendar.timegm(old_entry["published_parsed"])
                old_fe.pubDate(datetime.fromtimestamp(ts, tz=timezone.utc))
            else:
                old_fe.pubDate(today_dt)  # fallback, shouldn't normally happen
            if old_entry.get("itunes_duration"):
                old_fe.podcast.itunes_duration(old_entry["itunes_duration"])
            # Match the transcript by date rather than round-tripping it
            # through feedparser, which doesn't know the podcast namespace
            # and would silently drop it on every rebuild.
            old_date_match = EPISODE_DATE_RE.search(enc.get("href", ""))
            if old_date_match:
                old_date = old_date_match.group(1)
                if (TRANSCRIPTS_DIR / f"{old_date}.txt").exists():
                    old_fe.transcript.transcript(
                        f"{base_url}/transcripts/{old_date}.txt"
                    )

    # Sort newest-first explicitly, rather than depending on the order
    # entries happened to be added in.
    all_entries = fg.entry()
    all_entries.sort(key=lambda e: e.pubDate(), reverse=True)
    fg.entry(all_entries, replace=True)

    FEED_PATH.parent.mkdir(parents=True, exist_ok=True)
    fg.rss_file(str(FEED_PATH))


def warn_if_accents_stripped(segments) -> None:
    """Flag scripts whose ES/SV text has no accented letters at all.

    A few hundred characters of real Spanish or Swedish without a single
    non-ASCII letter means the text was transliterated upstream (the TTS voice
    then mispronounces it). Can't be repaired here, so warn loudly instead of
    failing: a flat-sounding episode beats no episode.
    """
    for lang, name in (("ES", "Spanish"), ("SV", "Swedish")):
        text = " ".join(s.text for s in segments if s.lang == lang)
        if len(text) > 400 and text.isascii():
            msg = (f"{name} text ({len(text)} chars) has no accented letters — "
                   "the script was probably ASCII-folded before it was committed; "
                   "expect mispronounced words.")
            print(f"::warning title=Accents stripped::{msg}")  # GitHub Actions annotation
            print(f"WARNING: {msg}", file=sys.stderr)


MAX_SCRIPT_CHARS = 60000
# Control characters and bidi-override characters have no place in a spoken
# script; they are a way to smuggle hidden text past a human reviewer.
BAD_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f‪-‮⁦-⁩]")


def validate_script_text(text: str) -> None:
    """Second line of defense after the Apps Script gate (same limits).

    The script is written by an agent that reads untrusted web text, so refuse
    to synthesize or publish anything structurally off. Exits non-zero, which
    fails the workflow before any audio, transcript or feed change is made.
    """
    if len(text) > MAX_SCRIPT_CHARS:
        sys.exit(f"Refusing to build: script is {len(text)} chars (limit {MAX_SCRIPT_CHARS}).")
    if BAD_CHARS_RE.search(text):
        sys.exit("Refusing to build: script contains control or direction-override characters.")


def main():
    if not SCRIPT_PATH.exists():
        print(f"No script found at {SCRIPT_PATH}", file=sys.stderr)
        sys.exit(1)

    text = unwrap_gmail_links(SCRIPT_PATH.read_text(encoding="utf-8"))
    validate_script_text(text)
    segments = parse_segments(text)
    warn_if_accents_stripped(segments)
    audio = build_audio(segments)

    episode_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    EPISODES_DIR.mkdir(parents=True, exist_ok=True)
    mp3_path = EPISODES_DIR / f"{episode_date}.mp3"
    audio.export(mp3_path, format="mp3", bitrate=OUTPUT_BITRATE)

    TRANSCRIPTS_DIR.mkdir(parents=True, exist_ok=True)
    transcript = ITEM_LINE_RE.sub("", SECTION_LINE_RE.sub("", text))  # drop marker lines
    # The audio already drops URLs (see _strip_urls); keep the published
    # transcript consistent so no link text from fetched sources is republished.
    transcript = re.sub(r"[ \t]+([.,;])", r"\1", URL_RE.sub("", transcript))
    (TRANSCRIPTS_DIR / f"{episode_date}.txt").write_text(transcript, encoding="utf-8")

    duration_seconds = int(len(audio) / 1000)
    enclosure_url = upload_episode(mp3_path, episode_date)
    update_feed(mp3_path, episode_date, duration_seconds, enclosure_url)
    print(f"Built episode {mp3_path} ({duration_seconds}s) and updated feed.xml")


if __name__ == "__main__":
    main()
