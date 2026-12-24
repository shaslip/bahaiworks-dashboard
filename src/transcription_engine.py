"""
Media Transcription Engine (`src/transcription_engine.py`).

Handles:
  1. `bahai.media` File URL resolution & 3-way `bahai.works` `Transcript:` auto-discovery
  2. `{{ts|0..3}}` human-proofread detection, `(preamble, body, footer)` section splitting & assembly
  3. Bulk discovery (`bahai.media` Category, `bahai.works` unproofread backlog, URL list) + metadata inference
  4. `gemini-transcribe-1` (`v1beta` `AudioTranscriptionConfig`) audio slicing, transcription,
     and deterministic word-timestamp stitching into `bahai.works` `{{t|M:SS}}` wikitext & `.srt` subtitles
"""
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple
from urllib.parse import parse_qs, unquote, urlparse

import mwparserfromhell
import requests
from google.genai import types

from src import config
from src.gemini_processor import get_gemini_client
from src.mediawiki_uploader import (
    API_URL,
    MEDIA_API_URL,
    build_wiki_page_url,
    fetch_page_info,
    fetch_pages_info_batch,
    find_bahaiworks_transcript_usages,
    list_category_members,
)

TRANSCRIPTION_USER_AGENT = "BahaiWorksDashboardTranscription/1.0 (+https://bahai.works)"

ALLOWED_MEDIA_EXTENSIONS = frozenset(
    {"mp3", "mp4", "m4a", "ogg", "oga", "ogv", "opus", "wav", "flac", "webm", "aac", "mov", "mkv"}
)
VIDEO_EXTENSIONS = frozenset({"mp4", "ogv", "webm", "mov", "mkv"})

_TS_TEMPLATE_RE = re.compile(r"\{\{\s*ts\s*\|\s*(\d+)\s*\}\}", re.IGNORECASE)
_TRANSCRIPT_BANNER_RE = re.compile(r"\{\{\s*transcript(?:\s*\|[^}]*)?\}\}", re.IGNORECASE)
_FIRST_TIMESTAMP_RE = re.compile(r"\{\{\s*t\s*\|", re.IGNORECASE)
_FILEPATH_MAGIC_RE = re.compile(r"\{\{\s*filepath\s*:\s*([^|}]+)", re.IGNORECASE)
_FILE_WIKILINK_RE = re.compile(r"\[\[\s*(?:File|Image|Media)\s*:\s*([^|\]]+)", re.IGNORECASE)
_WORKS_LINK_TMPL_RE = re.compile(r"\{\{\s*works\s*\|\s*([^|}]+)", re.IGNORECASE)
_ENWORKS_IWLINK_RE = re.compile(r"\[\[\s*:?\s*(?:enworks|works)\s*:\s*([^|\]]+)", re.IGNORECASE)
_TRAILING_CATEGORIES_RE = re.compile(r"(\n*(?:\[\[\s*Category\s*:[^\]]+\]\]\s*)+)\s*$", re.IGNORECASE)

_AUTHOR_CAT_RE = re.compile(
    r"^(?:Category:)?(?:Audio\s+talks|Video\s+talks|Talks|Videos|Recordings)\s+by\s+(.+)$",
    re.IGNORECASE,
)
_YEAR_CAT_RE = re.compile(r"\b((?:19|20)\d{2})\b")
_UNKNOWN_VALS = frozenset({"", "unknown", "n/a", "none", "?", "-"})


def parse_input_wiki_url(raw_url: str) -> Dict[str, str]:
    """Parses a full `https://bahai.media/File:<filename>` (or `file.bahai.media/...`) URL."""
    s = str(raw_url or "").strip()
    if not s or not s.startswith(("http://", "https://")):
        raise ValueError(
            "Please paste a full bahai.media File URL (e.g., https://bahai.media/File:15.1_US_Bahai_Newsreel_Fall_2005.mp4)."
        )

    parsed = urlparse(s)
    host = (parsed.hostname or "").lower()
    title = ""

    if host == "file.bahai.media":
        fname = unquote(parsed.path.rsplit("/", 1)[-1]).strip()
        if not fname:
            raise ValueError("Could not extract filename from file.bahai.media URL.")
        title = f"File:{fname}"
    elif host in ("bahai.media", "www.bahai.media"):
        qs = parse_qs(parsed.query or "")
        if "title" in qs and qs["title"]:
            title = unquote(qs["title"][0])
        else:
            path = unquote(parsed.path or "").strip("/")
            if path.startswith("wiki/"):
                path = path[5:]
            title = path if path != "index.php" else ""
    else:
        raise ValueError(
            f"Unsupported URL domain '{host}'. Paste a full https://bahai.media/File:... URL."
        )

    clean_title = re.sub(r"\s+", " ", title.replace("_", " ")).strip()
    if not clean_title or ":" not in clean_title:
        raise ValueError(
            "URL must point to a 'File:' page on bahai.media (e.g., https://bahai.media/File:Example.mp4)."
        )

    ns_prefix, rest = clean_title.split(":", 1)
    if ns_prefix.strip().lower() not in ("file", "image") or not rest.strip():
        raise ValueError(
            "Only bahai.media 'File:' URLs are accepted. Connected TimedText and bahai.works Transcript pages are resolved automatically."
        )

    return {"wiki_site": "bahaimedia", "namespace": "File", "title": f"File:{rest.strip()}"}


def detect_transcript_ts_level(wikitext: Optional[str]) -> Optional[int]:
    """Extracts the `{{ts|N}}` proofreading level (`0..3`) if present on a `Transcript:` page."""
    if not wikitext:
        return None
    levels = [int(m.group(1)) for m in _TS_TEMPLATE_RE.finditer(wikitext)]
    return max(levels) if levels else None


def split_transcript_page_sections(wikitext: str) -> Dict[str, Any]:
    """Splits an existing `bahai.works` `Transcript:` page into preamble, body, footer, and existing timestamps."""
    raw = str(wikitext or "").replace("\r\n", "\n")
    if not raw.strip():
        return {"preamble": "", "body": "", "footer": "", "existing_timestamps": []}

    footer = ""
    working = raw
    cat_match = _TRAILING_CATEGORIES_RE.search(working)
    if cat_match:
        footer = cat_match.group(1).strip()
        working = working[: cat_match.start()].rstrip()

    preamble = ""
    body = working
    banner_m = _TRANSCRIPT_BANNER_RE.search(working)
    first_t_m = _FIRST_TIMESTAMP_RE.search(working)

    if banner_m and (not first_t_m or banner_m.end() <= first_t_m.start()):
        preamble = working[: banner_m.end()].strip()
        body = working[banner_m.end() :].strip()
    elif first_t_m:
        preamble = working[: first_t_m.start()].strip()
        body = working[first_t_m.start() :].strip()
    else:
        code = mwparserfromhell.parse(working)
        end_idx = 0
        for tmpl in code.filter_templates(recursive=False):
            tname = tmpl.name.strip_code().strip().lower()
            if tname in ("header", "transcript"):
                pos = working.find(str(tmpl))
                if pos >= 0:
                    end_idx = max(end_idx, pos + len(str(tmpl)))
        for file_m in _FILE_WIKILINK_RE.finditer(working):
            close_pos = working.find("]]", file_m.start())
            if close_pos >= 0 and file_m.start() <= end_idx + 40:
                end_idx = max(end_idx, close_pos + 2)
        if end_idx > 0:
            preamble = working[:end_idx].strip()
            body = working[end_idx:].strip()

    existing_ts = [
        m.group(1).strip()
        for m in re.finditer(r"\{\{\s*t\s*\|\s*([0-9]+:[0-9]{2}(?::[0-9]{2})?)\s*\}\}", body, re.IGNORECASE)
    ]
    return {
        "preamble": preamble,
        "body": body,
        "footer": footer,
        "existing_timestamps": existing_ts,
    }


