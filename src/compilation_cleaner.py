import difflib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import json_repair
import requests
from google.genai import types

from src.config import BASE_DIR

from src.gemini_processor import (
    BLOCK_NONE_SAFETY_SETTINGS,
    MODEL_NAME,
    check_fatal_rate_limit,
    get_gemini_client,
)
from src.mediawiki_uploader import (
    API_URL,
    fetch_wikitext_batch,
    get_csrf_token,
    list_category_members,
)

# ==============================================================================
# 1. COMPILATION ROSTER & CONSTANTS
# ==============================================================================

EXTRA_COMPILATION_PREFIXES: list[str] = [
    "The Compilation of Compilations Vol 1/",
    "The Compilation of Compilations Vol 2/",
    "The Compilation of Compilations Vol 3/",
    "Unrestrained as the Wind/",
    "The Throne of the Inner Temple/",
    "Bahá’í Marriage and Family Life/",
    "Consultation: A Compilation/",
    "The Covenant and Administration",
    "Family Life (2008)/",
]

BENCHMARK_PAGES: list[str] = [
    "Unrestrained as the Wind/Interpersonal relationships",
    "Lights of Guidance/Alcohol, Drugs And Tobacco",
]

# Curated real-compound prefixes/words that must NOT be blindly joined across a line break.
COMPOUND_HYPHEN_PREFIXES: frozenset[str] = frozenset({
    "all", "anti", "auto", "bi", "co", "counter", "cross", "de", "double",
    "e", "ex", "extra", "far", "first", "full", "god", "good", "great",
    "half", "hand", "heart", "high", "ill", "in", "inter", "life", "long",
    "low", "mid", "mind", "multi", "near", "new", "non", "off", "old",
    "one", "open", "out", "over", "pan", "post", "pre", "pro", "pseudo",
    "quasi", "re", "right", "second", "self", "semi", "short", "single",
    "so", "soul", "spirit", "sub", "super", "third", "three", "time",
    "trans", "tri", "two", "ultra", "un", "under", "up", "vice", "well",
    "wide", "world", "bahá’í", "bahá'í", "abdu’l", "abdu'l",
})

# Regex fragments
_PAGE_TAG_RE = re.compile(
    r"\{\{\s*(?:page|seite|p|swpage|bwpage)\b[^}\n]*\}\}",
    re.IGNORECASE,
)
_HEADING_LINE_RE = re.compile(r"^(={2,6})\s*(.+?)\s*\1[ \t]*$")
_PDF_WRAPPER_RE = re.compile(r"<pdf\b[^>]*>.*?</pdf>", re.IGNORECASE | re.DOTALL)
_TERMINAL_PUNCT_RE = re.compile(r"""[.!?:;…"”’'\)\]]\s*$""")

# Citation line heuristics for detecting standalone attribution lines
_AUTHOR_START_RE = re.compile(
    r"""^(?::+\s*)?(?:''|\()?"""
    r"""(?:From\s+(?:a\s+|the\s+)?(?:letter|tablet|message|talk|compilation|statement|memorandum|cable|extract|writing)|"""
    r"""In\s+a\s+letter|"""
    r"""Letter\s+(?:from|written|of)|"""
    r"""Postscript\s+written|"""
    r"""On\s+behalf\s+of\s+|"""
    r"""Bahá[’']u[’']lláh|"""
    r"""The\s+Báb|"""
    r"""[‘']?Abdu[’']l-Bahá|"""
    r"""Shoghi\s+Effendi|"""
    r"""The\s+Universal\s+House\s+of\s+Justice|"""
    r"""Universal\s+House\s+of\s+Justice|"""
    r"""National\s+Spiritual\s+Assembly|"""
    r"""Research\s+Department|"""
    r"""Ibid\.?|"""
    r"""Compilations?,\s)""",
    re.IGNORECASE,
)



# ==============================================================================
# 2. AUTHENTICATED DISCOVERY HELPERS
# ==============================================================================

def fetch_category_compilation_roots(session: requests.Session | None = None, cap: int = 200) -> list[str]:
    """Lists all main-namespace pages in Category:Compilations using an authenticated session."""
    local_sess = session is None
    sess = session or requests.Session()
    try:
        get_csrf_token(sess)
        members = list_category_members(
            "Category:Compilations",
            api_url=API_URL,
            cmtype="page",
            cmnamespace=0,
            cap=cap,
            session=sess,
        )
        return sorted({m["title"] for m in members if m.get("title")})
    finally:
        if local_sess:
            sess.close()


def list_allpages_with_prefix(prefix: str, session: requests.Session | None = None, cap: int = 500) -> list[str]:
    """Lists all main-namespace pages starting with `prefix` via authenticated `allpages`."""
    clean_prefix = prefix.strip().replace("_", " ")
    if not clean_prefix:
        return []
    local_sess = session is None
    sess = session or requests.Session()
    titles: list[str] = []
    try:
        get_csrf_token(sess)
        params: dict[str, Any] = {
            "action": "query",
            "list": "allpages",
            "apprefix": clean_prefix,
            "apnamespace": 0,
            "aplimit": "max",
            "format": "json",
        }
        while len(titles) < cap:
            resp = sess.get(API_URL, params=params, timeout=25).json()
            for p in (resp.get("query") or {}).get("allpages", []):
                t = p.get("title")
                if t:
                    titles.append(t)
            if "continue" in resp and "apcontinue" in resp["continue"] and len(titles) < cap:
                params["apcontinue"] = resp["continue"]["apcontinue"]
            else:
                break
        return titles[:cap]
    finally:
        if local_sess:
            sess.close()


def is_pdf_wrapper_page(wikitext: str) -> bool:
    """Returns True if the page primarily embeds `<pdf>File:...</pdf>` with minimal prose."""
    if not wikitext or not _PDF_WRAPPER_RE.search(wikitext):
        return False
    stripped = _PDF_WRAPPER_RE.sub("", wikitext)
    stripped = re.sub(r"\{\{header\b.*?\n\}\}", "", stripped, flags=re.IGNORECASE | re.DOTALL)
    stripped = re.sub(r"\[\[Category:[^\]]+\]\]", "", stripped, flags=re.IGNORECASE)
    stripped = re.sub(r"\{\{[^}]+\}\}", "", stripped)
    stripped = re.sub(r"\s+", " ", stripped).strip()
    return len(stripped) < 250


