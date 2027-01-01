import difflib
import re
from typing import Any
from urllib.parse import quote

from src.compilation_cleaner import (
    build_compact_diff_preview,
    build_unified_diff,
    discover_compilation_pages,
    is_pdf_wrapper_page,
)

# ==============================================================================
# 1. CONSTANTS & PRESET ROSTERS
# ==============================================================================

ANTIPODES_ROOT = "Messages to the Antipodes"
ANTIPODES_PILOT_PAGE = "Messages to the Antipodes/1922"

CORRESPONDENCE_PRESET_PREFIXES: list[str] = [
    "Messages to the Antipodes/",
    "Unfolding Destiny/",
]

SECONDARY_QUICK_FIX_TITLES: list[str] = [
    "MUHJ63-86/151/Comments on the Bahá’í Attitude toward Material Suffering",
    "MUHJ63-86/152/Release of a Compilation on Opposition",
    "MUHJ63-86/158/A Plan for International Collaboration in Traveling Teaching",
    "MUHJ63-86/280/Comments on Aspects of the Seven Year Plan",
    "To the Peoples of the World/Part Two: Annotations",
    "MUHJ86-01/161/Pioneer Needs for the Three Year Plan",
]

FRONT_BACK_MATTER_SLUGS: frozenset[str] = frozenset({
    "introduction",
    "preface",
    "foreword",
    "acknowledgements",
    "acknowledgments",
    "glossary",
    "index",
    "indexes",
    "biographical notes",
    "biographies",
    "contents",
})

_PAGE_TAG_RE = re.compile(
    r"\{\{\s*(?:page|seite|p|swpage|bwpage)\b[^}\n]*\}\}",
    re.IGNORECASE,
)
_BOOK_PAGE_PARSE_RE = re.compile(
    r"\{\{\s*page\s*\|\s*([0-9ivxlcdm]+)\s*\|\s*file\s*=\s*([^|}\n]+?)\s*\|\s*page\s*=\s*(\d+)\s*\}\}",
    re.IGNORECASE,
)
_HEADER_BLOCK_RE = re.compile(
    r"\{\{header\b(?:[^{}]|\{\{[^}]*\}\})*\}\}",
    re.IGNORECASE | re.DOTALL,
)
_ACCESSCONTROL_RE = re.compile(
    r"<accesscontrol>.*?</accesscontrol>",
    re.IGNORECASE | re.DOTALL,
)
_HEADING_RE = re.compile(r"^(={2,6})\s*(.+?)\s*\1[ \t]*$")
_SUP_NUM_RE = re.compile(r"<sup>\s*(\d+)\s*</sup>", re.IGNORECASE)
_REF_OPEN_RE = re.compile(r"<ref(?:\s[^>]*)?>", re.IGNORECASE)
_REFLIST_RE = re.compile(r"(?:<references\s*/?>|\{\{\s*reflist\b)", re.IGNORECASE)
_TERMINAL_PUNCT_RE = re.compile(r"""[.!?:;…"”’'\)\]]\s*$""")


def is_front_or_back_matter(title: str) -> bool:
    slug = title.rsplit("/", 1)[-1].strip().replace("_", " ").lower()
    return slug in FRONT_BACK_MATTER_SLUGS


def parse_book_page_tags(wikitext: str) -> list[dict[str, Any]]:
    """Extracts all `{{page|LABEL|file=...|page=PDF_NUM}}` tags with positions."""
    tags: list[dict[str, Any]] = []
    for m in _BOOK_PAGE_PARSE_RE.finditer(wikitext):
        raw_lbl = m.group(1).strip()
        num_lbl = int(raw_lbl) if raw_lbl.isdigit() else None
        tags.append({
            "tag": m.group(0),
            "label": raw_lbl,
            "book_num": num_lbl,
            "file": m.group(2).strip(),
            "pdf_num": int(m.group(3)),
            "start": m.start(),
            "end": m.end(),
        })
    return tags


def detect_out_of_order_pages(wikitext: str) -> list[int]:
    """Returns integer book page numbers if they are not strictly increasing (+1/+N)."""
    nums = [t["book_num"] for t in parse_book_page_tags(wikitext) if t["book_num"] is not None]
    if len(nums) <= 1:
        return []
    for i in range(1, len(nums)):
        if nums[i] <= nums[i - 1]:
            return nums
    return []


# ==============================================================================
# 2. VOLUME PAGE-SPLICE UNSCRAMBLER (1939 <-> 1957 <-> Addendum <-> Index)
# ==============================================================================

def _split_prefix_body_footer(wikitext: str) -> tuple[str, str, str]:
    """Separates leading `<accesscontrol>`/`{{header}}`, main body, and trailing `__NOTOC__`."""
    rest = wikitext
    prefix_parts: list[str] = []

    m_acc = re.match(r"^\s*(<accesscontrol>.*?</accesscontrol>)\s*", rest, flags=re.IGNORECASE | re.DOTALL)
    if m_acc:
        prefix_parts.append(m_acc.group(1).strip())
        rest = rest[m_acc.end():]

    m_hdr = re.match(r"^\s*(\{\{header\b(?:[^{}]|\{\{[^}]*\}\})*\}\})\s*", rest, flags=re.IGNORECASE | re.DOTALL)
    if m_hdr:
        prefix_parts.append(m_hdr.group(1).strip())
        rest = rest[m_hdr.end():]

    footer = ""
    m_notoc = re.search(r"\s*(__NOTOC__)\s*$", rest, flags=re.IGNORECASE)
    if m_notoc:
        footer = "__NOTOC__"
        rest = rest[:m_notoc.start()]

    prefix = "\n".join(prefix_parts)
    return prefix, rest.strip(), footer


def _slice_by_book_pages(body: str) -> tuple[str, list[dict[str, Any]]]:
    """Splits `body` into `(pre_first_page_text, [{book_num, tag, content, full_slice}, ...])`."""
    tags = parse_book_page_tags(body)
    if not tags:
        return body, []
    pre = body[:tags[0]["start"]]
    slices: list[dict[str, Any]] = []
    for idx, t in enumerate(tags):
        end_pos = tags[idx + 1]["start"] if idx + 1 < len(tags) else len(body)
        content = body[t["end"]:end_pos]
        slices.append({
            "book_num": t["book_num"],
            "pdf_num": t["pdf_num"],
            "file": t["file"],
            "tag": t["tag"],
            "content": content,
            "full_slice": body[t["start"]:end_pos],
        })
    return pre, slices


def _join_page_slices(pre_text: str, ordered_slices: list[dict[str, Any]]) -> str:
    """Reassembles sorted `{{page|N|...}}` slices while preserving mid-sentence vs paragraph seams."""
    parts: list[str] = []
    if pre_text.strip():
        parts.append(pre_text.rstrip())

    for sl in ordered_slices:
        chunk = (sl["tag"] + sl["content"]).strip()
        if not parts:
            parts.append(chunk)
            continue
        prev = parts[-1].rstrip()
        after_tag = sl["content"].lstrip()
        prev_lines = [ln.strip() for ln in prev.splitlines() if ln.strip()]
        prose_tail = prev_lines[-1] if prev_lines else ""
        for idx in range(len(prev_lines) - 1, max(-1, len(prev_lines) - 10), -1):
            if prev_lines[idx].startswith("----"):
                prose_tail = prev_lines[idx - 1] if idx > 0 else ""
                break
        starts_new_block = (
            after_tag.startswith(("'''", "==", "{|"))
            or bool(re.match(r"^\d{1,2}\s+[A-Z][a-z]+\s+19\d{2}\b", after_tag))
        )
        mid_sentence = (
            bool(prose_tail)
            and not starts_new_block
            and not _TERMINAL_PUNCT_RE.search(re.sub(r"''+$", "", prose_tail))
        )
        sep = "\n" if mid_sentence else "\n\n"
        parts[-1] = prev + sep + chunk

    return "\n\n".join(parts).strip()