def assemble_transcript_wikitext(preamble: str, body: str, footer: str = "") -> str:
    parts = [p.strip() for p in (preamble, body, footer) if p and p.strip()]
    return "\n\n".join(parts) + "\n"


def extract_media_filename_from_transcript(wikitext: str) -> Optional[str]:
    if not wikitext:
        return None
    for pat in (_FILEPATH_MAGIC_RE, _FILE_WIKILINK_RE):
        for m in pat.finditer(wikitext):
            cand = re.sub(r"\s+", " ", m.group(1).replace("_", " ")).strip()
            if "." in cand and cand.rsplit(".", 1)[-1].lower() in ALLOWED_MEDIA_EXTENSIONS:
                return cand
    return None


def extract_transcript_title_from_file_page(wikitext: Optional[str]) -> Optional[str]:
    if not wikitext:
        return None
    for pat in (_WORKS_LINK_TMPL_RE, _ENWORKS_IWLINK_RE):
        for m in pat.finditer(wikitext):
            val = re.sub(r"\s+", " ", m.group(1).replace("_", " ")).strip().lstrip(":")
            low = val.lower()
            if low.startswith("transcript:"):
                return f"Transcript:{val.split(':', 1)[1].strip()}"
            if low.startswith("audio:"):
                return f"Audio:{val.split(':', 1)[1].strip()}"
    return None


def build_new_transcript_preamble(
    *,
    transcript_title: str,
    media_filename: str,
    is_video: bool,
    size_bytes: Optional[int] = None,
    author: str = "",
    year: str = "",
    display_title: str = "",
) -> str:
    clean_tr = str(transcript_title or "").replace("_", " ").strip()
    if clean_tr.lower().startswith("transcript:"):
        clean_tr = clean_tr.split(":", 1)[1].strip()
    eff_title = (display_title or "").strip() or f"Transcript of: {clean_tr.replace('/', ', ')}"
    clean_fn = re.sub(r"^\s*File\s*:\s*", "", str(media_filename or "").replace("_", " "), flags=re.IGNORECASE).strip()
    ext = clean_fn.rsplit(".", 1)[-1].lower() if "." in clean_fn else "media"

    if is_video:
        size_mb = f" ({round(size_bytes / (1024 * 1024))} MB)" if size_bytes and size_bytes > 0 else ""
        notes_val = f"{{{{home |link= |textlayer=no | pdf=[{{{{filepath:{clean_fn}}}}} Video]{size_mb} }}}}"
        embed_line = f"[[File:{clean_fn}|800px|center]]\n\n"
    else:
        notes_val = f"{{{{links | download=[{{{{filepath:{clean_fn}}}}} {ext}] }}}}"
        embed_line = ""

    noyear_line = "\n | noyear     = yes" if (year and is_video) else ""
    header = (
        "{{header\n"
        f" | title      = {eff_title}\n"
        f" | author     = {(author or '').strip()}\n"
        " | translator = \n"
        " | section    = \n"
        f" | year       = {(year or '').strip()}{noyear_line}\n"
        " | previous   = \n"
        " | next       = \n"
        f" | notes      = {notes_val}\n"
        "}}\n"
    )
    return f"{header}{embed_line}{{{{transcript}}}}"


def inspect_media_url(raw_url: str, language_code: str = "en") -> Dict[str, Any]:
    """
    Inspects a `https://bahai.media/File:...` URL and automatically discovers:
      - Direct stream URL, MIME, duration, and file size from `bahai.media`,
      - `TimedText:<filename>.<lang>.srt` subtitle status on `bahai.media`,
      - Any connected `bahai.works` `Transcript:` page via 3-way lookup,
      - Advisory `{{ts|0..3}}` proofreading status badge & existing timestamp count.
    """
    parsed = parse_input_wiki_url(raw_url)
    lang = re.sub(r"[^a-z0-9-]", "", str(language_code or "en").strip().lower()) or "en"
    media_filename = parsed["title"].split(":", 1)[1].strip()

    file_page_title = f"File:{media_filename}"
    file_info = fetch_page_info(file_page_title, api_url=MEDIA_API_URL, include_imageinfo=True)
    ii = file_info.get("imageinfo") or {}
    if not ii.get("url"):
        raise LookupError(f"Media file '{file_page_title}' was not found on bahai.media.")

    canon_media_fn = file_info["title"].split(":", 1)[1].strip() if ":" in file_info["title"] else str(media_filename)
    ext = canon_media_fn.rsplit(".", 1)[-1].lower() if "." in canon_media_fn else ""
    mime = str(ii.get("mime") or "").lower()
    if ext not in ALLOWED_MEDIA_EXTENSIONS and not mime.startswith(("audio/", "video/")):
        raise ValueError(f"File '{canon_media_fn}' (MIME '{mime or 'unknown'}') is not a supported audio/video file.")

    is_video = ext in VIDEO_EXTENSIONS or mime.startswith("video/")
    direct_url = str(ii["url"])
    timedtext_title = f"TimedText:{canon_media_fn}.{lang}.srt"

    explicit_file_link = extract_transcript_title_from_file_page(file_info.get("wikitext"))
    transcript_title = (
        find_bahaiworks_transcript_usages(canon_media_fn, media_direct_url=direct_url)
        or explicit_file_link
    )
    transcript_info: Optional[Dict[str, Any]] = None
    if transcript_title:
        cand_info = fetch_page_info(transcript_title, api_url=API_URL, include_imageinfo=False)
        resolved_title = str(cand_info.get("title") or transcript_title).replace("_", " ").strip()
        if resolved_title.lower().startswith("transcript:"):
            transcript_title = resolved_title
            transcript_info = cand_info
        else:
            transcript_title = None

    timedtext_info = fetch_page_info(timedtext_title, api_url=MEDIA_API_URL, include_imageinfo=False)
    tr_exists = bool(transcript_info and transcript_info.get("exists"))
    tr_wikitext = str(transcript_info.get("wikitext") or "") if tr_exists else ""
    ts_level = detect_transcript_ts_level(tr_wikitext) if tr_exists else None
    sections = split_transcript_page_sections(tr_wikitext) if tr_exists else None

    return {
        "input_url": raw_url,
        "source_site": "bahaimedia",
        "language_code": lang,
        "media_filename": canon_media_fn,
        "file_page_title": f"File:{canon_media_fn}",
        "file_page_url": build_wiki_page_url("bahaimedia", f"File:{canon_media_fn}"),
        "file_has_works_backlink": bool(explicit_file_link),
        "media_direct_url": direct_url,
        "media_mime": mime or ("video/mp4" if is_video else "audio/mpeg"),
        "media_size_bytes": ii.get("size_bytes"),
        "media_duration_sec": ii.get("duration_sec"),
        "is_video": is_video,
        "target_transcript_title": transcript_title,
        "transcript_page_url": build_wiki_page_url("bahaiworks", transcript_title) if transcript_title else None,
        "transcript_exists": tr_exists,
        "transcript_rev_id": transcript_info.get("rev_id") if tr_exists else None,
        "transcript_ts_level": ts_level,
        "transcript_is_human_proofread": bool(ts_level is not None and ts_level >= 1),
        "transcript_existing_timestamp_count": len(sections["existing_timestamps"]) if sections else 0,
        "transcript_wikitext": tr_wikitext if tr_exists else None,
        "target_timedtext_title": timedtext_title,
        "timedtext_page_url": build_wiki_page_url("bahaimedia", timedtext_title),
        "timedtext_exists": bool(timedtext_info.get("exists")),
        "timedtext_rev_id": timedtext_info.get("rev_id") if timedtext_info.get("exists") else None,
        "timedtext_srt": timedtext_info.get("wikitext") if timedtext_info.get("exists") else None,
    }