def discover_compilation_pages(
    root_titles: list[str] | None = None,
    prefixes: list[str] | None = None,
    explicit_titles: list[str] | None = None,
    include_subpages: bool = True,
    session: requests.Session | None = None,
) -> list[str]:
    """
    Expands root compilation titles, custom prefixes, and explicit page titles into a
    deduplicated, sorted list of candidate page titles via authenticated MediaWiki API.
    """
    local_sess = session is None
    sess = session or requests.Session()
    discovered: set[str] = set()
    try:
        get_csrf_token(sess)
        for t in (explicit_titles or []):
            clean_t = t.strip().replace("_", " ")
            if clean_t:
                discovered.add(clean_t)

        for root in (root_titles or []):
            clean_r = root.strip().replace("_", " ").rstrip("/")
            if not clean_r:
                continue
            discovered.add(clean_r)
            if include_subpages:
                for sub in list_allpages_with_prefix(f"{clean_r}/", session=sess):
                    discovered.add(sub)

        for pref in (prefixes or []):
            clean_p = pref.strip().replace("_", " ")
            if not clean_p:
                continue
            if clean_p.endswith("/"):
                for sub in list_allpages_with_prefix(clean_p, session=sess):
                    discovered.add(sub)
            else:
                discovered.add(clean_p)
                if include_subpages:
                    for sub in list_allpages_with_prefix(f"{clean_p}/", session=sess):
                        discovered.add(sub)

        return sorted(discovered)
    finally:
        if local_sess:
            sess.close()


# ==============================================================================
# 3. TIER 1: DETERMINISTIC DETECTORS & AUTO-FIXERS
# ==============================================================================

def _normalize_heading_text(raw: str) -> str:
    txt = re.sub(r"\{\{[^}]+\}\}", "", raw)
    txt = re.sub(r"^\d+[\.\s]+", "", txt)
    txt = re.sub(r"^(?:the|a|an)\s+", "", txt, flags=re.IGNORECASE)
    txt = re.sub(r"[^a-z0-9]+", " ", txt.lower()).strip()
    return txt


def apply_remove_mid_quote_headers(wikitext: str) -> tuple[str, list[str], int]:
    """
    Removes OCR running page headers turned into `== ... ==` / `=== ... ===`
    immediately following `{{page|...}}` when ANY of these holds (strictly ANDed
    with immediately following `{{page|...}}`):
      1. The preceding non-template line does not end with terminal punctuation; OR
      2. The following non-empty line starts with a lowercase letter; OR
      3. The heading repeats an earlier heading seen on the same page.
    """
    lines = wikitext.splitlines(keepends=True)
    seen_headings: set[str] = set()
    to_drop: set[int] = set()
    removed_titles: list[str] = []

    n = len(lines)
    for i, line in enumerate(lines):
        m_head = _HEADING_LINE_RE.match(line.rstrip("\r\n"))
        if not m_head:
            continue

        hashes, raw_title = m_head.group(1), m_head.group(2).strip()
        norm_title = _normalize_heading_text(raw_title)

        # Strictly require that this heading immediately follows a {{page|...}} line
        # (skipping only blank lines in between).
        j = i - 1
        while j >= 0 and lines[j].strip() == "":
            j -= 1
        immediately_after_page = (
            j >= 0 and bool(_PAGE_TAG_RE.search(lines[j])) and _PAGE_TAG_RE.sub("", lines[j]).strip() == ""
        )

        if not immediately_after_page:
            if norm_title:
                seen_headings.add(norm_title)
            continue

        # Only target == and === running headers
        if len(hashes) not in (2, 3):
            if norm_title:
                seen_headings.add(norm_title)
            continue

        # Inspect preceding non-blank, non-page-tag line
        prev_idx = j - 1
        while prev_idx >= 0 and (
            lines[prev_idx].strip() == ""
            or (_PAGE_TAG_RE.search(lines[prev_idx]) and _PAGE_TAG_RE.sub("", lines[prev_idx]).strip() == "")
        ):
            prev_idx -= 1
        prev_text = lines[prev_idx].strip() if prev_idx >= 0 else ""

        # Inspect following non-blank line
        next_idx = i + 1
        while next_idx < n and lines[next_idx].strip() == "":
            next_idx += 1
        next_text = lines[next_idx].strip() if next_idx < n else ""

        prev_is_incomplete = (
            bool(prev_text)
            and not prev_text.startswith("{{")
            and not prev_text.endswith("}}")
            and not _HEADING_LINE_RE.match(prev_text)
            and not _TERMINAL_PUNCT_RE.search(prev_text)
        )
        next_starts_lower = bool(next_text) and next_text[0].islower()
        repeats_earlier = bool(norm_title) and (norm_title in seen_headings)

        if prev_is_incomplete or next_starts_lower or repeats_earlier:
            to_drop.add(i)
            removed_titles.append(raw_title)
            # If mid-sentence, also drop blank lines right after the removed heading
            # so prose resumes cleanly right after {{page|...}}.
            if prev_is_incomplete or next_starts_lower:
                k = i + 1
                while k < n and lines[k].strip() == "":
                    to_drop.add(k)
                    k += 1
            else:
                if i + 1 < n and lines[i + 1].strip() == "" and i - 1 >= 0 and lines[i - 1].strip() == "":
                    to_drop.add(i + 1)
        else:
            if norm_title:
                seen_headings.add(norm_title)

    if not to_drop:
        return wikitext, [], 0

    new_text = "".join(ln for idx, ln in enumerate(lines) if idx not in to_drop)
    notes = [f"Removed {len(removed_titles)} mid-quote running header(s)"]
    return new_text, notes, len(removed_titles)


def _is_compound_prefix(left_word: str) -> bool:
    return left_word.lower() in COMPOUND_HYPHEN_PREFIXES