def unscramble_antipodes_volume(wt_map: dict[str, str]) -> tuple[dict[str, str], dict[str, list[str]]]:
    """
    Repairs the scrambled page blocks across `Messages to the Antipodes/1939`,
    `Messages to the Antipodes/1957`, `Addendum`, and `Index` without losing a single character:
      - Moves 1957 pages (book pages 441..466) out of `1939` into numerical order in `1957`.
      - Moves formatted `Addendum` (book page 467) into `Messages to the Antipodes/Addendum`.
      - Moves formatted `Index` (book pages 468..488) into `Messages to the Antipodes/Index`.
    """
    k39 = f"{ANTIPODES_ROOT}/1939"
    k57 = f"{ANTIPODES_ROOT}/1957"
    k_add = f"{ANTIPODES_ROOT}/Addendum"
    k_idx = f"{ANTIPODES_ROOT}/Index"

    updated = dict(wt_map)
    notes: dict[str, list[str]] = {}

    if k39 not in updated or k57 not in updated:
        return updated, notes

    t39 = updated[k39]
    t57 = updated[k57]
    p39_nums = [t["book_num"] for t in parse_book_page_tags(t39) if t["book_num"] is not None]
    p57_nums = [t["book_num"] for t in parse_book_page_tags(t57) if t["book_num"] is not None]

    has_1957_in_1939 = any(n >= 440 for n in p39_nums)
    has_backmatter_or_disorder_in_1957 = any(n >= 467 for n in p57_nums) or bool(detect_out_of_order_pages(t57))
    if not (has_1957_in_1939 or has_backmatter_or_disorder_in_1957):
        return updated, notes

    pref39, body39, foot39 = _split_prefix_body_footer(t39)
    pref57, body57, foot57 = _split_prefix_body_footer(t57)

    pre39, slices39 = _slice_by_book_pages(body39)
    pre57, slices57 = _slice_by_book_pages(body57)

    keep_39 = [s for s in slices39 if s["book_num"] is None or s["book_num"] < 440]
    moved_from_39 = [s for s in slices39 if s["book_num"] is not None and 440 <= s["book_num"] <= 466]

    slices_1957 = [s for s in slices57 if s["book_num"] is not None and 440 <= s["book_num"] <= 466] + moved_from_39
    slices_1957.sort(key=lambda s: s["book_num"])

    slices_add = [s for s in slices57 if s["book_num"] == 467]
    slices_idx = [s for s in slices57 if s["book_num"] is not None and s["book_num"] >= 468]
    slices_idx.sort(key=lambda s: s["book_num"])

    if moved_from_39:
        new_body39 = _join_page_slices(pre39, keep_39)
        updated[k39] = "\n".join(p for p in (pref39, new_body39, foot39 or "__NOTOC__") if p).strip() + "\n"
        notes.setdefault(k39, []).append(
            f"Removed {len(moved_from_39)} misplaced 1957 page block(s) ({[s['book_num'] for s in moved_from_39]})"
        )

    if slices_1957:
        new_body57 = _join_page_slices(pre57, slices_1957)
        updated[k57] = "\n".join(p for p in (pref57, new_body57, foot57 or "__NOTOC__") if p).strip() + "\n"
        msg_parts = [f"Reassembled pages {slices_1957[0]['book_num']}–{slices_1957[-1]['book_num']} in order"]
        if slices_add or slices_idx:
            msg_parts.append("extracted embedded Addendum/Index blocks")
        notes.setdefault(k57, []).append("; ".join(msg_parts))

    if slices_add and k_add in updated:
        cur_add = updated[k_add]
        cur_add_tags = parse_book_page_tags(cur_add)
        # Upgrade Addendum if it still has the unformatted OCR body with wrong book page 451
        if len(cur_add_tags) == 1 and cur_add_tags[0]["book_num"] == 451:
            pref_a, _, foot_a = _split_prefix_body_footer(cur_add)
            new_body_a = _join_page_slices("", slices_add)
            updated[k_add] = "\n".join(p for p in (pref_a, new_body_a, foot_a or "__NOTOC__") if p).strip() + "\n"
            notes.setdefault(k_add, []).append("Promoted formatted page 467 Addendum block from 1957")

    if slices_idx and k_idx in updated:
        cur_idx = updated[k_idx]
        cur_idx_tags = parse_book_page_tags(cur_idx)
        # Upgrade Index if it still has the unformatted single-tag OCR dump (book page 452)
        if len(cur_idx_tags) <= 1:
            pref_i, _, foot_i = _split_prefix_body_footer(cur_idx)
            new_body_i = _join_page_slices("", slices_idx)
            updated[k_idx] = "\n".join(p for p in (pref_i, new_body_i, foot_i or "__NOTOC__") if p).strip() + "\n"
            notes.setdefault(k_idx, []).append(
                f"Promoted formatted pages {slices_idx[0]['book_num']}–{slices_idx[-1]['book_num']} Index from 1957"
            )

    return updated, notes


# ==============================================================================
# 3. RULE 2: VOLUME-WIDE FOOTNOTE POOL, <ref> MIGRATOR & MID-SENTENCE REJOINER
# ==============================================================================

_MONTH_PAT = (
    r"(?:January|February|March|April|May|June|July|August|September|October|November|December"
    r"|Jan\.?|Feb\.?|Mar\.?|Apr\.?|Jun\.?|Jul\.?|Aug\.?|Sept?\.?|Oct\.?|Nov\.?|Dec\.?)"
)
_PLAIN_DATE_STOP_RE = re.compile(
    rf"^(?:\d{{1,2}}(?:st|nd|rd|th)?\s+{_MONTH_PAT}\s*,?\s*19\d{{2}}|{_MONTH_PAT}\s+19\d{{2}})\b",
    re.IGNORECASE,
)
_FN_NUM_START_RE = re.compile(
    r"^\s*(\d{1,3})(?:\.\s*|\s+(?=[A-ZÁÍÚḤṢṬḌẒ‘“'\"\[]))(.+)$"
)
_SMALL_TAG_RE = re.compile(r"</?small\s*>", re.IGNORECASE)


def _is_footnote_block_terminator(stripped: str) -> bool:
    if not stripped:
        return False
    if _PAGE_TAG_RE.match(stripped):
        return True
    if stripped.startswith(("__NOTOC__", "[[Category:", "==", "'''", "{|", "<references")):
        return True
    if _PLAIN_DATE_STOP_RE.match(stripped):
        return True
    return False


def extract_hr_footnote_blocks(wikitext: str) -> list[dict[str, Any]]:
    """
    Parses all `----` numbered footnote blocks on a page, handling `<small>...</small>`
    wrappers, multi-paragraph continuations, missing periods (`91 Albert Styles...`),
    and long footnotes that spill across two consecutive page-bottom `----` blocks.
    """
    lines = wikitext.splitlines()
    n = len(lines)
    blocks: list[dict[str, Any]] = []
    last_fn_num: str | None = None
    last_fn_block_idx: int | None = None
    i = 0

    while i < n:
        if re.match(r"^-{4,}\s*$", lines[i].strip()):
            j = i + 1
            while j < n and not _is_footnote_block_terminator(lines[j].strip()):
                j += 1

            # Verify this ---- block terminates at a page boundary / EOF / __NOTOC__ for spillovers
            ends_at_page_bottom = (
                j >= n
                or bool(_PAGE_TAG_RE.match(lines[j].strip()))
                or lines[j].strip().startswith("__NOTOC__")
            )

            footnotes: dict[str, str] = {}
            curr_num: str | None = None
            curr_parts: list[str] = []
            cont_parts: list[str] = []
            continued_from: str | None = None
            saw_blank = False
            aborted = False

            for k in range(i + 1, j):
                cleaned = _SMALL_TAG_RE.sub("", lines[k]).strip()
                if not cleaned:
                    if curr_num is not None or cont_parts:
                        saw_blank = True
                    continue

                m_fn = _FN_NUM_START_RE.match(cleaned)
                if m_fn:
                    if curr_num is not None:
                        footnotes[curr_num] = "".join(curr_parts).strip()
                    curr_num = m_fn.group(1)
                    curr_parts = [m_fn.group(2).strip()]
                    saw_blank = False
                elif curr_num is not None:
                    sep = "<br /><br />" if saw_blank else " "
                    curr_parts.append(sep + cleaned)
                    saw_blank = False
                elif last_fn_num is not None and last_fn_block_idx is not None and ends_at_page_bottom:
                    continued_from = last_fn_num
                    sep = "<br /><br />" if (cont_parts and saw_blank) else (" " if not cont_parts else " ")
                    cont_parts.append((sep if cont_parts else "") + cleaned)
                    saw_blank = False
                else:
                    aborted = True
                    break

            if not aborted:
                if curr_num is not None:
                    footnotes[curr_num] = "".join(curr_parts).strip()

                if continued_from and cont_parts and last_fn_block_idx is not None:
                    prev_txt = blocks[last_fn_block_idx]["footnotes"][continued_from]
                    join_sep = "<br /><br />" if _TERMINAL_PUNCT_RE.search(prev_txt) and cont_parts[0][:1].isupper() and not prev_txt.endswith(("Mr.", "Mrs.", "Dr.", "St.", "Vol.", "No.", "p.", "c.")) else " "
                    blocks[last_fn_block_idx]["footnotes"][continued_from] = (
                        prev_txt.rstrip() + join_sep + "".join(cont_parts).lstrip()
                    )

                if footnotes or continued_from:
                    blocks.append({
                        "hr_line": i,
                        "end_line": j,
                        "footnotes": footnotes,
                        "continued_from": continued_from,
                    })
                    if footnotes:
                        last_fn_num = list(footnotes.keys())[-1]
                        last_fn_block_idx = len(blocks) - 1
                    i = j
                    continue
        i += 1

    return blocks


def build_volume_footnote_pool(wt_map: dict[str, str]) -> dict[str, dict[str, str]]:
    """
    Returns `{footnote_num_str: {"text": ..., "source_title": ...}}` pooled across all
    loaded pages so cross-subpage `<sup>N</sup>` tags (e.g. 24, 39, 45, 142) resolve cleanly.
    """
    pool: dict[str, dict[str, str]] = {}
    for title in sorted(wt_map.keys()):
        for blk in extract_hr_footnote_blocks(wt_map[title]):
            for num_s, fn_txt in blk["footnotes"].items():
                pool.setdefault(num_s, {"text": fn_txt, "source_title": title})
    return pool