# ==============================================================================
# 2. TIMESTAMPS, ORTHOGRAPHY, VOCABULARY & MEDIA CHUNKING
# ==============================================================================

BAHAI_CUSTOM_VOCABULARY: Tuple[str, ...] = (
    "Bahá’u’lláh", "‘Abdu’l-Bahá", "The Báb", "Shoghi Effendi", "Bahá’í", "Bahá’ís", "Bahá’í Faith",
    "Universal House of Justice", "Kitáb-i-Aqdas", "Kitáb-i-Íqán", "Hidden Words", "Gleanings",
    "Some Answered Questions", "The Dawn-Breakers", "God Passes By", "Nabíl", "Ridván", "Naw-Rúz",
    "Ayyám-i-Há", "Mashriqu’l-Adhkár", "Hazíratu’l-Quds", "Alláh-u-Abhá", "Yá Bahá’u’l-Abhá",
    "Huqúqu’lláh", "Nineteen Day Feast", "Bahá’í World Centre", "‘Akká", "Bahjí", "Mazra‘ih",
    "Haifa", "Mount Carmel", "Shíráz", "Tihrán", "Baghdád", "Adrianople", "Constantinople",
    "Táhirih", "Quddús", "Mullá Husayn", "Rúhíyyih Khánum", "Amatu’l-Bahá", "Bahíyyih Khánum",
    "Hands of the Cause", "Hand of the Cause of God", "Continental Board of Counsellors",
    "Auxiliary Board", "International Teaching Centre", "National Spiritual Assembly",
    "Local Spiritual Assembly", "Ruhi Institute", "Wilmette", "Green Acre", "Louhelen",
    "Bosch Bahá’í School", "Ali Nakhjavani", "Violette Nakhjavani", "Adib Taherzadeh",
    "Hasan Balyuzi", "Abu’l-Qásim Faizí", "‘Alí-Akbar Furútan", "William Sears", "Enoch Olinga",
    "John Robarts", "Ugo Giachery", "Hooper Dunbar", "Peter Khan", "Glenford Mitchell",
    "Farzam Arbab", "Paul Lample", "Firuz Kazemzadeh", "David Hofman", "George Townshend",
    "John Ferraby", "Horace Holley", "Dorothy Baker", "Martha Root", "Lua Getsinger", "Thornton Chase",
)

_LANG_TO_BCP47: Dict[str, str] = {
    "en": "en-US", "fa": "fa-IR", "ar": "ar-EG", "es": "es-419", "fr": "fr-FR", "de": "de-DE",
    "pt": "pt-BR", "ru": "ru-RU", "zh": "cmn-Hans-CN", "tr": "tr-TR", "it": "it-IT", "nl": "nl-NL",
    "hi": "hi-IN", "ja": "ja-JP", "ko": "ko-KR", "sw": "sw-KE",
}

_STANDALONE_PUNCT = frozenset({".", ",", "?", "!", ";", ":", "…"})


def parse_timestamp_to_seconds(raw_ts: str) -> float:
    s = str(raw_ts or "").strip().replace(".", ",")
    ms = 0.0
    if "," in s:
        s, ms_part = s.split(",", 1)
        ms_digits = re.sub(r"\D", "", ms_part)[:3].ljust(3, "0")
        ms = int(ms_digits or "0") / 1000.0
    parts = [int(p) for p in s.split(":") if p.strip().isdigit()]
    if len(parts) == 2:
        return parts[0] * 60.0 + parts[1] + ms
    if len(parts) == 3:
        return parts[0] * 3600.0 + parts[1] * 60.0 + parts[2] + ms
    raise ValueError(f"Unrecognized timestamp format: '{raw_ts}'")


def format_wiki_t_timestamp(total_seconds: float) -> str:
    sec = max(0, int(round(float(total_seconds))))
    hrs = sec // 3600
    mins = (sec % 3600) // 60
    rem = sec % 60
    return f"{hrs}:{mins:02d}:{rem:02d}" if hrs > 0 else f"{mins}:{rem:02d}"


def format_srt_timestamp(total_seconds: float) -> str:
    clamped = max(0.0, float(total_seconds))
    whole_ms = int(round(clamped * 1000.0))
    hrs = whole_ms // 3_600_000
    rem = whole_ms % 3_600_000
    mins = rem // 60_000
    rem = rem % 60_000
    secs = rem // 1000
    ms = rem % 1000
    return f"{hrs:02d}:{mins:02d}:{secs:02d},{ms:03d}"


def normalize_bahai_orthography_and_mediawiki(text: str, *, is_wikitext: bool = True) -> str:
    s = str(text or "").strip()
    s = re.sub(r"^```(?:mediawiki|wikitext|srt|text)?\s*\n?", "", s, flags=re.IGNORECASE)
    s = re.sub(r"\n?```\s*$", "", s)
    replacements = [
        (r"\bBah[aá]['’ʼ`]u['’ʼ`]ll[aá]h\b", "Bahá’u’lláh"),
        (r"(?:['‘’ʼ`]|(?<=\s))Abdu['’ʼ`]l-Bah[aá]\b", "‘Abdu’l-Bahá"),
        (r"\bBah[aá]['’ʼ`][ií]s\b", "Bahá’ís"),
        (r"\bBah[aá]['’ʼ`][ií]\b", "Bahá’í"),
        (r"\bKit[aá]b-i-[IÍ]q[aá]n\b", "Kitáb-i-Íqán"),
        (r"\bKit[aá]b-i-Aqdas\b", "Kitáb-i-Aqdas"),
        (r"\bMashriqu['’ʼ`]l-Adhk[aá]r\b", "Mashriqu’l-Adhkár"),
        (r"\bAll[aá]h-u-Abh[aá]\b", "Alláh-u-Abhá"),
    ]
    for pat, repl in replacements:
        s = re.sub(pat, repl, s)
    if is_wikitext:
        s = re.sub(r"\*\*([^*]+)\*\*", r"'''\1'''", s)
        s = re.sub(r"^[ \t]+", "", s, flags=re.MULTILINE)
    return s.strip()


def resolve_bcp47_language_codes(language_code: str) -> List[str]:
    raw = str(language_code or "").strip()
    if not raw:
        return []
    if "-" in raw:
        return [raw]
    mapped = _LANG_TO_BCP47.get(raw.lower())
    return [mapped] if mapped else []