def apply_join_line_break_hyphens(wikitext: str) -> tuple[str, list[str], int]:
    """
    Rejoins soft-wrapped line-break hyphens across `\\n` and across `{{page|...}}`
    while skipping real compound words via COMPOUND_HYPHEN_PREFIXES.
    Across `{{page|...}}`, keeps the page marker inline (`defile{{page|...}}ment`)
    matching bahai.works mid-word page break convention.
    """
    count = 0

    page_hyphen_re = re.compile(
        r"([A-Za-zÁáÍíÚúḤḥṢṣṬṭḌḍẒẓ’']{2,})-[ \t]*\r?\n[ \t]*"
        r"(\{\{\s*(?:page|seite|p|swpage|bwpage)\b[^}\n]+\}\})[ \t]*\r?\n[ \t]*"
        r"([a-záíúḥṣṭḍẓ]{2,})"
    )

    def _join_page_hyphen(m: re.Match) -> str:
        nonlocal count
        left, tag, right = m.group(1), m.group(2), m.group(3)
        if _is_compound_prefix(left):
            return m.group(0)
        count += 1
        return f"{left}{tag}{right}"

    text = page_hyphen_re.sub(_join_page_hyphen, wikitext)

    nl_hyphen_re = re.compile(
        r"([A-Za-zÁáÍíÚúḤḥṢṣṬṭḌḍẒẓ’']{2,})-[ \t]*\r?\n[ \t]*([a-záíúḥṣṭḍẓ]{2,})"
    )

    def _join_nl_hyphen(m: re.Match) -> str:
        nonlocal count
        left, right = m.group(1), m.group(2)
        if _is_compound_prefix(left):
            return m.group(0)
        count += 1
        return f"{left}{right}"

    text = nl_hyphen_re.sub(_join_nl_hyphen, text)
    notes = [f"Rejoined {count} line-break hyphen(s)"] if count else []
    return text, notes, count


def apply_fix_fused_page_tags(wikitext: str) -> tuple[str, list[str], int]:
    """
    Tier 1 SAFE spacing fix: ONLY inserts a space after `{{page|...}}` when preceded
    by sentence/clause punctuation (`[.,;:!?]`) with zero whitespace on BOTH sides.
    Letter-to-letter `word{{page|...}}word` is left untouched in Tier 1 (to protect
    mid-word page breaks like `defile{{page|...}}ment`) and routed to Tier 2.
    """
    pat = re.compile(
        r"([.,;:!?])(\{\{\s*(?:page|seite|p|swpage|bwpage)\b[^}\n]+\}\})([A-Za-z0-9])",
        re.IGNORECASE,
    )
    new_text, n = pat.subn(r"\1\2 \3", wikitext)
    notes = [f"Fixed {n} punctuation-fused {{{{page|...}}}} tag(s)"] if n else []
    return new_text, notes, n


def _is_structural_or_protected_line(stripped: str) -> bool:
    if not stripped:
        return True
    if stripped[0] in ("=", "*", "#", ";", ":", "|", "!", "{", "}"):
        return True
    if stripped.startswith(("[[Category:", "<br", "<div", "</div", "<poem", "</poem", "<ref", "</ref", "<center", "</center", "<pdf", "----")):
        return True
    if _PAGE_TAG_RE.search(stripped) and _PAGE_TAG_RE.sub("", stripped).strip() == "":
        return True
    if _AUTHOR_START_RE.match(stripped):
        return True
    return False


def apply_unwrap_hard_newlines(wikitext: str) -> tuple[str, list[str], int]:
    """
    Unwraps hard-wrapped single `\\n` inside prose paragraphs while strictly preserving
    blank-line `\\n\\n` breaks, multi-line templates (`{{header}}`), headings, lists,
    tables, HTML block tags, `{{page|...}}` lines, and standalone citation lines.
    """
    lines = wikitext.splitlines()
    out: list[str] = []
    unwrapped = 0
    in_template_depth = 0
    in_poem = False

    for line in lines:
        s = line.strip()

        if re.search(r"<poem\b", s, re.IGNORECASE):
            in_poem = True
        if re.search(r"</poem>", s, re.IGNORECASE):
            in_poem = False

        # Track multi-line template blocks (e.g. {{header ... }})
        opens = line.count("{{")
        closes = line.count("}}")
        was_in_tmpl = in_template_depth > 0
        in_template_depth = max(0, in_template_depth + opens - closes)

        if (
            not out
            or in_poem
            or was_in_tmpl
            or in_template_depth > 0
            or _is_structural_or_protected_line(s)
            or _is_structural_or_protected_line(out[-1].strip())
        ):
            out.append(line)
            continue

        # Also avoid joining if previous line ends with a <br> or a hyphen (compound)
        prev_s = out[-1].rstrip()
        if re.search(r"<br\s*/?>$", prev_s, re.IGNORECASE) or prev_s.endswith("-"):
            out.append(line)
            continue

        out[-1] = prev_s + " " + s
        unwrapped += 1

    if not unwrapped:
        return wikitext, [], 0

    trailing_nl = "\n" if wikitext.endswith("\n") else ""
    new_text = "\n".join(out) + trailing_nl
    notes = [f"Unwrapped {unwrapped} hard-wrapped prose newline(s)"]
    return new_text, notes, unwrapped


def apply_fix_malformed_templates(wikitext: str) -> tuple[str, list[str], int]:
    """
    Syntax-only repair for unclosed/single-brace `{{page|...}`, `{{o|...}`, and `{{u|...}`
    templates (reusing `18_wiki_surgeon.py` brace rules with zero typography changes).
    """
    notes: list[str] = []
    total = 0
    text = wikitext

    text, n = re.subn(
        r"(\{\{\s*(?:page|seite|p|swpage|bwpage|o|u)\s*\|[^\n{}]+)\}(?!\})",
        r"\1}}",
        text,
        flags=re.IGNORECASE,
    )
    if n:
        total += n
        notes.append(f"Closed {n} single-brace template(s)")

    text, n = re.subn(
        r"(?<!\{)\{(\s*(?:page|seite|p|swpage|bwpage|o|u)\s*\|[^\n{}]+\}\})",
        r"{\1",
        text,
        flags=re.IGNORECASE,
    )
    if n:
        total += n
        notes.append(f"Fixed {n} single-open-brace template(s)")

    text, n = re.subn(
        r"(\{\{\s*(?:page|seite|p|swpage|bwpage)\s*\|[^\n{}]+?)(?=\r?\n)",
        r"\1}}",
        text,
        flags=re.IGNORECASE,
    )
    if n:
        total += n
        notes.append(f"Closed {n} EOL-unclosed page template(s)")

    return text, notes, total