def _is_new_block_after_page(text_after_tag: str) -> bool:
    s = text_after_tag.strip()
    if not s:
        return True
    if s.startswith(("=", "'''", "{|", ":", "*", "#", "__NOTOC__", "[[Category:", "<center", "<div", "<blockquote")):
        return True
    if _PLAIN_DATE_STOP_RE.match(s):
        return True
    return False


def migrate_footnotes_to_refs(
    title: str,
    wikitext: str,
    volume_pool: dict[str, dict[str, str]] | None = None,
    all_volume_sups: set[str] | None = None,
) -> tuple[str, list[str], list[str]]:
    """
    Converts `<sup>N</sup>` + `----` page-bottom footnotes (and single `*` Addendum notes)
    into inline `<ref>...</ref>` tags + `== Footnotes ==\\n<references />`, rejoining
    sentences split across physical page breaks by `----` blocks.
    Returns `(new_wikitext, applied_notes, warnings)`.
    """
    if is_front_or_back_matter(title) and not _SUP_NUM_RE.search(wikitext) and not _REF_OPEN_RE.search(wikitext):
        return wikitext, [], []

    pool = volume_pool or {}
    known_sups = set(_SUP_NUM_RE.findall(wikitext))
    if all_volume_sups:
        known_sups |= all_volume_sups

    blocks = extract_hr_footnote_blocks(wikitext)
    local_fns: dict[str, str] = {}
    for blk in blocks:
        local_fns.update(blk["footnotes"])

    notes: list[str] = []
    warnings: list[str] = []

    lines = wikitext.splitlines()
    removed_blocks = 0
    rejoined_seams = 0

    for blk in reversed(blocks):
        fn_nums = list(blk["footnotes"].keys())
        if blk.get("continued_from"):
            fn_nums.append(blk["continued_from"])
        unmatched = [num for num in fn_nums if num not in known_sups]
        if unmatched:
            warnings.append(f"Kept ---- block at L{blk['hr_line'] + 1}: unmatched footnote number(s) {unmatched}")
            continue

        hr_i = blk["hr_line"]
        end_j = blk["end_line"]

        prev_i = hr_i - 1
        while prev_i >= 0 and lines[prev_i].strip() == "":
            prev_i -= 1

        next_j = end_j
        while next_j < len(lines) and lines[next_j].strip() == "":
            next_j += 1

        did_mid_sentence_join = False
        if prev_i >= 0 and next_j < len(lines):
            next_line_s = lines[next_j].strip()
            prev_wo_page = _PAGE_TAG_RE.sub("", lines[prev_i]).strip()
            m_pg = _PAGE_TAG_RE.match(next_line_s)
            if m_pg and prev_wo_page and not _is_footnote_block_terminator(prev_wo_page):
                pg_tag = m_pg.group(0)
                rest_on_pg_line = next_line_s[m_pg.end():].lstrip()
                consume_until = next_j + 1
                after_txt = rest_on_pg_line

                if not after_txt:
                    probe = next_j + 1
                    while probe < len(lines) and lines[probe].strip() == "":
                        probe += 1
                    if probe < len(lines):
                        after_txt = lines[probe].strip()
                        consume_until = probe + 1

                prev_clean = re.sub(r"(?:''+|<br\s*/?>)\s*$", "", lines[prev_i].strip(), flags=re.IGNORECASE)
                after_unquoted = re.sub(r"^''+", "", after_txt)
                prev_lacks_punct = bool(prev_clean) and not _TERMINAL_PUNCT_RE.search(prev_clean)
                next_starts_lower = bool(after_unquoted) and after_unquoted[0].islower()

                if after_txt and not _is_new_block_after_page(after_txt) and (prev_lacks_punct or next_starts_lower):
                    joined_line = f"{lines[prev_i].rstrip()} {pg_tag}{after_txt}"
                    lines[prev_i:consume_until] = [joined_line]
                    did_mid_sentence_join = True
                    rejoined_seams += 1

        if not did_mid_sentence_join:
            del_start = prev_i + 1 if prev_i >= 0 else hr_i
            del_end = next_j if next_j < len(lines) else len(lines)
            if prev_i >= 0 and next_j < len(lines) and not lines[next_j].strip().startswith("__NOTOC__"):
                lines[del_start:del_end] = [""]
            else:
                lines[del_start:del_end] = []

        removed_blocks += 1

    text = "\n".join(lines)

    replaced_sups = 0
    cross_page_sups = 0

    def _replace_sup(m: re.Match) -> str:
        nonlocal replaced_sups, cross_page_sups
        num_s = m.group(1)
        if num_s in local_fns:
            replaced_sups += 1
            return f"<ref>{local_fns[num_s]}</ref>"
        if num_s in pool:
            replaced_sups += 1
            cross_page_sups += 1
            return f"<ref>{pool[num_s]['text']}</ref>"
        warnings.append(f"Unresolved <sup>{num_s}</sup> (no matching footnote text found)")
        return m.group(0)

    text = _SUP_NUM_RE.sub(_replace_sup, text)

    # Handle single asterisk footnote on Addendum (`Addendum*` + `*` or `<nowiki>*</nowiki> This letter...`)
    m_ast_note = re.search(
        r"\n[ \t]*(?:<nowiki>\*</nowiki>|\*)[ \t]+((?:'')?This letter was received[^\r\n]+)[ \t]*(?=\r?\n\s*__NOTOC__|\s*\Z)",
        text,
        flags=re.IGNORECASE,
    )
    if m_ast_note and re.search(r"Addendum''\*|Addendum\*", text):
        ast_body = m_ast_note.group(1).strip()
        if ast_body.startswith("''") and ast_body.endswith("''") and len(ast_body) > 4:
            ast_body = ast_body[2:-2].strip()
        text = text[:m_ast_note.start()] + text[m_ast_note.end():]
        text = re.sub(
            r"(?:==\s*)?''Addendum''\*(?:\s*==)?|Addendum\*",
            f"== Addendum<ref>{ast_body}</ref> ==",
            text,
            count=1,
        )
        replaced_sups += 1

    # Add standard `== Footnotes ==\n<references />` footer whenever <ref> tags exist
    if _REF_OPEN_RE.search(text) and not _REFLIST_RE.search(text):
        m_notoc = re.search(r"\n*__NOTOC__\s*$", text, flags=re.IGNORECASE)
        if m_notoc:
            text = text[:m_notoc.start()].rstrip() + "\n\n== Footnotes ==\n<references />\n__NOTOC__\n"
        else:
            text = text.rstrip() + "\n\n== Footnotes ==\n<references />\n"
        notes.append("Added == Footnotes == / <references />")

    if replaced_sups:
        extra = f" ({cross_page_sups} cross-subpage)" if cross_page_sups else ""
        notes.insert(0, f"Converted {replaced_sups} footnote(s) to <ref>{extra}")
    if removed_blocks:
        seam_note = f", rejoined {rejoined_seams} mid-sentence page break(s)" if rejoined_seams else ""
        notes.append(f"Removed {removed_blocks} ---- footnote block(s){seam_note}")

    return text, notes, warnings


def strip_docai_running_heads(title: str, wikitext: str) -> tuple[str, list[str]]:
    """
    Removes raw DocAI fallback running headers + standalone printed page numbers right after
    `{{page|N|...}}` (ONLY when one of the first 3 non-empty lines after `{{page|N|...}}` is
    literally `str(N)` AND another is an ALL-CAPS book/section running header), rejoining
    mid-sentence breaks across `{{page|N|...}}`.
    """
    tags = parse_book_page_tags(wikitext)
    if not tags:
        return wikitext, []

    book_root = title.split("/", 1)[0].strip().replace("_", " ").upper()
    slug_upper = title.rsplit("/", 1)[-1].strip().replace("_", " ").upper()

    def _is_running_head_line(s: str) -> bool:
        clean = re.sub(r"[^A-ZÁÍÚḤṢṬḌẒÔ0-9() -]", "", s.upper()).strip()
        if not clean or len(clean) > 80 or s != s.upper():
            return False
        if clean in (book_root, slug_upper, "BIOGRAPHIES", "INDEX", "INTRODUCTION", "PREFACE"):
            return True
        # Match shortened chapter running heads like `ROLE IN TEN YEAR CRUSADE (1953-1957)`
        words = [w for w in re.findall(r"[A-Z]{4,}", clean) if w not in ("THE", "AND", "ROLE")]
        return bool(words) and all(w in slug_upper or w in book_root for w in words)

    # Process from bottom to top so string offsets stay valid
    curr = wikitext
    stripped_cnt = 0
    for idx in range(len(tags) - 1, -1, -1):
        t = tags[idx]
        if t["book_num"] is None:
            continue
        p_str = str(t["book_num"])
        end_slice = tags[idx + 1]["start"] if idx + 1 < len(tags) else len(curr)
        slice_body = curr[t["end"]:end_slice]
        s_lines = slice_body.splitlines(keepends=True)

        nonempty_idxs = [i for i, ln in enumerate(s_lines) if ln.strip()][:3]
        if len(nonempty_idxs) < 2:
            continue

        num_line_i = next((i for i in nonempty_idxs if s_lines[i].strip() == p_str), None)
        head_line_i = next((i for i in nonempty_idxs if i != num_line_i and _is_running_head_line(s_lines[i].strip())), None)
        if num_line_i is None or head_line_i is None:
            continue

        drop_set = {num_line_i, head_line_i}
        kept_lines = [ln for i, ln in enumerate(s_lines) if i not in drop_set]
        new_slice_body = "".join(kept_lines).lstrip("\r\n")

        before_tag = curr[:t["start"]]
        prev_lines = [ln.strip() for ln in before_tag.splitlines() if ln.strip()]
        prev_tail = re.sub(r"(?:''+|<br\s*/?>)\s*$", "", prev_lines[-1], flags=re.IGNORECASE) if prev_lines else ""
        first_after = new_slice_body.splitlines()[0].strip() if new_slice_body.strip() else ""
        after_unq = re.sub(r"^''+", "", first_after)

        mid_sent = (
            bool(prev_tail)
            and bool(first_after)
            and not _is_new_block_after_page(first_after)
            and _parse_letter_date_line(first_after, title.rsplit("/", 1)[-1]) is None
            and (not _TERMINAL_PUNCT_RE.search(prev_tail) or (bool(after_unq) and after_unq[0].islower()))
        )
        after_slice = curr[end_slice:]
        if mid_sent:
            curr = before_tag.rstrip() + " " + t["tag"] + new_slice_body + after_slice
        else:
            sep_after = "\n" if (new_slice_body and not new_slice_body.startswith("\n")) else ""
            curr = before_tag + t["tag"] + sep_after + new_slice_body + after_slice
        stripped_cnt += 1

    notes = [f"Removed {stripped_cnt} raw DocAI running header(s)/page number(s)"] if stripped_cnt else []
    return curr, notes