def build_bahai_custom_vocabulary(title_hint: str = "", author_hint: str = "", extra_terms: Sequence[str] = ()) -> List[str]:
    seen: Set[str] = set()
    vocab: List[str] = []

    def _push(term: str) -> None:
        clean = re.sub(r"\s+", " ", str(term or "")).strip(" -_/,.;:()[]{}\"'")
        if len(clean) < 3 or clean.isdigit() or len(vocab) >= 1000:
            return
        key = clean.lower()
        if key not in seen:
            seen.add(key)
            vocab.append(clean)

    for cand in (author_hint, *(extra_terms or ())):
        if cand:
            _push(cand)
    if title_hint:
        stripped = re.sub(r"^Transcript\s*:\s*", "", str(title_hint), flags=re.IGNORECASE)
        for seg in re.split(r"[/|—–-]+", stripped):
            seg_clean = seg.strip()
            if 3 <= len(seg_clean) <= 60:
                _push(seg_clean)
    for base_term in BAHAI_CUSTOM_VOCABULARY:
        _push(base_term)
    return vocab[:1000]


def parse_google_offset_seconds(raw_offset: Any) -> Optional[float]:
    if raw_offset is None:
        return None
    if isinstance(raw_offset, (int, float)):
        return max(0.0, float(raw_offset))
    if hasattr(raw_offset, "total_seconds"):
        return max(0.0, float(raw_offset.total_seconds()))
    s = str(raw_offset).strip()
    if not s:
        return None
    if s.endswith(("s", "S")) and ":" not in s:
        try:
            return max(0.0, float(s[:-1].strip()))
        except ValueError:
            return None
    if ":" in s:
        try:
            return max(0.0, parse_timestamp_to_seconds(s))
        except ValueError:
            return None
    try:
        return max(0.0, float(s))
    except ValueError:
        return None


def _download_media_to_temp(direct_url: str, dest_path: str, max_bytes: int) -> int:
    headers = {"User-Agent": TRANSCRIPTION_USER_AGENT}
    total = 0
    with requests.get(direct_url, headers=headers, stream=True, timeout=(15, 180)) as resp:
        resp.raise_for_status()
        cl = resp.headers.get("Content-Length")
        if cl and cl.isdigit() and int(cl) > max_bytes:
            raise ValueError(
                f"Media file is {round(int(cl) / (1024 * 1024))} MB, exceeding the {round(max_bytes / (1024 * 1024))} MB limit."
            )
        with open(dest_path, "wb") as fh:
            for chunk in resp.iter_content(chunk_size=1024 * 1024):
                if not chunk:
                    continue
                total += len(chunk)
                if total > max_bytes:
                    raise ValueError("Media download exceeded maximum allowed byte size.")
                fh.write(chunk)
    return total


def _probe_media_duration_sec(local_path: str) -> float:
    ffprobe_bin = shutil.which("ffprobe") or "ffprobe"
    res = subprocess.run(
        [
            ffprobe_bin, "-v", "error", "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1", local_path,
        ],
        capture_output=True, text=True, timeout=30, check=False,
    )
    raw = (res.stdout or "").strip()
    try:
        val = float(raw)
        if val > 0:
            return val
    except (TypeError, ValueError):
        pass
    raise RuntimeError(f"Could not determine media duration via ffprobe: {(res.stderr or raw)[:250]}")


def _slice_media_chunks(
    source_path: str,
    work_dir: str,
    *,
    total_duration_sec: float,
    chunk_duration_sec: int,
) -> List[Dict[str, Any]]:
    """Slices audio/video into <= 10-min mono 16 kHz .mp3 chunks (inside gemini-transcribe-1's 15-min diarization limit)."""
    ffmpeg_bin = shutil.which("ffmpeg") or "ffmpeg"
    eff_chunk_sec = max(60, min(int(chunk_duration_sec or 600), 840))
    num_chunks = max(1, int(math.ceil(total_duration_sec / float(eff_chunk_sec))))
    chunks: List[Dict[str, Any]] = []

    for idx in range(num_chunks):
        start_sec = float(idx * eff_chunk_sec)
        dur_sec = min(float(eff_chunk_sec), max(1.0, total_duration_sec - start_sec))
        out_path = os.path.join(work_dir, f"chunk_{idx:03d}.mp3")
        cmd = [
            ffmpeg_bin, "-y", "-ss", f"{start_sec:.3f}", "-i", source_path,
            "-t", f"{dur_sec:.3f}", "-vn", "-ac", "1", "-ar", "16000", "-b:a", "64k", out_path,
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600, check=False)
        if proc.returncode != 0 or not os.path.isfile(out_path) or os.path.getsize(out_path) == 0:
            raise RuntimeError(f"ffmpeg failed slicing audio chunk {idx + 1}/{num_chunks}: {(proc.stderr or '')[-300:]}")
        chunks.append({"index": idx, "offset_sec": start_sec, "duration_sec": dur_sec, "path": out_path, "mime": "audio/mpeg"})
    return chunks


def _join_word_tokens(tokens: Sequence[str]) -> str:
    parts: List[str] = []
    for tok in tokens:
        w = str(tok or "").strip()
        if not w:
            continue
        if parts and w in _STANDALONE_PUNCT:
            parts[-1] = parts[-1] + w
        else:
            parts.append(w)
    return " ".join(parts).strip()


def _wrap_srt_cue_lines(text: str, max_line_chars: int = 42) -> str:
    clean = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(clean) <= max_line_chars or " " not in clean:
        return clean
    mid = len(clean) // 2
    best_idx = -1
    best_dist = len(clean)
    for m in re.finditer(r" ", clean):
        dist = abs(m.start() - mid)
        if dist < best_dist:
            best_dist = dist
            best_idx = m.start()
    if best_idx <= 0:
        return clean
    return f"{clean[:best_idx].strip()}\n{clean[best_idx + 1:].strip()}"