def apply_rejoin_mid_paragraph_page_seams(wikitext: str) -> tuple[str, list[str], int]:
    """
    Tier 1 repair for HTML/MediaWiki block-splitting `{{page|...}}` seams:
    premature `</blockquote>`, `</blockquote>...<blockquote>`, mid-sentence `\\n\\n`, and lost `:` indents.
    """
    from src.page_seam_rejoiner import rejoin_mid_paragraph_page_seams
    new_wt, notes, _, cnt = rejoin_mid_paragraph_page_seams(wikitext)
    return new_wt, notes, cnt


TIER1_RULES: dict[str, tuple[str, Any]] = {
    "remove_mid_quote_headers": (
        "1. Remove mid-quote running headers (`== ... ==` after `{{page|...}}`)",
        apply_remove_mid_quote_headers,
    ),
    "join_line_break_hyphens": (
        "2. Rejoin line-break hyphens (protects compound words & keeps mid-word `{{page|...}}`)",
        apply_join_line_break_hyphens,
    ),
    "fix_fused_page_tags": (
        "3. Fix punctuation-fused `{{page|...}}` (`[.,;:!?]{{page|...}}word` only)",
        apply_fix_fused_page_tags,
    ),
    "rejoin_mid_paragraph_page_seams": (
        "4. Rejoin mid-paragraph `{{page|...}}` splits (premature `</blockquote>`, `\\n\\n` & `:` indents)",
        apply_rejoin_mid_paragraph_page_seams,
    ),
    "unwrap_hard_newlines": (
        "5. Unwrap hard single newlines inside prose paragraphs",
        apply_unwrap_hard_newlines,
    ),
    "fix_malformed_templates": (
        "6. Fix malformed `{{page|...}` / `{{o|...}` / `{{u|...}` braces (syntax-only)",
        apply_fix_malformed_templates,
    ),
}


def run_tier1_cleanup(wikitext: str, enabled_rules: list[str]) -> tuple[str, list[str], dict[str, int]]:
    curr = wikitext
    all_notes: list[str] = []
    counts: dict[str, int] = {}
    for key in enabled_rules:
        if key in TIER1_RULES:
            _, fn = TIER1_RULES[key]
            curr, notes, cnt = fn(curr)
            all_notes.extend(notes)
            counts[key] = cnt
    return curr, all_notes, counts


# ==============================================================================
# 4. DEFECT SCANNER & DIFF HELPERS
# ==============================================================================

_LETTER_FUSED_PAGE_RE = re.compile(
    r"[A-Za-zÁáÍíÚúḤḥṢṣṬṭḌḍẒẓ’']\{\{\s*(?:page|seite|p|swpage|bwpage)\b[^}\n]+\}\}[A-Za-zÁáÍíÚúḤḥṢṣṬṭḌḍẒẓ]",
    re.IGNORECASE,
)
_IBID_RE = re.compile(r"\bIbid\.?", re.IGNORECASE)
_OCR_SUSPECT_RE = re.compile(
    r"(?:[a-z]{3,}\.\s*\r?\n\s*[a-z]{2,}|\.\s*qtd\.\s+in\b)",
)


def _count_citation_styles(wikitext: str) -> tuple[int, int, int]:
    """
    Returns (indented_italic_or_paren_count, bare_unindented_citation_count, inconsistent_count).
    If a page mixes indented citations (`:''...''` / `:(...)`) with bare unindented
    author citation lines, inconsistent_count equals the bare count.
    """
    indented = 0
    bare = 0
    for line in wikitext.splitlines():
        s = line.strip()
        if not s or len(s) > 320:
            continue
        if re.match(r"^:+\s*(?:''|\()", s):
            indented += 1
        elif not s.startswith(":") and _AUTHOR_START_RE.match(s) and not re.match(r"^\d+\.\s", s):
            if "," in s or re.search(r"\b\d{1,4}\b", s):
                bare += 1
    inconsistent = bare if (indented > 0 and bare > 0) else 0
    return indented, bare, inconsistent


def scan_wikitext_defects(wikitext: str) -> dict[str, int]:
    """Runs all Tier 1 & Tier 2 detectors (read-only) and returns per-page defect counts."""
    if not wikitext:
        return {
            "mid_quote_headers": 0,
            "mid_para_page_splits": 0,
            "broken_hyphens": 0,
            "fused_page_tags": 0,
            "letter_fused_page_tags": 0,
            "hard_wraps": 0,
            "malformed_templates": 0,
            "ibid_count": 0,
            "inconsistent_citations": 0,
            "ocr_suspects": 0,
            "total_defects": 0,
        }

    _, _, c_headers = apply_remove_mid_quote_headers(wikitext)
    _, _, c_seams = apply_rejoin_mid_paragraph_page_seams(wikitext)
    _, _, c_hyphens = apply_join_line_break_hyphens(wikitext)
    _, _, c_fused = apply_fix_fused_page_tags(wikitext)
    _, _, c_wraps = apply_unwrap_hard_newlines(wikitext)
    _, _, c_tmpls = apply_fix_malformed_templates(wikitext)

    c_letter_fused = len(_LETTER_FUSED_PAGE_RE.findall(wikitext))
    c_ibid = len(_IBID_RE.findall(wikitext))
    _, _, c_incons_cit = _count_citation_styles(wikitext)
    c_ocr = len(_OCR_SUSPECT_RE.findall(wikitext))

    total = (
        c_headers + c_seams + c_hyphens + c_fused + c_letter_fused
        + c_wraps + c_tmpls + c_ibid + c_incons_cit + c_ocr
    )
    return {
        "mid_quote_headers": c_headers,
        "mid_para_page_splits": c_seams,
        "broken_hyphens": c_hyphens,
        "fused_page_tags": c_fused,
        "letter_fused_page_tags": c_letter_fused,
        "hard_wraps": c_wraps,
        "malformed_templates": c_tmpls,
        "ibid_count": c_ibid,
        "inconsistent_citations": c_incons_cit,
        "ocr_suspects": c_ocr,
        "total_defects": total,
    }