_SYM_FN_LINE_RE = re.compile(
    r"^(?:<nowiki>)?(\*{1,3})(?:</nowiki>)?(?![\*])[ \t]*(.+)$"
)
_FN_WRAPPER_TAG_RE = re.compile(
    r"</?small\s*>|<div\b[^>]*font-size:\s*(?:7\d|8\d|9\d)%[^>]*>|</div>",
    re.IGNORECASE,
)


def _strip_fn_wrappers(line: str) -> str:
    if re.search(r"<div\b[^>]*font-size:\s*(?:7\d|8\d|9\d)%", line, flags=re.IGNORECASE):
        return _FN_WRAPPER_TAG_RE.sub("", line)
    return _SMALL_TAG_RE.sub("", line)


def _extract_symbol_fn_defs_from_lines(block_lines: list[str]) -> dict[str, str] | None:
    """
    Parses 1–3 asterisk footnote lines (`*`, `**`, `***`, optionally wrapped in `<small>`,
    `<div style="font-size: 85-90%">`, `<nowiki>*</nowiki>`, or joined with `<br />`) into `{"*": text, ...}`.
    Returns `None` if any non-empty line in `block_lines` is not part of a valid symbol footnote.
    """
    defs: dict[str, str] = {}
    curr_sym: str | None = None

    for raw in block_lines:
        had_wrapper = bool(_SMALL_TAG_RE.search(raw) or re.search(r"<div\b[^>]*font-size:", raw, flags=re.IGNORECASE))
        cleaned = _strip_fn_wrappers(raw).strip()
        if not cleaned:
            continue
        segments = re.split(r"<br\s*/?>\s*(?=(?:<nowiki>)?\*{1,3}(?:</nowiki>)?(?![\*]))", cleaned, flags=re.IGNORECASE)
        for seg in segments:
            seg_s = re.sub(r"(?:<br\s*/?>)+\s*$", "", seg.strip(), flags=re.IGNORECASE).strip()
            if not seg_s:
                continue
            m_sym = _SYM_FN_LINE_RE.match(seg_s)
            if m_sym:
                sym = m_sym.group(1)
                defs[sym] = m_sym.group(2).strip()
                curr_sym = sym
            elif curr_sym is not None and had_wrapper:
                defs[curr_sym] = (defs[curr_sym] + " " + seg_s).strip()
            else:
                return None

    return defs if defs else None


def _is_candidate_symbol_fn_start(line: str) -> bool:
    s = _strip_fn_wrappers(line).strip()
    return bool(_SYM_FN_LINE_RE.match(s))


def migrate_page_symbol_footnotes(title: str, wikitext: str) -> tuple[str, list[str], list[str]]:
    """
    Migrates per-printed-page symbol footnotes (`*`, `**`, `***` — as used across
    `Unfolding Destiny/*`) to inline `<ref>...</ref>` tags + `== Footnotes ==\\n<references />`,
    strictly requiring every symbol in a footnote block to match an inline callout earlier on
    the same `{{page|N|...}}` slice, and rejoining mid-sentence breaks across `{{page|N+1|...}}`.
    """
    if is_front_or_back_matter(title):
        return wikitext, [], []

    tags = parse_book_page_tags(wikitext)
    if not tags:
        return wikitext, [], []

    m_notoc = re.search(r"\n*__NOTOC__\s*$", wikitext, flags=re.IGNORECASE)
    body_end = m_notoc.start() if m_notoc else len(wikitext)
    footer_tail = wikitext[body_end:]
    head_prefix = wikitext[:tags[0]["start"]]

    slices: list[dict[str, str]] = []
    for idx, t in enumerate(tags):
        s_end = tags[idx + 1]["start"] if idx + 1 < len(tags) else body_end
        slices.append({
            "tag": t["tag"],
            "label": str(t["label"]),
            "body": wikitext[t["end"]:s_end],
            "removed_bottom": "",
        })

    migrated_refs = 0
    removed_blocks = 0
    rejoined_seams = 0
    warnings: list[str] = []

    for sl in slices:
        lines = sl["body"].splitlines()
        n = len(lines)
        pending_prose: list[str] = []
        removed_at_slice_bottom = False
        slice_changed = False
        i = 0

        while i < n:
            s = lines[i].strip()
            has_hr = bool(re.match(r"^-{4,}\s*$", s))
            probe = i + 1 if has_hr else i
            if has_hr:
                while probe < n and lines[probe].strip() == "":
                    probe += 1

            if probe < n and _is_candidate_symbol_fn_start(lines[probe]):
                j = probe
                in_unclosed_small = False
                cand_lines: list[str] = []
                while j < n:
                    lj = lines[j].strip()
                    if not lj:
                        nxt = j + 1
                        while nxt < n and lines[nxt].strip() == "":
                            nxt += 1
                        if nxt < n and (_is_candidate_symbol_fn_start(lines[nxt]) or in_unclosed_small):
                            j = nxt
                            continue
                        break
                    if _is_candidate_symbol_fn_start(lj) or in_unclosed_small:
                        cand_lines.append(lines[j])
                        opens_sm = len(re.findall(r"<small\s*>", lines[j], flags=re.IGNORECASE))
                        closes_sm = len(re.findall(r"</small\s*>", lines[j], flags=re.IGNORECASE))
                        in_unclosed_small = (in_unclosed_small or opens_sm > closes_sm) and not (closes_sm > opens_sm or (opens_sm and closes_sm))
                        j += 1
                    else:
                        break

                defs = _extract_symbol_fn_defs_from_lines(cand_lines)
                if defs:
                    prose_blob = "\n".join(pending_prose)
                    masked_blob, ref_toks = _mask_inline_refs(prose_blob)

                    all_matched = True
                    for sym in sorted(defs.keys(), key=len, reverse=True):
                        k = len(sym)
                        c_re = re.compile(r"(\S)[ \t]*(?:<nowiki>)?(?<!\*)\*{" + str(k) + r"}(?!\*)(?:</nowiki>)?")
                        if not c_re.search(masked_blob):
                            all_matched = False
                            break

                    if all_matched:
                        for sym in sorted(defs.keys(), key=len, reverse=True):
                            k = len(sym)
                            fn_txt = defs[sym]
                            c_re = re.compile(r"(\S)[ \t]*(?:<nowiki>)?(?<!\*)\*{" + str(k) + r"}(?!\*)(?:</nowiki>)?")
                            hits = list(c_re.finditer(masked_blob))
                            if len(hits) == 1:
                                masked_blob = c_re.sub(lambda m: f"{m.group(1)}<ref>{fn_txt}</ref>", masked_blob, count=1)
                                migrated_refs += 1
                            else:
                                ref_name = f"p{sl['label']}_ast{k}_{i}"
                                call_idx = 0

                                def _sub_multi(m: re.Match) -> str:
                                    nonlocal call_idx, migrated_refs
                                    call_idx += 1
                                    migrated_refs += 1
                                    if call_idx == 1:
                                        return f'{m.group(1)}<ref name="{ref_name}">{fn_txt}</ref>'
                                    return f'{m.group(1)}<ref name="{ref_name}" />'

                                masked_blob = c_re.sub(_sub_multi, masked_blob)

                            masked_blob, new_toks = _mask_inline_refs(masked_blob, start_idx=len(ref_toks))
                            ref_toks.update(new_toks)

                        restored_prose = _unmask_inline_refs(masked_blob, ref_toks)
                        pending_prose = restored_prose.splitlines()
                        while pending_prose and pending_prose[-1].strip() == "":
                            pending_prose.pop()
                        removed_blocks += 1
                        slice_changed = True
                        if all(lines[r].strip() == "" for r in range(j, n)):
                            removed_at_slice_bottom = True
                            break
                        i = j
                        continue
                    elif has_hr or any(
                        re.search(r"<nowiki>\*+</nowiki>|<small\s*>|font-size:", cl, flags=re.IGNORECASE)
                        for cl in cand_lines
                    ):
                        warnings.append(
                            f"Page {sl['label']}: kept unmatched symbol footnote {list(defs.keys())} (inline '*' missing in OCR)"
                        )

            pending_prose.append(lines[i])
            i += 1

        if slice_changed:
            had_trailing_nl = sl["body"].endswith("\n")
            sl["body"] = "\n".join(pending_prose) + ("\n" if had_trailing_nl and not removed_at_slice_bottom else "")
        sl["removed_bottom"] = "1" if removed_at_slice_bottom else ""

    if not migrated_refs and not removed_blocks:
        return wikitext, [], warnings

    slug = title.rsplit("/", 1)[-1].strip().replace("_", " ")
    assembled = head_prefix
    for idx, sl in enumerate(slices):
        if idx == 0:
            assembled += sl["tag"] + sl["body"]
            continue
        prev_sl = slices[idx - 1]
        if prev_sl["removed_bottom"]:
            prev_lines = [ln.strip() for ln in assembled.splitlines() if ln.strip()]
            prev_tail = re.sub(r"(?:''+|<br\s*/?>)\s*$", "", prev_lines[-1], flags=re.IGNORECASE) if prev_lines else ""
            cur_body_l = sl["body"].lstrip()
            first_after = cur_body_l.splitlines()[0].strip() if cur_body_l else ""
            after_unq = re.sub(r"^''+", "", first_after)
            mid_sent = (
                bool(prev_tail)
                and bool(first_after)
                and not _is_new_block_after_page(first_after)
                and _parse_letter_date_line(first_after, slug) is None
                and (not _TERMINAL_PUNCT_RE.search(prev_tail) or (bool(after_unq) and after_unq[0].islower()))
            )
            if mid_sent:
                assembled = assembled.rstrip() + " " + sl["tag"] + cur_body_l
                rejoined_seams += 1
            else:
                assembled = assembled.rstrip() + "\n\n" + sl["tag"] + sl["body"]
        else:
            assembled += sl["tag"] + sl["body"]

    text = assembled + footer_tail
    notes: list[str] = []
    if migrated_refs:
        notes.append(f"Converted {migrated_refs} asterisk footnote(s) to <ref>")
    if removed_blocks:
        seam_s = f", rejoined {rejoined_seams} mid-sentence page break(s)" if rejoined_seams else ""
        notes.append(f"Removed {removed_blocks} symbol footnote block(s){seam_s}")

    if _REF_OPEN_RE.search(text) and not _REFLIST_RE.search(text):
        m_nt = re.search(r"\n*__NOTOC__\s*$", text, flags=re.IGNORECASE)
        if m_nt:
            text = text[:m_nt.start()].rstrip() + "\n\n== Footnotes ==\n<references />\n__NOTOC__\n"
        else:
            text = text.rstrip() + "\n\n== Footnotes ==\n<references />\n"
        notes.append("Added == Footnotes == / <references />")

    return text, notes, warnings