def extract_words_from_transcribe_response(
    response: Any,
    *,
    chunk_offset_sec: float = 0.0,
    chunk_duration_sec: float = 600.0,
) -> List[Dict[str, Any]]:
    base = max(0.0, float(chunk_offset_sec))
    out: List[Dict[str, Any]] = []
    cands = getattr(response, "candidates", None)
    if cands is None and isinstance(response, dict):
        cands = response.get("candidates")
    for cand in (cands or []):
        content = getattr(cand, "content", None) if not isinstance(cand, dict) else cand.get("content")
        parts = (getattr(content, "parts", None) if not isinstance(content, dict) else (content or {}).get("parts")) or []
        for pt in parts:
            tr = getattr(pt, "audio_transcription", None) if not isinstance(pt, dict) else (pt.get("audioTranscription") or pt.get("audio_transcription"))
            if tr is not None:
                spk = str((getattr(tr, "speaker_label", None) if not isinstance(tr, dict) else (tr.get("speakerLabel") or tr.get("speaker_label"))) or "").strip()
                w_list = (getattr(tr, "words", None) if not isinstance(tr, dict) else tr.get("words")) or []
                if w_list:
                    for wi in w_list:
                        w_txt = str((getattr(wi, "word", None) if not isinstance(wi, dict) else wi.get("word")) or "").strip()
                        if not w_txt:
                            continue
                        raw_st = getattr(wi, "start_offset", None) if not isinstance(wi, dict) else (wi.get("startOffset") or wi.get("start_offset"))
                        raw_et = getattr(wi, "end_offset", None) if not isinstance(wi, dict) else (wi.get("endOffset") or wi.get("end_offset"))
                        st = parse_google_offset_seconds(raw_st)
                        et = parse_google_offset_seconds(raw_et)
                        abs_st = base + (st if st is not None else (out[-1]["end_sec"] - base if out else 0.0))
                        abs_et = base + (et if et is not None else ((st or 0.0) + 0.25))
                        if abs_et < abs_st:
                            abs_et = abs_st + 0.2
                        out.append({"word": w_txt, "start_sec": abs_st, "end_sec": abs_et, "speaker": spk})
                    continue
                seg_txt = str((getattr(tr, "text", None) if not isinstance(tr, dict) else tr.get("text")) or "").strip()
                if seg_txt:
                    raw_st = getattr(tr, "start_offset", None) if not isinstance(tr, dict) else (tr.get("startOffset") or tr.get("start_offset"))
                    raw_et = getattr(tr, "end_offset", None) if not isinstance(tr, dict) else (tr.get("endOffset") or tr.get("end_offset"))
                    s0 = base + (parse_google_offset_seconds(raw_st) or 0.0)
                    e0 = base + (parse_google_offset_seconds(raw_et) or min(chunk_duration_sec, 4.0))
                    toks = seg_txt.split()
                    step = max(0.15, (max(s0 + 0.5, e0) - s0) / max(1, len(toks)))
                    for idx_t, tok in enumerate(toks):
                        out.append({"word": tok, "start_sec": s0 + idx_t * step, "end_sec": s0 + (idx_t + 1) * step, "speaker": spk})
            else:
                pt_txt = str((getattr(pt, "text", None) if not isinstance(pt, dict) else pt.get("text")) or "").strip()
                if pt_txt:
                    toks = pt_txt.split()
                    step = max(0.2, min(0.45, chunk_duration_sec / max(1, len(toks))))
                    for idx_t, tok in enumerate(toks):
                        out.append({"word": tok, "start_sec": base + idx_t * step, "end_sec": base + (idx_t + 1) * step, "speaker": ""})
    return out


def build_srt_from_timed_words(words: Sequence[Dict[str, Any]]) -> str:
    """Deterministically builds SubRip .srt caption cues (<=2 lines, <=42 chars/line)."""
    if not words:
        return ""
    raw_cues: List[List[Any]] = []
    cur_tokens: List[str] = []
    cue_start, cue_end, cur_spk = 0.0, 0.0, ""

    def _flush_cue() -> None:
        nonlocal cur_tokens, cue_start, cue_end, cur_spk
        joined = _join_word_tokens(cur_tokens)
        norm = normalize_bahai_orthography_and_mediawiki(joined, is_wikitext=False)
        if norm:
            raw_cues.append([cue_start, max(cue_end, cue_start + 0.65), _wrap_srt_cue_lines(norm)])
        cur_tokens, cur_spk = [], ""

    for w in words:
        tok = str(w.get("word") or "").strip()
        if not tok:
            continue
        st = float(w.get("start_sec") or 0.0)
        et = max(st + 0.1, float(w.get("end_sec") or (st + 0.2)))
        spk = str(w.get("speaker") or "").strip()
        if cur_tokens:
            prev_tok = cur_tokens[-1]
            cur_len = sum(len(x) for x in cur_tokens) + max(0, len(cur_tokens) - 1)
            dur_so_far = cue_end - cue_start
            gap = st - cue_end
            should_break = (
                bool(cur_spk and spk and spk != cur_spk)
                or gap >= 0.75
                or (cur_len + 1 + len(tok)) > 82
                or dur_so_far >= 5.5
                or (prev_tok.endswith((".", "?", "!")) and (dur_so_far >= 1.8 or cur_len >= 34))
                or (prev_tok.endswith((",", ";", ":")) and (dur_so_far >= 3.5 or cur_len >= 54))
            )
            if should_break and tok not in _STANDALONE_PUNCT:
                _flush_cue()
        if not cur_tokens:
            cue_start, cur_spk = st, spk
        cur_tokens.append(tok)
        cue_end = max(cue_end if len(cur_tokens) > 1 else 0.0, et)

    if cur_tokens:
        _flush_cue()

    blocks: List[str] = []
    for idx, cue in enumerate(raw_cues):
        st_s, et_s, txt = float(cue[0]), float(cue[1]), str(cue[2])
        if idx + 1 < len(raw_cues):
            nxt_st = float(raw_cues[idx + 1][0])
            if et_s > nxt_st and nxt_st >= (st_s + 0.25):
                et_s = nxt_st
        blocks.append(f"{idx + 1}\n{format_srt_timestamp(st_s)} --> {format_srt_timestamp(et_s)}\n{txt}")
    return ("\n\n".join(blocks) + "\n") if blocks else ""


def build_wiki_transcript_from_timed_words(
    words: Sequence[Dict[str, Any]],
    *,
    existing_anchor_secs: Sequence[float] = (),
) -> str:
    """Deterministically builds bahai.works {{t|M:SS}} paragraphs broken on speaker/sentence/anchor boundaries."""
    if not words:
        return ""
    anchors = sorted(float(x) for x in (existing_anchor_secs or ()) if x is not None)
    paragraphs: List[str] = []
    cur_tokens: List[str] = []
    p_start, p_end, cur_spk = 0.0, 0.0, ""

    def _near_existing_anchor(sec: float) -> bool:
        return any(abs(a - sec) <= 3.5 for a in anchors)

    def _flush_para() -> None:
        nonlocal cur_tokens, p_start, p_end, cur_spk
        joined = _join_word_tokens(cur_tokens)
        norm = normalize_bahai_orthography_and_mediawiki(joined, is_wikitext=True)
        if norm:
            paragraphs.append(f"{{{{t|{format_wiki_t_timestamp(p_start)}}}}} {norm}")
        cur_tokens, cur_spk = [], ""

    for w in words:
        tok = str(w.get("word") or "").strip()
        if not tok:
            continue
        st = float(w.get("start_sec") or 0.0)
        et = max(st + 0.1, float(w.get("end_sec") or (st + 0.2)))
        spk = str(w.get("speaker") or "").strip()
        if cur_tokens and tok not in _STANDALONE_PUNCT:
            prev_tok = cur_tokens[-1]
            dur_so_far = p_end - p_start
            gap = st - p_end
            sent_end = prev_tok.endswith((".", "?", "!"))
            should_break = (
                bool(cur_spk and spk and spk != cur_spk)
                or (sent_end and dur_so_far >= 10.0 and _near_existing_anchor(st))
                or (sent_end and (dur_so_far >= 28.0 or gap >= 1.8 or len(cur_tokens) >= 85))
                or (dur_so_far >= 55.0 and len(cur_tokens) >= 95)
            )
            if should_break:
                _flush_para()
        if not cur_tokens:
            p_start, cur_spk = st, spk
        cur_tokens.append(tok)
        p_end = max(p_end if len(cur_tokens) > 1 else 0.0, et)

    if cur_tokens:
        _flush_para()
    return "\n\n".join(paragraphs)


# ==============================================================================
# 3. GEMINI-TRANSCRIBE-1 RUNNER
# ==============================================================================