def build_compact_diff_preview(old_text: str, new_text: str, max_items: int = 8) -> list[dict[str, Any]]:
    """Returns compact changed-line pairs using SequenceMatcher so line shifts stay aligned."""
    old_lines = old_text.splitlines()
    new_lines = new_text.splitlines()
    sm = difflib.SequenceMatcher(None, old_lines, new_lines)
    diffs: list[dict[str, Any]] = []
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            continue
        before_s = " ↵ ".join(old_lines[i1:i2])[:260]
        after_s = " ↵ ".join(new_lines[j1:j2])[:260]
        diffs.append({"line": i1 + 1, "op": tag, "before": before_s, "after": after_s})
        if len(diffs) >= max_items:
            break
    return diffs


def build_unified_diff(old_text: str, new_text: str, title: str = "page", context_lines: int = 2) -> str:
    return "\n".join(
        difflib.unified_diff(
            old_text.splitlines(),
            new_text.splitlines(),
            fromfile=f"{title} (live)",
            tofile=f"{title} (cleaned)",
            n=context_lines,
            lineterm="",
        )
    )


# ==============================================================================
# 5. TIER 2: WINDOW EXTRACTION, PACKED GEMINI PATCHER & SAFETY GUARDRAILS
# ==============================================================================

def _is_citation_line(stripped: str) -> bool:
    if not stripped or len(stripped) > 320:
        return False
    if re.match(r"^:+\s*(?:''|\()", stripped):
        return True
    if not stripped.startswith(":") and _AUTHOR_START_RE.match(stripped) and not re.match(r"^\d+\.\s", stripped):
        if "," in stripped or re.search(r"\b\d{1,4}\b", stripped):
            return True
    return False


def _is_section_boundary_heading(stripped: str) -> bool:
    """
    Returns True only for true section-level headings (`== ... ==` or `=== ... ===`)
    that are NOT numbered extract-item headings (`===={{o|1172}} ...====`).
    """
    m = _HEADING_LINE_RE.match(stripped)
    if not m:
        return False
    hashes, title = m.group(1), m.group(2)
    if len(hashes) >= 4:
        return False
    if re.search(r"\{\{\s*o\s*\|", title, re.IGNORECASE):
        return False
    return True


def _collect_preceding_citations(
    lines: list[str], target_line_idx: int, max_cits: int = 3
) -> tuple[list[str], bool]:
    """
    Walks backwards from `target_line_idx` to collect up to `max_cits` preceding
    citation lines and checks whether a section-level heading separates `target_line_idx`
    from the immediately preceding citation line.
    """
    prev_cits: list[str] = []
    crosses_heading = False
    saw_heading_before_first_cit = False

    for idx in range(target_line_idx - 1, -1, -1):
        s = lines[idx].strip()
        if not s:
            continue
        if _is_section_boundary_heading(s):
            if not prev_cits:
                saw_heading_before_first_cit = True
            continue
        if _is_citation_line(s):
            if not prev_cits and saw_heading_before_first_cit:
                crosses_heading = True
            prev_cits.append(s)
            if len(prev_cits) >= max_cits:
                break

    prev_cits.reverse()
    return prev_cits, crosses_heading


def extract_tier2_windows(
    title: str,
    wikitext: str,
    categories: list[str],
    window_radius: int = 320,
    max_windows_per_page: int = 25,
    coalesce_gap: int = 80,
) -> list[dict[str, Any]]:
    """
    Extracts targeted local windows for Tier 2 surgical Gemini patching:
      - 'ibid': `Ibid.` citations with 1-3 preceding citation lines & heading-cross flag
      - 'citation_format': unindented / inconsistent citation lines
      - 'ocr_punctuation': OCR period/newline or `. qtd. in` suspects
      - 'fused_page_word': letter-to-letter `word{{page|...}}word` (disambiguated from mid-word breaks)
    Nearby anchors within `coalesce_gap` chars are merged into a single atomic window
    so multiple defects on the same line (e.g. `citation_format` + `ocr_punctuation`)
    are repaired together without overlapping-patch collisions.
    """
    if not wikitext:
        return []

    raw_anchors: list[dict[str, Any]] = []
    lines = wikitext.splitlines(keepends=True)
    line_offsets: list[int] = []
    pos = 0
    for ln in lines:
        line_offsets.append(pos)
        pos += len(ln)

    if "ibid" in categories:
        for i, ln in enumerate(lines):
            if _IBID_RE.search(ln):
                prev_cits, crosses_heading = _collect_preceding_citations(lines, i, max_cits=3)
                raw_anchors.append({
                    "category": "ibid",
                    "char_pos": line_offsets[i],
                    "preceding_citations": prev_cits,
                    "crosses_heading": crosses_heading,
                })

    if "citation_format" in categories:
        indented_cnt, bare_cnt, _ = _count_citation_styles(wikitext)
        if bare_cnt > 0:
            for i, ln in enumerate(lines):
                s = ln.strip()
                if (
                    s
                    and not s.startswith(":")
                    and _AUTHOR_START_RE.match(s)
                    and not re.match(r"^\d+\.\s", s)
                    and len(s) <= 320
                    and ("," in s or re.search(r"\b\d{1,4}\b", s))
                ):
                    raw_anchors.append({
                        "category": "citation_format",
                        "char_pos": line_offsets[i],
                        "preceding_citations": [],
                        "crosses_heading": False,
                        "page_has_indented": indented_cnt > 0,
                    })

    if "ocr_punctuation" in categories:
        for m in _OCR_SUSPECT_RE.finditer(wikitext):
            raw_anchors.append({
                "category": "ocr_punctuation",
                "char_pos": m.start(),
                "preceding_citations": [],
                "crosses_heading": False,
            })

    if "fused_page_word" in categories:
        for m in _LETTER_FUSED_PAGE_RE.finditer(wikitext):
            raw_anchors.append({
                "category": "fused_page_word",
                "char_pos": m.start(),
                "preceding_citations": [],
                "crosses_heading": False,
            })

    if not raw_anchors:
        return []

    raw_anchors.sort(key=lambda a: a["char_pos"])

    # Coalesce same-line / immediately adjacent anchors (e.g. citation_format + ocr_punctuation)
    # while keeping each `ibid` anchor separate so its exact heading-boundary & preceding citations stay intact.
    clusters: list[list[dict[str, Any]]] = []
    for anc in raw_anchors:
        if (
            clusters
            and anc["category"] != "ibid"
            and all(a["category"] != "ibid" for a in clusters[-1])
            and (anc["char_pos"] - clusters[-1][-1]["char_pos"]) <= coalesce_gap
        ):
            clusters[-1].append(anc)
        else:
            clusters.append([anc])

    windows: list[dict[str, Any]] = []
    for cluster in clusters[:max_windows_per_page]:
        min_pos = cluster[0]["char_pos"]
        max_pos = cluster[-1]["char_pos"]
        start = max(0, min_pos - window_radius)
        end = min(len(wikitext), max_pos + window_radius)
        cats = list(dict.fromkeys(a["category"] for a in cluster))
        prev_cits: list[str] = []
        for a in cluster:
            for pc in a.get("preceding_citations") or []:
                if pc not in prev_cits:
                    prev_cits.append(pc)
        windows.append({
            "title": title,
            "category": "+".join(cats),
            "char_pos": min_pos,
            "window": wikitext[start:end],
            "preceding_citations": prev_cits[-3:],
            "crosses_heading": any(a.get("crosses_heading") for a in cluster),
        })

    return windows