# ==============================================================================
# 4. RULE 1: HEADING HIERARCHY (`== Year ==` -> `=== Letter Date [Recipient] ===`)
# ==============================================================================

_INLINE_REF_OR_SUP_RE = re.compile(
    r"<ref\b[^>/]*/>|<ref\b[^>]*>.*?</ref>|<sup>\s*\d+\s*</sup>",
    re.IGNORECASE | re.DOTALL,
)
_PROSE_VERB_RE = re.compile(
    r"\b(?:was|were|is|are|had|has|have|wrote|written|received|arrived|printed|published|appeared|died|became)\b",
    re.IGNORECASE,
)


def _mask_inline_refs(line: str, start_idx: int = 0) -> tuple[str, dict[str, str]]:
    tokens: dict[str, str] = {}

    def _sub(m: re.Match) -> str:
        key = f"\x00REF{start_idx + len(tokens)}\x00"
        tokens[key] = m.group(0)
        return key

    return _INLINE_REF_OR_SUP_RE.sub(_sub, line), tokens


def _unmask_inline_refs(text: str, tokens: dict[str, str]) -> str:
    out = text
    for k, v in tokens.items():
        out = out.replace(k, v)
    return out


def normalize_top_section_heading(title: str, wikitext: str) -> tuple[str, list[str]]:
    """
    Ensures the single top-level subpage heading is `== <Year/Slug> ==` (e.g. `== 1922 ==`,
    `== 1944 ==`, `== Addendum ==`, `== The seeds are tended (1922-1944) ==`), fixing
    `<center><div>'''''1944'''''</div></center>` or bare title lines. Leaves front/back matter intact.
    """
    if is_front_or_back_matter(title):
        return wikitext, []

    slug = title.rsplit("/", 1)[-1].strip().replace("_", " ")
    if not slug or slug == title.strip().replace("_", " "):
        return wikitext, []

    notes: list[str] = []
    text = wikitext

    # 1. Replace `<center><div ...>'''''1944'''''</div></center>` style banner
    banner_re = re.compile(
        rf"<center>\s*<div[^>]*>\s*'*({re.escape(slug)})'*\s*</div>\s*</center>",
        re.IGNORECASE,
    )
    text, n_ban = banner_re.subn(f"== {slug} ==", text, count=1)
    if n_ban:
        notes.append(f"Normalized top centered banner to == {slug} ==")
        return text, notes

    # 2. Check if an equivalent top-level `== ... ==` heading already exists (case-insensitive)
    if re.search(rf"^==\s*{re.escape(slug)}(?:<ref\b.*?)?\s*==[ \t]*$", text, flags=re.IGNORECASE | re.MULTILINE):
        return text, notes

    # 3. Normalize `== ''Addendum'' ==` or bare `Addendum` line right after header/page tag
    bare_slug_re = re.compile(
        rf"^(==\s*)?''{re.escape(slug)}''((?:<ref\b[^>]*>.*?</ref>)?)\s*(==)?[ \t]*$"
        rf"|^{re.escape(slug)}((?:<ref\b[^>]*>.*?</ref>)?)[ \t]*$",
        re.IGNORECASE | re.MULTILINE,
    )

    def _fix_slug(m: re.Match) -> str:
        ref_part = m.group(2) or m.group(4) or ""
        return f"== {slug}{ref_part} =="

    new_text, n_bare = bare_slug_re.subn(_fix_slug, text, count=1)
    if n_bare:
        notes.append(f"Normalized top heading to == {slug} ==")
        return new_text, notes

    # 4. Insert missing `== <Slug> ==` at the top of the correspondence subpage body
    pref, body, foot = _split_prefix_body_footer(text)
    m_open_pg = _PAGE_TAG_RE.match(body)
    if m_open_pg:
        after_pg = body[m_open_pg.end():].lstrip()
        body = f"{m_open_pg.group(0)}\n== {slug} ==\n\n{after_pg}"
    else:
        body = f"== {slug} ==\n\n{body}"
    rebuilt = "\n".join(p for p in (pref, body, foot) if p).strip() + "\n"
    notes.append(f"Inserted missing top == {slug} == heading")
    return rebuilt, notes


_DATE_CORE_FULL_RE = re.compile(
    r"^("
    + r"\{\{\s*sic\s*\|[^}|]+\|\s*\d{1,2}\s+" + _MONTH_PAT + r"\s+19\d{2}\s*\}\}\*{0,3}"
    + r"|Naw-Rúz,?\s*19\d{2}\*{0,3}"
    + r"|19\d{2}\s*\([^)\n]{3,45}\)\*{0,3}"
    + r"|\d{1,2}(?:st|nd|rd|th)?\s+" + _MONTH_PAT + r"\s*,?\s*19\d{2}\*{0,3}"
    + r"|" + _MONTH_PAT + r"\s+19\d{2}\*{0,3}"
    + r")(?![A-Za-z0-9])(.*)$",
    re.IGNORECASE,
)
_DATE_BOLD_ONLY_RE = re.compile(
    r"^("
    + r"To\s+[^,\n.]{3,50},\s*\d{1,2}(?:st|nd|rd|th)?\s+" + _MONTH_PAT + r"\s*,?\s*19\d{2}\*{0,3}"
    + r"|\d{1,2}\s+" + _MONTH_PAT + r"(?:\s+\d{1,2}[.:]\d{2}\s*[AP]M)?\*{0,3}"
    + r"|19\d{2}\*{0,3}"
    + r"|Undated\*{0,3}"
    + r")(?![A-Za-z0-9])(.*)$",
    re.IGNORECASE,
)