def _calculate_transcription_cost(model_name: str, prompt_tokens: int, candidate_tokens: int) -> float:
    rates = config.TRANSCRIPTION_MODEL_PRICING.get(
        model_name, {"input": 1.25 / 1_000_000, "output": 7.50 / 1_000_000}
    )
    return round((prompt_tokens * rates["input"]) + (candidate_tokens * rates["output"]), 6)


def estimate_transcription_cost_usd(duration_sec: Optional[float]) -> float:
    dur = max(30.0, float(duration_sec or 600.0))
    model_name = config.TRANSCRIPTION_GEMINI_MODEL
    return _calculate_transcription_cost(model_name, int(round(dur * 25.0)), int(round(dur * 3.0)))


def _upload_chunk_file_and_wait_active(client, chunk_path: str, mime_type: str) -> Tuple[str, str]:
    uploaded = client.files.upload(
        file=chunk_path,
        config=types.UploadFileConfig(mime_type=mime_type),
    )
    poll_start = time.monotonic()
    while True:
        state_obj = getattr(uploaded, "state", None)
        state_str = str(getattr(state_obj, "name", None) or state_obj or "").upper()
        if "ACTIVE" in state_str or not state_str:
            break
        if "FAILED" in state_str:
            raise RuntimeError(f"Gemini Files API processing failed for media chunk ({state_str}).")
        if (time.monotonic() - poll_start) > 240.0:
            raise TimeoutError("Timed out waiting for Gemini Files API media chunk to become ACTIVE.")
        time.sleep(3.0)
        uploaded = client.files.get(name=uploaded.name)
    file_name = str(getattr(uploaded, "name", "") or "")
    file_uri = str(getattr(uploaded, "uri", "") or "")
    if not file_name or not file_uri:
        raise RuntimeError("Gemini Files API upload did not return a valid file name/URI.")
    return file_name, file_uri


def _transcribe_single_audio_chunk(
    client,
    *,
    model_name: str,
    chunk_info: Dict[str, Any],
    language_codes: List[str],
    custom_vocabulary: List[str],
) -> Tuple[List[Dict[str, Any]], int, int, float]:
    file_name: Optional[str] = None
    try:
        file_name, file_uri = _upload_chunk_file_and_wait_active(client, chunk_info["path"], chunk_info["mime"])
        gen_cfg = types.GenerateContentConfig(
            audio_transcription_config=types.AudioTranscriptionConfig(
                language_codes=language_codes,
                custom_vocabulary=custom_vocabulary,
                word_timestamp=True,
                diarization=True,
                mode="VERBATIM",
            )
        )
        part = types.Part.from_uri(file_uri=file_uri, mime_type=chunk_info["mime"])
        resp = None
        last_exc: Optional[Exception] = None
        for attempt in range(3):
            try:
                resp = client.models.generate_content(model=model_name, contents=[part], config=gen_cfg)
                break
            except Exception as exc:
                last_exc = exc
                msg = str(exc).lower()
                if attempt < 2 and any(t in msg for t in ("429", "500", "502", "503", "504", "unavailable", "resource_exhausted", "timeout")):
                    time.sleep(4 * (attempt + 1))
                    continue
                raise
        if resp is None and last_exc is not None:
            raise last_exc

        um = getattr(resp, "usage_metadata", None)
        p_tok = int(getattr(um, "prompt_token_count", 0) or 0) if um else 0
        c_tok = int(getattr(um, "candidates_token_count", 0) or 0) if um else 0
        if p_tok == 0:
            p_tok = int(round(float(chunk_info["duration_sec"]) * 25.0))

        words = extract_words_from_transcribe_response(
            resp,
            chunk_offset_sec=float(chunk_info["offset_sec"]),
            chunk_duration_sec=float(chunk_info["duration_sec"]),
        )
        if c_tok == 0 and words:
            c_tok = max(1, int(round(len(words) * 1.35)))

        tot_cost = _calculate_transcription_cost(model_name, p_tok, c_tok)
        return words, p_tok, c_tok, tot_cost
    finally:
        if file_name:
            try:
                client.files.delete(name=file_name)
            except Exception:
                pass
        try:
            os.remove(chunk_info["path"])
        except OSError:
            pass


def run_gemini_media_transcription(
    job: Dict[str, Any],
    *,
    progress_cb: Optional[Callable[[int, str, int, int], None]] = None,
) -> Dict[str, Any]:
    """Downloads, slices, and transcribes one media job via `gemini-transcribe-1` (`v1beta`)."""
    media_fn = str(job.get("media_filename") or "media.mp4")
    direct_url = str(job["media_direct_url"])
    ext = ("." + media_fn.rsplit(".", 1)[-1].lower()) if "." in media_fn else ".bin"
    is_video = ext.lstrip(".") in VIDEO_EXTENSIONS or str(job.get("media_mime") or "").startswith("video/")

    base_tmp = os.path.abspath(str(config.TRANSCRIPTION_TMP_DIR))
    os.makedirs(base_tmp, exist_ok=True)
    work_dir = tempfile.mkdtemp(prefix="transcribe1_", dir=base_tmp)
    model_name = config.TRANSCRIPTION_GEMINI_MODEL
    client = get_gemini_client(api_version="v1beta")

    try:
        existing_wt = str(job.get("existing_transcript_wikitext") or "")
        sections = split_transcript_page_sections(existing_wt) if existing_wt.strip() else None
        all_existing_ts_sec: List[float] = []
        if sections:
            for ts_str in sections["existing_timestamps"]:
                try:
                    all_existing_ts_sec.append(parse_timestamp_to_seconds(ts_str))
                except ValueError:
                    pass

        if progress_cb:
            progress_cb(8, "Downloading media from bahai.media", 0, 0)
        src_path = os.path.join(work_dir, f"source{ext}")
        dl_bytes = _download_media_to_temp(direct_url, src_path, max_bytes=config.TRANSCRIPTION_MAX_MEDIA_BYTES)

        probed_dur = _probe_media_duration_sec(src_path)
        if probed_dur > config.TRANSCRIPTION_MAX_DURATION_SEC:
            raise ValueError(
                f"Media duration ({round(probed_dur / 60)} min) exceeds maximum supported length ({round(config.TRANSCRIPTION_MAX_DURATION_SEC / 60)} min)."
            )

        if progress_cb:
            progress_cb(16, "Slicing media into 10-minute windows via ffmpeg", 0, 0)
        chunks = _slice_media_chunks(
            src_path,
            work_dir,
            total_duration_sec=probed_dur,
            chunk_duration_sec=config.TRANSCRIPTION_CHUNK_DURATION_SEC,
        )
        try:
            os.remove(src_path)
        except OSError:
            pass

        tot_chunks = len(chunks)
        h_meta = job.get("header_meta") if isinstance(job.get("header_meta"), dict) else {}
        title_hint = str(job.get("target_transcript_title") or media_fn)
        author_hint = str(h_meta.get("author") or "")
        lang_codes = resolve_bcp47_language_codes(str(job.get("language_code") or "en"))
        vocab = build_bahai_custom_vocabulary(title_hint=title_hint, author_hint=author_hint)

        all_words: List[Dict[str, Any]] = []
        tot_p, tot_c, tot_cost = 0, 0, 0.0

        for ch in chunks:
            c_idx = int(ch["index"])
            pct = 24 + int(round((c_idx / max(1, tot_chunks)) * 68))
            if progress_cb:
                progress_cb(pct, f"Transcribing segment {c_idx + 1}/{tot_chunks} with {model_name}", c_idx, tot_chunks)
            c_words, p_tok, c_tok, c_cost = _transcribe_single_audio_chunk(
                client,
                model_name=model_name,
                chunk_info=ch,
                language_codes=lang_codes,
                custom_vocabulary=vocab,
            )
            all_words.extend(c_words)
            tot_p += p_tok
            tot_c += c_tok
            tot_cost += c_cost
            if progress_cb:
                progress_cb(
                    min(95, 24 + int(round(((c_idx + 1) / max(1, tot_chunks)) * 70))),
                    f"Completed segment {c_idx + 1}/{tot_chunks}",
                    c_idx + 1,
                    tot_chunks,
                )

        gen_tr = bool(job.get("generate_transcript", True))
        gen_srt = bool(job.get("generate_subtitles", True))

        final_tr: Optional[str] = None
        if gen_tr:
            merged_body = build_wiki_transcript_from_timed_words(
                all_words, existing_anchor_secs=all_existing_ts_sec
            )
            if sections and sections["preamble"]:
                preamble, footer = sections["preamble"], sections["footer"]
            else:
                preamble = build_new_transcript_preamble(
                    transcript_title=str(job.get("target_transcript_title") or f"Transcript:{media_fn}"),
                    media_filename=media_fn,
                    is_video=is_video,
                    size_bytes=int(job.get("media_size_bytes") or dl_bytes),
                    author=author_hint,
                    year=str(h_meta.get("year") or ""),
                    display_title=str(h_meta.get("display_title") or ""),
                )
                footer = ""
            final_tr = assemble_transcript_wikitext(preamble, merged_body, footer)

        final_srt: Optional[str] = build_srt_from_timed_words(all_words) if gen_srt else None
        return {
            "ok": True,
            "model_name": model_name,
            "media_size_bytes": dl_bytes,
            "media_duration_sec": round(probed_dur, 2),
            "chunk_count": tot_chunks,
            "transcript_wikitext": final_tr,
            "subtitles_srt": final_srt,
            "prompt_tokens": tot_p,
            "candidate_tokens": tot_c,
            "estimated_cost_usd": round(tot_cost, 6),
        }
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