def validate_patch_safety(wikitext: str, find_str: str, replace_str: str) -> tuple[bool, str]:
    """
    Hard guardrails for surgical LLM patches:
      1. `find_str` must be non-empty and differ from `replace_str`.
      2. `find_str` must occur EXACTLY ONCE in `wikitext`.
      3. Every `{{page|...}}` template inside `find_str` must remain character-for-character
         identical in `replace_str` (never alter `file=` filenames or page numbers).
    """
    if not find_str:
        return False, "EMPTY_FIND"
    if find_str == replace_str:
        return False, "NO_OP"

    occ = wikitext.count(find_str)
    if occ == 0:
        return False, "HALLUCINATED_FIND (0 matches)"
    if occ > 1:
        return False, f"AMBIGUOUS ({occ} matches)"

    old_page_tags = _PAGE_TAG_RE.findall(find_str)
    new_page_tags = _PAGE_TAG_RE.findall(replace_str)
    if old_page_tags != new_page_tags:
        return False, "PAGE_TAG_MODIFIED"

    return True, "OK"


def apply_surgical_patches_to_wikitext(
    wikitext: str, patches: list[dict[str, str]]
) -> tuple[str, list[str], list[str]]:
    """
    Applies a list of approved surgical patches sequentially to a single page's wikitext.
    Each patch dict must have `find`, `replace`, and optional `summary`.
    Returns `(new_wikitext, applied_summaries, error_messages)`.
    """
    curr = wikitext
    applied: list[str] = []
    errors: list[str] = []

    for p in patches:
        find_s = str(p.get("find") or "")
        rep_s = str(p.get("replace") or "")
        summ = str(p.get("summary") or "Surgical compilation fix").strip()

        ok, reason = validate_patch_safety(curr, find_s, rep_s)
        if not ok:
            if reason == "HALLUCINATED_FIND (0 matches)" and find_s and wikitext.count(find_s) == 1:
                reason = "OVERLAPPING_PATCH (earlier patch on this page already edited this region)"
            errors.append(f"Skipped patch ({summ}): {reason}")
            continue

        curr = curr.replace(find_s, rep_s, 1)
        applied.append(summ)

    return curr, applied, errors


def _build_tier2_prompt(
    items_chunk: list[dict[str, Any]],
    ibid_mode: str,
    ibid_template: str,
    citation_style: str,
) -> str:
    payload_json = json.dumps(
        [
            {
                "id": it["id"],
                "title": it["title"],
                "category": it["category"],
                "crosses_heading": bool(it.get("crosses_heading", False)),
                "preceding_citations": it.get("preceding_citations", []),
                "window": it["window"],
            }
            for it in items_chunk
        ],
        ensure_ascii=False,
        indent=2,
    )

    if ibid_mode == "inline":
        ibid_rule = (
            "For `ibid` items: replace `Ibid.` inline with the exact resolved source "
            "(Case A: if author & date are already on the line, replace ONLY `Ibid.` with the compilation/book name; "
            "Case B: if full `(Ibid.)`, replace with the preceding extract's author + work + date)."
        )
    else:
        ibid_rule = (
            f"For `ibid` items: replace `Ibid.` with `{ibid_template}` where RESOLVED_SOURCE is the exact resolved "
            "citation from `preceding_citations` (Case A: if author & date are already present on the line, put ONLY "
            "the resolved compilation/book title inside the template; Case B: if full `(Ibid.)`, put the resolved "
            "author/work/date inside the template). Keep any page number (e.g. `, p. 42`) preserved cleanly."
        )

    return f"""You are a surgical MediaWiki compilation cleanup assistant for Bahai.works.
Below is a JSON array of {len(items_chunk)} items. Each item has a local `window` of raw MediaWiki wikitext from `title`, a `category`, and (for `ibid`) `preceding_citations` and `crosses_heading`.

CATEGORIES & RULES:
1. `ibid`: {ibid_rule}
   - If `crosses_heading` is true, OR `preceding_citations` is empty, OR the antecedent is ambiguous, do NOT guess: set `"confidence": "LOW"` (or `"SKIP"` with empty find/replace).
2. `citation_format`: Standardize bare unindented attribution lines to `{citation_style}` on a single clean line immediately after the extract. If the line is already wrapped in `''...''` without a leading `:`, only prepend `:` (never double-italicize into `:''''...''''`). Do NOT touch quote body text.
3. `ocr_punctuation`: Fix indisputable OCR punctuation/garble inside quotes (e.g. period instead of comma before lowercase continuation `marriage.\\nand`, `Bahá’u’lláh. qtd. in`).
4. `fused_page_word`: Distinguish two genuinely fused words across `{{{{page|...}}}}` (e.g. `modern{{{{page|...}}}}dance` -> `modern{{{{page|...}}}} dance`) from an intentional mid-word page break (e.g. `defile{{{{page|...}}}}ment` -> `"confidence": "SKIP"`, leave untouched!).

STRICT GUARDRAILS:
- `find` MUST be an exact, character-for-character substring copied verbatim from `window` (30–140 chars so it is 100% unique on the page).
- NEVER alter any `{{{{page|...}}}}` template's parameters, `file=` filename, or page number.
- NEVER modernize archaic English (`hath`, `thee`, `behooveth`) or British spellings (`honour`, `flavours`), and NEVER alter original apostrophes/diacritics.
- NEVER collapse `"Postscript written by the Guardian to a letter written on his behalf..."` into `"written on behalf of Shoghi Effendi"`, and NEVER strip `"on behalf of"` from secretary letters.
- If no repair is warranted, set `"confidence": "SKIP"` and `"find": ""`, `"replace": ""`.

INPUT ITEMS:
{payload_json}

Return ONLY a valid JSON array of objects with these exact keys:
[
  {{
    "id": 0,
    "find": "exact substring from window",
    "replace": "surgically repaired substring",
    "category": "ibid" | "citation_format" | "ocr_punctuation" | "fused_page_word",
    "confidence": "HIGH" | "MEDIUM" | "LOW" | "SKIP",
    "summary": "Brief 5-10 word edit summary"
  }}
]"""