def _parse_letter_date_line(raw_line: str, subpage_slug: str) -> tuple[str, str | None, str] | None:
    """
    Inspects a single line (without leading `{{page|...}}`) and, if it is a letter/cablegram
    date header, returns `(clean_h3_heading, optional_extra_address_line, source_kind)` where
    `source_kind` is `'h2'`, `'h3'`, `'bold'`, or `'plain'`. Returns `None` otherwise.
    """
    s = raw_line.strip()
    if not s:
        return None

    masked, ref_tokens = _mask_inline_refs(s)
    m_center = re.match(r"^<center>\s*([^<\n]+?)\s*</center>$", masked, flags=re.IGNORECASE)
    if m_center:
        masked = m_center.group(1).strip()

    if not masked or masked.startswith((":", "*", "#", "|", "!", "{|", "|-", "|}", "{{header", "<blockquote", "<center", "<div", "__NOTOC__", "<references")):
        return None
    if len(masked) > 155:
        return None

    source_kind = "plain"
    m_h = _HEADING_RE.match(masked)
    if m_h:
        hashes, inner = m_h.group(1), m_h.group(2).strip()
        if len(hashes) > 3:
            return None
        inner_no_ref = re.sub(r"\x00REF\d+\x00", "", inner).strip().strip("'")
        if len(hashes) == 2 and inner_no_ref.lower() in (subpage_slug.lower(), "footnotes", "index", "glossary", "preface", "introduction"):
            return None
        source_kind = "h2" if len(hashes) == 2 else "h3"
        work = inner
    else:
        if "''" in masked or m_center:
            source_kind = "bold"
        work = masked

    # Strip trailing <br /> and all bold/italic apostrophe runs (`'''''`, `'''`, `''`)
    work = re.sub(r"(?:<br\s*/?>)+\s*$", "", work, flags=re.IGNORECASE).strip()
    work = re.sub(r"'{2,5}", "", work).strip()
    if not work or work.endswith("."):
        return None

    m_date = _DATE_CORE_FULL_RE.match(work)
    if not m_date and source_kind in ("bold", "h2", "h3"):
        if work.strip().lower() != subpage_slug.lower():
            m_date = _DATE_BOLD_ONLY_RE.match(work)
    if not m_date:
        return None

    date_part = re.sub(r"\s+", " ", m_date.group(1)).strip()
    rest = m_date.group(2).strip()

    brackets = re.findall(r"\[[^\]]+\]", rest)
    rest_wo_brackets = re.sub(r"\[[^\]]+\]", "", rest).strip()

    parens = re.findall(r"\([^)\n]{2,65}\)", rest_wo_brackets)
    rest_rem = re.sub(r"\([^)\n]{2,65}\)", "", rest_wo_brackets).strip()

    dash_quals: list[str] = []
    m_dash = re.match(r"^[—–-]\s*([A-ZÁÍÚḤṢṬḌẒ][^\x00\n]{2,55})$", re.sub(r"\x00REF\d+\x00", "", rest_rem).strip())
    if m_dash:
        dash_quals.append(f"— {m_dash.group(1).strip()}")
        rest_rem = "".join(re.findall(r"\x00REF\d+\x00", rest_rem))

    refs_in_rest = re.findall(r"\x00REF\d+\x00", rest_rem)
    unbracketed_text = re.sub(r"\x00REF\d+\x00", "", rest_rem).strip()

    if source_kind == "plain" and unbracketed_text:
        if len(unbracketed_text) > 55 or _PROSE_VERB_RE.search(unbracketed_text) or unbracketed_text.endswith("."):
            return None

    heading_bits = [date_part]
    for pq in parens:
        heading_bits.append(pq.strip())
    for dq in dash_quals:
        heading_bits.append(dq)
    for br in brackets:
        heading_bits.append(br.strip())

    heading_core = " ".join(heading_bits)

    if not unbracketed_text:
        full_h3 = _unmask_inline_refs(f"=== {heading_core}{''.join(refs_in_rest)} ===", ref_tokens)
        return full_h3, None, source_kind

    extra_addr = _unmask_inline_refs(rest_rem.strip(), ref_tokens)
    full_h3 = _unmask_inline_refs(f"=== {heading_core} ===", ref_tokens)
    return full_h3, extra_addr, source_kind


def convert_letter_dates_to_h3(title: str, wikitext: str) -> tuple[str, list[str], dict[str, int]]:
    """
    Rule 1: Converts bold (`'''...'''`), plain unbolded, and misplaced `== ... ==` letter
    date lines into clean `=== Date [Recipient]<ref>...</ref> ===` subheadings, splits dates
    glued onto `{{page|...}}`, and demotes non-date internal `== ... ==` sub-headings to `====`.
    """
    counts = {"bold": 0, "plain": 0, "h2_demoted": 0, "h2_internal_to_h4": 0, "page_glued_split": 0}
    if is_front_or_back_matter(title):
        return wikitext, [], counts

    slug = title.rsplit("/", 1)[-1].strip().replace("_", " ")
    lines = wikitext.splitlines()
    out: list[str] = []
    in_table = False

    def _ensure_blank_before() -> None:
        if out and out[-1].strip() != "":
            out.append("")

    n = len(lines)
    for idx, line in enumerate(lines):
        s = line.strip()
        if s.startswith("{|"):
            in_table = True
        if in_table:
            out.append(line)
            if s.startswith("|}"):
                in_table = False
            continue

        next_nonempty = (idx + 1 < n and lines[idx + 1].strip() != "")

        # Case A: Line starts with `{{page|...}}` and has a date header glued on the same line
        m_pg = _PAGE_TAG_RE.match(s)
        if m_pg and s[m_pg.end():].strip():
            after_pg = s[m_pg.end():].strip()
            parsed_pg = _parse_letter_date_line(after_pg, slug)
            if parsed_pg is not None:
                h3_line, extra_addr, kind = parsed_pg
                counts["page_glued_split"] += 1
                if kind == "bold":
                    counts["bold"] += 1
                elif kind == "plain":
                    counts["plain"] += 1
                elif kind == "h2":
                    counts["h2_demoted"] += 1

                _ensure_blank_before()
                out.append(m_pg.group(0))
                out.append("")
                out.append(h3_line)
                if extra_addr:
                    out.append("")
                    out.append(extra_addr)
                elif next_nonempty:
                    out.append("")
                continue

        # Case B: Standalone date line (bold, plain, h2, or existing h3)
        parsed = _parse_letter_date_line(line, slug)
        if parsed is not None:
            h3_line, extra_addr, kind = parsed
            if kind == "h3" and h3_line == s and not extra_addr:
                out.append(line)
                continue
            if kind == "bold":
                counts["bold"] += 1
            elif kind == "plain":
                counts["plain"] += 1
            elif kind == "h2":
                counts["h2_demoted"] += 1

            _ensure_blank_before()
            out.append(h3_line)
            if extra_addr:
                out.append("")
                out.append(extra_addr)
            elif next_nonempty:
                out.append("")
            continue

        # Case C: Non-date internal `== ... ==` inside a letter (e.g. `1923` Oriental Terms list)
        m_h = _HEADING_RE.match(s)
        if m_h and len(m_h.group(1)) == 2:
            inner_clean = _INLINE_REF_OR_SUP_RE.sub("", m_h.group(2)).strip().strip("'")
            if inner_clean.lower() not in (slug.lower(), "footnotes"):
                counts["h2_internal_to_h4"] += 1
                _ensure_blank_before()
                out.append(f"==== {m_h.group(2).strip()} ====")
                if next_nonempty:
                    out.append("")
                continue

        out.append(line)

    notes: list[str] = []
    if counts["bold"]:
        notes.append(f"Converted {counts['bold']} bold date(s) to ===")
    if counts["plain"]:
        notes.append(f"Converted {counts['plain']} plain date(s) to ===")
    if counts["h2_demoted"]:
        notes.append(f"Demoted {counts['h2_demoted']} letter == heading(s) to ===")
    if counts["h2_internal_to_h4"]:
        notes.append(f"Demoted {counts['h2_internal_to_h4']} internal sub-heading(s) to ====")
    if counts["page_glued_split"]:
        notes.append(f"Split {counts['page_glued_split']} page-glued date header(s)")

    trailing = "\n" if wikitext.endswith("\n") else ""
    new_text = "\n".join(out)
    # Collapse any 3+ consecutive blank lines created around headings to clean \n\n
    new_text = re.sub(r"\n{3,}", "\n\n", new_text)
    if trailing and not new_text.endswith("\n"):
        new_text += "\n"
    return new_text, notes, counts


def extract_h3_anchors(title: str, wikitext: str) -> list[dict[str, str]]:
    """
    Extracts all `=== ... ===` headings on `title`, strips `<ref>...</ref>` (matching
    MediaWiki heading `id` generation), deduplicates identical anchors with `_2`, `_3`,
    and builds live `https://bahai.works/...#Anchor` deep links for preview.
    """
    seen_counts: dict[str, int] = {}
    anchors: list[dict[str, str]] = []
    page_slug = quote(title.strip().replace(" ", "_"), safe=":/(),-._~'")

    for line in wikitext.splitlines():
        m = _HEADING_RE.match(line.strip())
        if not m or len(m.group(1)) != 3:
            continue
        raw_h = m.group(2).strip()
        clean_h = re.sub(r"<ref\b[^>/]*/>|<ref\b[^>]*>.*?</ref>", "", raw_h, flags=re.IGNORECASE | re.DOTALL)
        clean_h = re.sub(r"\{\{sic\|[^}|]+\|([^}]+)\}\}", r"\1", clean_h, flags=re.IGNORECASE)
        clean_h = re.sub(r"\s+", " ", clean_h).strip()
        if not clean_h:
            continue
        cnt = seen_counts.get(clean_h, 0) + 1
        seen_counts[clean_h] = cnt
        anchor_id = clean_h.replace(" ", "_") if cnt == 1 else f"{clean_h.replace(' ', '_')}_{cnt}"
        url_frag = quote(anchor_id, safe="_-.,:()")
        anchors.append({
            "heading": clean_h,
            "anchor_id": anchor_id,
            "url": f"https://bahai.works/{page_slug}#{url_frag}",
            "has_ref": "Yes" if "<ref" in raw_h.lower() else "",
        })
    return anchors