# ==============================================================================
# 4. BULK MEDIA DISCOVERY & UNLINKED TRANSCRIPT METADATA SUGGESTER
# ==============================================================================

def infer_unlinked_transcript_metadata(
    media_filename: str,
    file_wikitext: str = "",
    categories: Sequence[str] = (),
) -> Dict[str, str]:
    """Deterministically infers author, year, and suggested Transcript:<Author>/<Talk Title>."""
    author, year, desc = "", "", ""

    for raw_cat in (categories or ()):
        clean_cat = re.sub(r"^Category\s*:\s*", "", str(raw_cat or "").replace("_", " "), flags=re.IGNORECASE).strip()
        m_au = _AUTHOR_CAT_RE.match(clean_cat)
        if m_au and not author:
            author = m_au.group(1).strip()
        m_yr = _YEAR_CAT_RE.search(clean_cat)
        if m_yr and not year:
            year = m_yr.group(1)

    if file_wikitext:
        code = mwparserfromhell.parse(file_wikitext)
        for tmpl in code.filter_templates():
            if tmpl.name.strip_code().strip().lower() == "information":
                for p in tmpl.params:
                    k = p.name.strip_code().strip().lower()
                    v = re.sub(r"\s+", " ", p.value.strip_code()).strip()
                    if k == "author" and not author and v.lower() not in _UNKNOWN_VALS:
                        author = v
                    elif k == "date" and not year:
                        m_dt = _YEAR_CAT_RE.search(v)
                        if m_dt:
                            year = m_dt.group(1)
                    elif k == "description" and not desc:
                        desc = v

    stem = media_filename.rsplit(".", 1)[0] if "." in media_filename else media_filename
    stem = re.sub(r"\s+", " ", stem.replace("_", " ")).strip()

    if not author and "-" in stem:
        left, right = stem.split("-", 1)
        left_clean = left.strip()
        if 2 <= len(left_clean.split()) <= 4 and not any(ch.isdigit() for ch in left_clean) and right.strip():
            author = left_clean
            stem = right.strip()

    if not year:
        m_fn_yr = _YEAR_CAT_RE.search(desc or stem)
        if m_fn_yr:
            year = m_fn_yr.group(1)

    talk_title = stem
    if author and talk_title.lower().startswith(author.lower()):
        trimmed = talk_title[len(author) :].lstrip(" -_,:")
        if trimmed:
            talk_title = trimmed
    talk_title = normalize_bahai_orthography_and_mediawiki(talk_title, is_wikitext=False)
    author = normalize_bahai_orthography_and_mediawiki(author, is_wikitext=False)
    suggested = f"Transcript:{author}/{talk_title}" if author else f"Transcript:{talk_title}"
    return {"suggested_transcript_title": suggested, "author": author, "year": year}


def _parse_category_input(raw_category: str) -> str:
    s = str(raw_category or "").strip()
    if not s:
        raise ValueError("Please enter a bahai.media Category URL or Category:... title.")
    if s.startswith(("http://", "https://")):
        parsed = urlparse(s)
        host = (parsed.hostname or "").lower()
        if host not in ("bahai.media", "www.bahai.media"):
            raise ValueError("Category URL must be on bahai.media (e.g., https://bahai.media/Category:US_Bahá’í_Newsreel).")
        qs = parse_qs(parsed.query or "")
        if "title" in qs and qs["title"]:
            s = unquote(qs["title"][0])
        else:
            path = unquote(parsed.path or "").strip("/")
            if path.startswith("wiki/"):
                path = path[5:]
            s = path
    clean = re.sub(r"\s+", " ", s.replace("_", " ")).strip()
    if not clean.lower().startswith("category:"):
        clean = f"Category:{clean}"
    if not clean.split(":", 1)[1].strip():
        raise ValueError("Category name cannot be empty.")
    return f"Category:{clean.split(':', 1)[1].strip()}"