def propose_compilation_llm_patches_packed(
    items_chunk: list[dict[str, Any]],
    ibid_mode: str = "template",
    ibid_template: str = "{{ibid|RESOLVED_SOURCE}}",
    citation_style: str = ":''...''",
) -> dict[int, dict[str, Any]]:
    """
    Packs multiple local wikitext windows into a SINGLE Gemini call and returns
    a dict mapping item `id` -> {"find", "replace", "category", "confidence", "summary"}.
    """
    if not items_chunk:
        return {}

    client = get_gemini_client(timeout_ms=180_000)
    prompt = _build_tier2_prompt(items_chunk, ibid_mode, ibid_template, citation_style)

    try:
        resp = client.models.generate_content(
            model=MODEL_NAME,
            contents=prompt,
            config=types.GenerateContentConfig(safety_settings=BLOCK_NONE_SAFETY_SETTINGS),
        )
        parsed = json_repair.loads(resp.text or "")
        if isinstance(parsed, dict) and "items" in parsed:
            parsed = parsed["items"]
        if not isinstance(parsed, list):
            return {
                it["id"]: {
                    "confidence": "ERROR",
                    "category": it["category"],
                    "summary": "Invalid JSON array from LLM",
                    "find": "",
                    "replace": "",
                }
                for it in items_chunk
            }

        out: dict[int, dict[str, Any]] = {}
        for obj in parsed:
            if not isinstance(obj, dict) or "id" not in obj:
                continue
            try:
                item_id = int(obj["id"])
            except (ValueError, TypeError):
                continue
            out[item_id] = {
                "find": str(obj.get("find", "")),
                "replace": str(obj.get("replace", "")),
                "category": str(obj.get("category", "")),
                "confidence": str(obj.get("confidence", "MEDIUM")).upper(),
                "summary": str(obj.get("summary", "Bot: Surgical compilation cleanup")),
            }
        return out
    except Exception as e:
        check_fatal_rate_limit(e)
        if "504" in str(e) and len(items_chunk) > 1:
            mid = len(items_chunk) // 2
            res: dict[int, dict[str, Any]] = {}
            res.update(
                propose_compilation_llm_patches_packed(
                    items_chunk[:mid],
                    ibid_mode=ibid_mode,
                    ibid_template=ibid_template,
                    citation_style=citation_style,
                )
            )
            res.update(
                propose_compilation_llm_patches_packed(
                    items_chunk[mid:],
                    ibid_mode=ibid_mode,
                    ibid_template=ibid_template,
                    citation_style=citation_style,
                )
            )
            return res
        return {
            it["id"]: {
                "confidence": "ERROR",
                "category": it["category"],
                "summary": f"LLM Error: {e}",
                "find": "",
                "replace": "",
            }
            for it in items_chunk
        }


# ==============================================================================
# 6. ASYNC GEMINI BATCH API (50% OFF) — SUBMIT, POLL, LOAD & PERSIST
# ==============================================================================

BATCH_JOBS_STATE_PATH: Path = BASE_DIR / "compilation_batch_jobs.json"


def _parse_packed_response_text(resp_text: str) -> dict[int, dict[str, Any]]:
    """Parses a packed Gemini JSON array response into `{item_id: patch_dict}`."""
    parsed = json_repair.loads(resp_text or "")
    if isinstance(parsed, dict) and "items" in parsed:
        parsed = parsed["items"]
    if not isinstance(parsed, list):
        return {}
    out: dict[int, dict[str, Any]] = {}
    for obj in parsed:
        if not isinstance(obj, dict) or "id" not in obj:
            continue
        try:
            item_id = int(obj["id"])
        except (ValueError, TypeError):
            continue
        out[item_id] = {
            "find": str(obj.get("find", "")),
            "replace": str(obj.get("replace", "")),
            "category": str(obj.get("category", "")),
            "confidence": str(obj.get("confidence", "MEDIUM")).upper(),
            "summary": str(obj.get("summary", "Bot: Surgical compilation cleanup")),
        }
    return out


def load_batch_job_registry(state_path: Path = BATCH_JOBS_STATE_PATH) -> list[dict[str, Any]]:
    if not state_path.exists():
        return []
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def save_batch_job_registry(jobs: list[dict[str, Any]], state_path: Path = BATCH_JOBS_STATE_PATH) -> None:
    state_path.write_text(json.dumps(jobs, ensure_ascii=False, indent=2), encoding="utf-8")