# ==============================================================================
# 5. RULES 3, 4 & 5: OPENING {{page}} CONTINUITY, TABLES & INVARIANT CHECKS
# ==============================================================================

def insert_missing_opening_page_tag(title: str, wikitext: str) -> tuple[str, list[str]]:
    """
    Rule 3: Checks if the first letter after `== <Year/Slug> ==` begins mid-printed-page
    before the first `{{page|N+1|file=...|page=PDF+1}}` marker. If so, inserts the missing
    opening `{{page|N|file=...|page=PDF}}` marker directly above `== <Year/Slug> ==`.
    """
    if is_front_or_back_matter(title):
        return wikitext, []

    slug = title.rsplit("/", 1)[-1].strip().replace("_", " ")
    m_top_h2 = re.search(
        rf"^==\s*{re.escape(slug)}(?:<ref\b[^>]*>.*?</ref>)?\s*==[ \t]*$",
        wikitext,
        flags=re.IGNORECASE | re.MULTILINE,
    )
    if not m_top_h2:
        return wikitext, []

    tags = parse_book_page_tags(wikitext)
    if not tags:
        return wikitext, []

    before_h2 = [t for t in tags if t["end"] <= m_top_h2.start()]
    after_h2 = [t for t in tags if t["start"] >= m_top_h2.end() and t["book_num"] is not None]
    if not after_h2:
        return wikitext, []

    first_after = after_h2[0]
    if first_after["book_num"] is None or first_after["book_num"] <= 1 or first_after["pdf_num"] <= 1:
        return wikitext, []

    between_text = wikitext[m_top_h2.end():first_after["start"]].strip()
    if not between_text:
        return wikitext, []

    last_before = before_h2[-1] if before_h2 else None
    if last_before and last_before["book_num"] == first_after["book_num"] - 1:
        return wikitext, []

    open_book_num = first_after["book_num"] - 1
    open_pdf_num = first_after["pdf_num"] - 1
    open_tag = f"{{{{page|{open_book_num}|file={first_after['file']}|page={open_pdf_num}}}}}"

    insert_pos = m_top_h2.start()
    # Trim extra blank lines right above `== Year ==` so `{{page|N|...}}\n== Year ==` matches `1922`
    left = wikitext[:insert_pos].rstrip(" \t\n")
    right = wikitext[insert_pos:]
    sep_left = "\n\n" if (before_h2 and not left.endswith("}}")) or (before_h2) else "\n"
    new_text = f"{left}{sep_left}{open_tag}\n{right}"
    return new_text, [f"Inserted missing opening {open_tag}"]


def ensure_wikitable_spacing(wikitext: str) -> tuple[str, list[str], list[str]]:
    """
    Rule 5: Verifies every `{|` wikitable is closed with `|}` and cleanly separated
    from surrounding prose (whilst keeping `{|` directly under `{{page|...}}` valid).
    """
    lines = wikitext.splitlines()
    opens = sum(1 for ln in lines if ln.strip().startswith("{|"))
    closes = sum(1 for ln in lines if ln.strip().startswith("|}"))
    warnings: list[str] = []
    if opens != closes:
        warnings.append(f"Unbalanced wikitable markers: {opens} '{{|' vs {closes} '|}}'")

    out: list[str] = []
    padded = 0
    for idx, ln in enumerate(lines):
        s = ln.strip()
        if s.startswith("{|") and out:
            prev_s = out[-1].strip()
            if prev_s and not (_PAGE_TAG_RE.match(prev_s) and _PAGE_TAG_RE.sub("", prev_s).strip() == ""):
                out.append("")
                padded += 1
        out.append(ln)
        if s.startswith("|}") and idx + 1 < len(lines):
            next_s = lines[idx + 1].strip()
            if next_s and not _PAGE_TAG_RE.match(next_s) and not next_s.startswith("__NOTOC__"):
                out.append("")
                padded += 1

    notes = [f"Added blank-line padding around {padded} wikitable boundary/boundaries"] if padded else []
    trailing = "\n" if wikitext.endswith("\n") else ""
    res = "\n".join(out)
    if trailing and not res.endswith("\n"):
        res += "\n"
    return res, notes, warnings


def validate_correspondence_invariants(
    title: str,
    old_wikitext: str,
    new_wikitext: str,
    allow_unscrambled_pages: bool = False,
) -> list[str]:
    """
    Verifies zero loss of `<accesscontrol>`, `{{header}}`, `__NOTOC__`, and existing `{{page|...}}` tags,
    plus balanced `<ref>...</ref>` and `{| ... |}` markup.
    """
    issues: list[str] = []

    if _ACCESSCONTROL_RE.findall(old_wikitext) != _ACCESSCONTROL_RE.findall(new_wikitext):
        issues.append("Modified or lost <accesscontrol> tag")
    if _HEADER_BLOCK_RE.findall(old_wikitext) != _HEADER_BLOCK_RE.findall(new_wikitext):
        issues.append("Modified or lost {{header}} template")
    if ("__NOTOC__" in old_wikitext.upper()) and ("__NOTOC__" not in new_wikitext.upper()):
        issues.append("Lost __NOTOC__ footer")

    if not allow_unscrambled_pages:
        old_pages = _PAGE_TAG_RE.findall(old_wikitext)
        new_pages = _PAGE_TAG_RE.findall(new_wikitext)
        # Either identical, or 1 opening {{page|...}} tag was prepended while all existing tags remain in order
        if new_pages != old_pages and new_pages[1:] != old_pages:
            # Check multiset containment in case an opening tag was inserted after photo-gallery tags (1946)
            rem = list(new_pages)
            missing = []
            for p in old_pages:
                if p in rem:
                    rem.remove(p)
                else:
                    missing.append(p)
            if missing or len(rem) > 1:
                issues.append(f"{{{{page|...}}}} mismatch (missing={len(missing)}, added={len(rem)})")

    ref_opens = len(re.findall(r"<ref(?:\s[^/>]*)?>", new_wikitext, flags=re.IGNORECASE))
    ref_closes = len(re.findall(r"</ref\s*>", new_wikitext, flags=re.IGNORECASE))
    if ref_opens != ref_closes:
        issues.append(f"Unbalanced <ref> tags ({ref_opens} open vs {ref_closes} close)")

    if _REF_OPEN_RE.search(new_wikitext) and not _REFLIST_RE.search(new_wikitext):
        issues.append("Page contains <ref> tags without <references />")

    tbl_opens = sum(1 for ln in new_wikitext.splitlines() if ln.strip().startswith("{|"))
    tbl_closes = sum(1 for ln in new_wikitext.splitlines() if ln.strip().startswith("|}"))
    if tbl_opens != tbl_closes:
        issues.append(f"Unbalanced wikitables ({tbl_opens} '{{|' vs {tbl_closes} '|}}')")

    bq_opens = len(re.findall(r"<blockquote\b[^>]*>", new_wikitext, flags=re.IGNORECASE))
    bq_closes = len(re.findall(r"</blockquote\s*>", new_wikitext, flags=re.IGNORECASE))
    if bq_opens != bq_closes:
        issues.append(f"Unbalanced <blockquote> tags ({bq_opens} open vs {bq_closes} close)")

    if not is_front_or_back_matter(title):
        for ln in new_wikitext.splitlines():
            m = _HEADING_RE.match(ln.strip())
            if m and len(m.group(1)) == 3 and "'''" in _INLINE_REF_OR_SUP_RE.sub("", m.group(2)):
                issues.append(f"Bold ticks inside === heading: {ln.strip()[:70]}")

    return issues


# ==============================================================================
# 6. QUEUE AUDIT SCANNER, BATCH TRANSFORMER & SECONDARY QUICK-FIXES
# ==============================================================================