def _collect_seed_files_for_mode(
    sess: requests.Session,
    mode: str,
    category_input: str,
    include_subcategories: bool,
    raw_urls_text: str,
    max_items: int,
) -> Tuple[List[str], Dict[str, str], str]:
    file_titles: List[str] = []
    known_tr_by_file: Dict[str, str] = {}
    seen: Set[str] = set()

    def _add_file(ft: str, tr_t: Optional[str] = None) -> None:
        clean_ft = re.sub(r"\s+", " ", ft.replace("_", " ")).strip()
        if not clean_ft.lower().startswith("file:"):
            clean_ft = f"File:{clean_ft}"
        ext = clean_ft.rsplit(".", 1)[-1].lower() if "." in clean_ft else ""
        if ext not in ALLOWED_MEDIA_EXTENSIONS:
            return
        key = clean_ft.lower()
        if key not in seen and len(file_titles) < max_items:
            seen.add(key)
            file_titles.append(clean_ft)
        if tr_t:
            known_tr_by_file.setdefault(clean_ft, tr_t)

    if mode == "media_category":
        cat_title = _parse_category_input(category_input)
        for m in list_category_members(cat_title, api_url=MEDIA_API_URL, cmtype="file", cap=max_items, session=sess):
            _add_file(str(m.get("title") or ""))
        if include_subcategories and len(file_titles) < max_items:
            subcats = list_category_members(cat_title, api_url=MEDIA_API_URL, cmtype="subcat", cap=60, session=sess)
            for sc in subcats:
                if len(file_titles) >= max_items:
                    break
                sc_t = str(sc.get("title") or "")
                if sc_t:
                    for m in list_category_members(
                        sc_t, api_url=MEDIA_API_URL, cmtype="file", cap=max_items - len(file_titles), session=sess
                    ):
                        _add_file(str(m.get("title") or ""))
        return file_titles, known_tr_by_file, cat_title

    if mode == "works_unproofread":
        tr_members = list_category_members(
            "Category:Transcripts needing proofreading",
            api_url=API_URL,
            cmtype="page",
            cmnamespace="4030",
            cap=max_items,
            session=sess,
        )
        tr_titles = [str(m.get("title") or "") for m in tr_members if m.get("title")]
        tr_pages = fetch_pages_info_batch(tr_titles, api_url=API_URL, include_content=True, session=sess)
        for tr_t in tr_titles:
            p = tr_pages.get(tr_t) or {}
            fn = extract_media_filename_from_transcript(str(p.get("wikitext") or ""))
            if fn:
                _add_file(f"File:{fn}", str(p.get("title") or tr_t))
        return file_titles, known_tr_by_file, "Category:Transcripts needing proofreading"

    if mode == "url_list":
        lines = [ln.strip() for ln in re.split(r"[\r\n]+", str(raw_urls_text or "")) if ln.strip()]
        if not lines:
            raise ValueError("Paste at least one https://bahai.media/File:... URL.")
        for ln in lines[:max_items]:
            parsed = parse_input_wiki_url(ln)
            _add_file(parsed["title"])
        return file_titles, known_tr_by_file, f"{len(file_titles)} pasted URL(s)"

    raise ValueError(f"Unsupported bulk discovery mode '{mode}'.")


def discover_bulk_media_items(
    *,
    mode: str,
    category_input: str = "",
    include_subcategories: bool = False,
    raw_urls_text: str = "",
    language_code: str = "en",
    max_items: int = 120,
    existing_jobs_map: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """Bulk discovery across bahai.media categories, bahai.works unproofread backlog, or pasted URLs."""
    eff_mode = str(mode or "media_category").strip().lower()
    lang = re.sub(r"[^a-z0-9-]", "", str(language_code or "en").strip().lower()) or "en"
    cap = max(1, min(200, int(max_items or 120)))

    sess = requests.Session()
    sess.headers.update({"User-Agent": TRANSCRIPTION_USER_AGENT})
    try:
        seed_files, known_tr_by_file, source_label = _collect_seed_files_for_mode(
            sess, eff_mode, category_input, include_subcategories, raw_urls_text, cap
        )
        if not seed_files:
            return {"source_label": source_label, "items": [], "total_duration_sec": 0.0, "total_estimated_cost_usd": 0.0}

        file_pages = fetch_pages_info_batch(
            seed_files, api_url=MEDIA_API_URL, include_imageinfo=True, include_categories=True, include_content=True, session=sess
        )

        valid_entries: List[Tuple[str, Dict[str, Any]]] = []
        tt_titles: List[str] = []
        cand_tr_by_fn: Dict[str, str] = {}

        for raw_ft in seed_files:
            fp = file_pages.get(raw_ft) or {}
            ii = fp.get("imageinfo") or {}
            if not ii.get("url"):
                continue
            canon_ft = str(fp.get("title") or raw_ft).replace("_", " ").strip()
            canon_fn = canon_ft.split(":", 1)[1].strip() if ":" in canon_ft else canon_ft
            tt_titles.append(f"TimedText:{canon_fn}.{lang}.srt")
            valid_entries.append((canon_fn, fp))

            known_tr = known_tr_by_file.get(raw_ft) or known_tr_by_file.get(canon_ft)
            if not known_tr:
                known_tr = (
                    extract_transcript_title_from_file_page(fp.get("wikitext"))
                    or find_bahaiworks_transcript_usages(canon_fn, media_direct_url=str(ii["url"]), session=sess)
                )
            if known_tr:
                cand_tr_by_fn[canon_fn] = known_tr

        tt_pages = fetch_pages_info_batch(tt_titles, api_url=MEDIA_API_URL, include_content=False, session=sess)
        tr_pages = fetch_pages_info_batch(list(cand_tr_by_fn.values()), api_url=API_URL, include_content=True, session=sess)
        jobs_lookup = existing_jobs_map or {}

        items: List[Dict[str, Any]] = []
        tot_dur, tot_cost = 0.0, 0.0
        for canon_fn, fp in valid_entries:
            ii = fp["imageinfo"]
            ext = canon_fn.rsplit(".", 1)[-1].lower() if "." in canon_fn else ""
            mime = str(ii.get("mime") or "").lower()
            is_video = ext in VIDEO_EXTENSIONS or mime.startswith("video/")
            dur_sec = ii.get("duration_sec")
            est_cost = estimate_transcription_cost_usd(dur_sec)
            tot_dur += float(dur_sec or 0.0)
            tot_cost += est_cost

            tt_title = f"TimedText:{canon_fn}.{lang}.srt"
            tt_exists = bool((tt_pages.get(tt_title) or {}).get("exists"))

            linked_tr_raw = cand_tr_by_fn.get(canon_fn)
            tr_rec = (tr_pages.get(linked_tr_raw) or {}) if linked_tr_raw else {}
            resolved_tr = str(tr_rec.get("title") or linked_tr_raw or "").replace("_", " ").strip()
            has_linked_tr = bool(resolved_tr and resolved_tr.lower().startswith("transcript:"))
            tr_exists = bool(has_linked_tr and tr_rec.get("exists"))
            ts_level = detect_transcript_ts_level(tr_rec.get("wikitext")) if tr_exists else None

            inferred = infer_unlinked_transcript_metadata(canon_fn, str(fp.get("wikitext") or ""), fp.get("categories") or [])
            items.append({
                "input_url": build_wiki_page_url("bahaimedia", f"File:{canon_fn}"),
                "media_filename": canon_fn,
                "file_page_url": build_wiki_page_url("bahaimedia", f"File:{canon_fn}"),
                "media_direct_url": str(ii["url"]),
                "media_mime": mime or ("video/mp4" if is_video else "audio/mpeg"),
                "media_size_bytes": ii.get("size_bytes"),
                "media_duration_sec": dur_sec,
                "is_video": is_video,
                "has_linked_transcript": has_linked_tr,
                "transcript_exists": tr_exists,
                "transcript_ts_level": ts_level,
                "target_transcript_title": resolved_tr if has_linked_tr else inferred["suggested_transcript_title"],
                "suggested_author": inferred["author"],
                "suggested_year": inferred["year"],
                "target_timedtext_title": tt_title,
                "timedtext_exists": tt_exists,
                "estimated_cost_usd": est_cost,
                "existing_job_status": jobs_lookup.get(canon_fn.lower()),
            })

        return {
            "source_label": source_label,
            "items": items,
            "total_duration_sec": round(tot_dur, 1),
            "total_estimated_cost_usd": round(tot_cost, 4),
        }
    finally:
        sess.close()