def submit_compilation_batch_job(
    prepared_windows: list[dict[str, Any]],
    pack_size: int = 5,
    ibid_mode: str = "template",
    ibid_template: str = "{{ibid|RESOLVED_SOURCE}}",
    citation_style: str = ":''...''",
    display_name: str | None = None,
    state_path: Path = BATCH_JOBS_STATE_PATH,
) -> dict[str, Any]:
    """
    Submits packed Tier 2 prompts as an asynchronous Gemini Batch API job (50% discount)
    using `types.InlinedRequest` and persists job metadata + windows locally so results
    can be polled and loaded later even across Streamlit restarts.
    """
    if not prepared_windows:
        raise ValueError("No Tier 2 windows provided for batch submission.")

    chunks = [prepared_windows[i : i + pack_size] for i in range(0, len(prepared_windows), pack_size)]
    inlined_reqs = [
        types.InlinedRequest(
            contents=_build_tier2_prompt(ch, ibid_mode, ibid_template, citation_style),
            config=types.GenerateContentConfig(safety_settings=BLOCK_NONE_SAFETY_SETTINGS),
        )
        for ch in chunks
    ]

    ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    label = display_name or f"compilation-cleaner-{ts}"

    client = get_gemini_client(timeout_ms=180_000)
    job = client.batches.create(
        model=MODEL_NAME,
        src=inlined_reqs,
        config=types.CreateBatchJobConfig(display_name=label),
    )

    state_str = getattr(job.state, "name", str(job.state))
    record: dict[str, Any] = {
        "job_name": job.name,
        "display_name": label,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "state": state_str,
        "model": MODEL_NAME,
        "window_count": len(prepared_windows),
        "chunk_count": len(chunks),
        "titles": sorted({w["title"] for w in prepared_windows}),
        "prepared": prepared_windows,
    }
    registry = load_batch_job_registry(state_path)
    registry.insert(0, record)
    save_batch_job_registry(registry, state_path)
    return record


def refresh_compilation_batch_job(
    job_name: str,
    state_path: Path = BATCH_JOBS_STATE_PATH,
) -> tuple[str, dict[int, dict[str, Any]], str | None]:
    """
    Polls a Gemini Batch API job, updates its persisted state, and if succeeded
    parses all returned responses into `{item_id: patch_dict}`.
    Returns `(state_str, patches_by_id, error_msg)`.
    """
    client = get_gemini_client(timeout_ms=120_000)
    job = client.batches.get(name=job_name)
    state_str = getattr(job.state, "name", str(job.state))
    err_msg = str(job.error) if getattr(job, "error", None) else None

    registry = load_batch_job_registry(state_path)
    for rec in registry:
        if rec.get("job_name") == job_name:
            rec["state"] = state_str
            rec["updated_at"] = datetime.now(timezone.utc).isoformat()
            break
    save_batch_job_registry(registry, state_path)

    patches_by_id: dict[int, dict[str, Any]] = {}
    if state_str not in ("JOB_STATE_SUCCEEDED", "JOB_STATE_PARTIALLY_SUCCEEDED"):
        return state_str, patches_by_id, err_msg

    dest = getattr(job, "dest", None)
    if dest is None:
        return state_str, patches_by_id, err_msg or "Batch job returned no destination payload."

    inlined_resps = getattr(dest, "inlined_responses", None) or []
    for ir in inlined_resps:
        resp_obj = getattr(ir, "response", None)
        if resp_obj is None:
            continue
        resp_text = getattr(resp_obj, "text", None) or ""
        if resp_text:
            patches_by_id.update(_parse_packed_response_text(resp_text))

    # Fallback if Gemini stored output in a result file instead of inline
    dest_file = getattr(dest, "file_name", None)
    if not patches_by_id and dest_file:
        raw_bytes = client.files.download(file=dest_file)
        for line in raw_bytes.decode("utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
                cands = ((obj.get("response") or {}).get("candidates")) or []
                parts = ((cands[0].get("content") or {}).get("parts")) if cands else []
                txt = "".join(str(p.get("text", "")) for p in parts if isinstance(p, dict))
                if txt:
                    patches_by_id.update(_parse_packed_response_text(txt))
            except Exception:
                continue

    return state_str, patches_by_id, err_msg


def cancel_compilation_batch_job(job_name: str, state_path: Path = BATCH_JOBS_STATE_PATH) -> str:
    client = get_gemini_client(timeout_ms=60_000)
    client.batches.cancel(name=job_name)
    registry = load_batch_job_registry(state_path)
    for rec in registry:
        if rec.get("job_name") == job_name:
            rec["state"] = "JOB_STATE_CANCELLED"
            break
    save_batch_job_registry(registry, state_path)
    return "JOB_STATE_CANCELLED"


def build_tier2_proposal_rows(
    prepared: list[dict[str, Any]],
    patches_by_id: dict[int, dict[str, Any]],
    wt_map: dict[str, str],
) -> list[dict[str, Any]]:
    """
    Validates raw LLM patches against live wikitext and builds the standardized
    approval-queue rows for Tab 3 (shared by Interactive and Async Batch modes).
    """
    rows: list[dict[str, Any]] = []
    for item in prepared:
        pid = item["id"]
        t = item["title"]
        raw_wt = wt_map.get(t, "")
        patch = patches_by_id.get(
            pid,
            {"confidence": "ERROR", "category": item["category"], "summary": "Missing from LLM response", "find": "", "replace": ""},
        )
        find_s = patch.get("find", "")
        rep_s = patch.get("replace", "")
        conf = patch.get("confidence", "SKIP")

        if "ibid" in str(item["category"]) and item.get("crosses_heading") and conf == "HIGH":
            conf = "LOW"

        if conf not in ("SKIP", "ERROR"):
            ok, reason = validate_patch_safety(raw_wt, find_s, rep_s)
            if not ok:
                conf = reason
        else:
            ok = False

        rows.append({
            "Approve": bool(ok and conf == "HIGH"),
            "Title": t,
            "Category": patch.get("category") or item["category"],
            "Confidence": conf,
            "Crosses Heading": bool(item.get("crosses_heading", False)),
            "Find (Exact)": find_s,
            "Replace (Surgical)": rep_s,
            "Summary": patch.get("summary", ""),
            "_preceding_citations": item.get("preceding_citations", []),
        })
    return rows