def scan_correspondence_queue(wt_map: dict[str, str], ordered_titles: list[str] | None = None) -> list[dict[str, Any]]:
    """
    Produces the per-subpage audit table matching the 41-subpage work queue:
    `{{page}}`, `Missing Open {{page}}`, `bold`, `plain`, `h2`, `h3`, `sup`, `Cross-Page sup`,
    `hr`, `ref`, `Missing <references/>`, `Tables`, and `Page Order`.
    """
    titles = ordered_titles or sorted(wt_map.keys())
    pool = build_volume_footnote_pool(wt_map)
    rows: list[dict[str, Any]] = []

    for t in titles:
        wt = wt_map.get(t, "")
        if not wt:
            continue
        slug = t.rsplit("/", 1)[-1].strip().replace("_", " ")
        page_tags = _PAGE_TAG_RE.findall(wt)
        hr_blocks = extract_hr_footnote_blocks(wt)
        local_fns = {k for b in hr_blocks for k in b["footnotes"]}
        sups = _SUP_NUM_RE.findall(wt)
        cross_sups = [s for s in sups if s not in local_fns and s in pool]

        h2_cnt = 0
        h3_cnt = 0
        for ln in wt.splitlines():
            mh = _HEADING_RE.match(ln.strip())
            if mh:
                if len(mh.group(1)) == 2:
                    h2_cnt += 1
                elif len(mh.group(1)) == 3:
                    h3_cnt += 1

        # Dry-run date, symbol-footnote & mid-paragraph seam counters on current text
        from src.page_seam_rejoiner import rejoin_mid_paragraph_page_seams

        sym_wt, _, _ = migrate_page_symbol_footnotes(t, wt)
        ast_fn_cnt = max(0, len(_REF_OPEN_RE.findall(sym_wt)) - len(_REF_OPEN_RE.findall(wt)))
        _, _, d_counts = convert_letter_dates_to_h3(t, sym_wt)
        norm_wt, _ = normalize_top_section_heading(t, wt)
        _, open_notes = insert_missing_opening_page_tag(t, norm_wt)
        _, _, _, seam_cnt = rejoin_mid_paragraph_page_seams(wt, is_index_or_front_matter=is_front_or_back_matter(t))
        refs_cnt = len(_REF_OPEN_RE.findall(wt))
        has_reflist = bool(_REFLIST_RE.search(wt))
        tbl_o = sum(1 for ln in wt.splitlines() if ln.strip().startswith("{|"))
        tbl_c = sum(1 for ln in wt.splitlines() if ln.strip().startswith("|}"))
        disorder = detect_out_of_order_pages(wt)

        rows.append({
            "Subpage": t,
            "{{page}}": len(page_tags),
            "Missing Open {{page}}": "Yes" if open_notes else "",
            "bold": d_counts["bold"],
            "plain": d_counts["plain"],
            "h2": h2_cnt,
            "h3": h3_cnt,
            "sup": len(sups),
            "ast_fn": ast_fn_cnt,
            "Cross-Page sup": len(cross_sups),
            "hr": len(hr_blocks),
            "ref": refs_cnt,
            "Missing <references/>": "Yes" if (refs_cnt > 0 and not has_reflist) else "",
            "Mid-Para Splits": seam_cnt,
            "Tables": f"{tbl_o}/{tbl_c}" if (tbl_o or tbl_c) else "",
            "Page Order": "⚠️ SCRAMBLED" if disorder else "OK",
        })
    return rows


def transform_correspondence_queue(
    wt_map: dict[str, str],
    ordered_titles: list[str] | None = None,
    enable_unscramble: bool = True,
    enable_footnotes: bool = True,
    enable_headings: bool = True,
    enable_opening_page: bool = True,
    enable_tables: bool = True,
    enable_page_seams: bool = True,
) -> list[dict[str, Any]]:
    """
    Runs the full multi-page correspondence standardization pipeline across `wt_map`
    and returns approval-ready proposal dicts with diffs, anchor previews, and invariant checks.
    """
    from src.page_seam_rejoiner import rejoin_mid_paragraph_page_seams
    titles = ordered_titles or sorted(wt_map.keys())
    work_map = dict(wt_map)
    unscramble_notes: dict[str, list[str]] = {}

    if enable_unscramble:
        work_map, unscramble_notes = unscramble_antipodes_volume(work_map)

    volume_pool = build_volume_footnote_pool(work_map) if enable_footnotes else {}
    all_volume_sups = {
        s for txt in work_map.values() for s in _SUP_NUM_RE.findall(txt)
    } if enable_footnotes else set()

    proposals: list[dict[str, Any]] = []

    for title in titles:
        raw_wt = wt_map.get(title, "")
        if not raw_wt or is_pdf_wrapper_page(raw_wt):
            continue

        curr = work_map.get(title, raw_wt)
        notes: list[str] = list(unscramble_notes.get(title, []))
        warnings: list[str] = []

        if enable_headings:
            curr, rh_notes = strip_docai_running_heads(title, curr)
            notes.extend(rh_notes)

        if enable_footnotes:
            curr, fn_notes, fn_warns = migrate_footnotes_to_refs(
                title, curr, volume_pool=volume_pool, all_volume_sups=all_volume_sups
            )
            notes.extend(fn_notes)
            warnings.extend(fn_warns)
            curr, sym_notes, sym_warns = migrate_page_symbol_footnotes(title, curr)
            notes.extend(sym_notes)
            warnings.extend(sym_warns)

        if enable_headings:
            curr, top_notes = normalize_top_section_heading(title, curr)
            notes.extend(top_notes)
            curr, h3_notes, _ = convert_letter_dates_to_h3(title, curr)
            notes.extend(h3_notes)

        if enable_opening_page:
            curr, pg_notes = insert_missing_opening_page_tag(title, curr)
            notes.extend(pg_notes)

        if enable_page_seams:
            curr, seam_notes, seam_warns, _ = rejoin_mid_paragraph_page_seams(
                curr, is_index_or_front_matter=is_front_or_back_matter(title)
            )
            notes.extend(seam_notes)
            warnings.extend(seam_warns)

        if enable_tables:
            curr, tbl_notes, tbl_warns = ensure_wikitable_spacing(curr)
            notes.extend(tbl_notes)
            warnings.extend(tbl_warns)

        inv_issues = validate_correspondence_invariants(
            title,
            raw_wt,
            curr,
            allow_unscrambled_pages=bool(unscramble_notes.get(title)),
        )
        all_warnings = warnings + [f"INVARIANT: {iss}" for iss in inv_issues]

        if curr == raw_wt and not all_warnings:
            continue

        diffs = build_compact_diff_preview(raw_wt, curr, max_items=8) if curr != raw_wt else []
        anchors = extract_h3_anchors(title, curr)
        summary_body = "; ".join(dict.fromkeys(notes)) or "Standardize correspondence headings & footnotes"

        proposals.append({
            "Approve": bool(curr != raw_wt and not inv_issues),
            "Title": title,
            "H3 Letters": len(anchors),
            "Changed Hunks": len(diffs),
            "Fixes Applied": summary_body,
            "Warnings": " | ".join(all_warnings),
            "Before (Preview)": " | ".join(f"L{d['line']}: {d['before']}" for d in diffs[:3]),
            "After (Preview)": " | ".join(f"L{d['line']}: {d['after']}" for d in diffs[:3]),
            "_raw_wikitext": raw_wt,
            "_new_wikitext": curr,
            "_summary": f"Bot/Dashboard: {summary_body}"[:245],
            "_anchors": anchors,
        })

    return proposals


def apply_secondary_quick_fixes(title: str, wikitext: str) -> tuple[str, list[str], list[str]]:
    """
    Secondary quick-fix surgeon for other `bahai.works` books:
      1. Converts stray `<p284>` literal tags to `{{page|284}}` (or `{{page|284|file=...|page=...}}`
         if sibling `{{page|...}}` tags on the same page include `file=` & `page=`).
      2. Closes unclosed `{|` wikitables before section headings/`__NOTOC__`/EOF and pads table boundaries.
    """
    curr = wikitext
    notes: list[str] = []
    warnings: list[str] = []

    # 1. Stray `<p123>` literal page markers
    book_tags = [t for t in parse_book_page_tags(curr) if t["book_num"] is not None]

    def _repl_stray_p(m: re.Match) -> str:
        p_num = int(m.group(1))
        if book_tags:
            ref_t = book_tags[0]
            offset = ref_t["pdf_num"] - int(ref_t["book_num"])
            return f"{{{{page|{p_num}|file={ref_t['file']}|page={p_num + offset}}}}}"
        return f"{{{{page|{p_num}}}}}"

    curr, n_stray = re.subn(r"<p(\d{1,4})>", _repl_stray_p, curr, flags=re.IGNORECASE)
    if n_stray:
        notes.append(f"Converted {n_stray} stray <pN> tag(s) to {{{{page|...}}}}")

    # 2. Repair unclosed `{|` wikitables
    lines = curr.splitlines()
    out: list[str] = []
    in_table = False
    auto_closed = 0

    for ln in lines:
        s = ln.strip()
        if s.startswith("{|"):
            if in_table:
                out.append("|}")
                auto_closed += 1
            in_table = True
            out.append(ln)
            continue
        if s.startswith("|}"):
            in_table = False
            out.append(ln)
            continue
        if in_table and (_HEADING_RE.match(s) or s.startswith("__NOTOC__") or s.startswith("[[Category:")):
            out.append("|}")
            out.append("")
            in_table = False
            auto_closed += 1
        out.append(ln)

    if in_table:
        out.append("|}")
        auto_closed += 1

    if auto_closed:
        notes.append(f"Closed {auto_closed} unclosed wikitable(s)")

    trailing = "\n" if wikitext.endswith("\n") else ""
    curr = "\n".join(out) + trailing
    curr, pad_notes, tbl_warns = ensure_wikitable_spacing(curr)
    notes.extend(pad_notes)
    warnings.extend(tbl_warns)
    return curr, notes, warnings

