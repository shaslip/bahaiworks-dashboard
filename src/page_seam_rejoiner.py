import re

_PAGE_TAG_RE = re.compile(
    r"\{\{\s*(?:page|seite|p|swpage|bwpage)\b[^}\n]*\}\}",
    re.IGNORECASE,
)
_HEADING_LINE_RE = re.compile(r"^(={2,6})\s*(.+?)\s*\1[ \t]*$")
_TRAILING_INLINE_MARKUP_RE = re.compile(
    r"(?:<ref\b[^>/]*/>|<ref\b[^>]*>.*?</ref>|<sup>.*?</sup>|<br\s*/?>|''+)\s*$",
    re.IGNORECASE | re.DOTALL,
)
_TERMINAL_SENTENCE_PUNCT_RE = re.compile(r"""[.!?:;…"”’'\)\]]\s*$""")
_INCOMPLETE_TAIL_WORD_RE = re.compile(
    r"\b(?:and|or|nor|but|to|of|in|on|at|by|for|with|from|into|unto|upon|that|which|who|whom|whose"
    r"|is|are|was|were|be|been|have|has|had|will|would|shall|should|may|might|can|could|must"
    r"|the|a|an|his|her|its|their|our|your|my|this|these|those|such|very|more|most|as|than|assure)\s*$",
    re.IGNORECASE,
)


def _strip_trailing_inline_markup(s: str) -> str:
    prev = s.strip()
    while True:
        nxt = _TRAILING_INLINE_MARKUP_RE.sub("", prev).strip()
        if nxt == prev:
            return nxt
        prev = nxt


def _is_structural_next_line(s: str) -> bool:
    st = s.strip()
    if not st:
        return True
    if st.startswith(("=", "{|", "|-", "|}", "*", "#", "----", "__NOTOC__", "[[Category:", "<div", "</div", "<center", "</center", "<blockquote", "</blockquote", "<references", "{{header")):
        return True
    return False


def _is_short_standalone_italic_caption(line_s: str) -> bool:
    """Protects standalone italic photo captions / salutations (`''Hyde Dunn''`) from false joins."""
    m = re.match(r"^''([^'\n]{1,95})''$", line_s.strip())
    if not m:
        return False
    inner = m.group(1).strip()
    if not inner or not (inner[0].isupper() or inner[0].isdigit() or inner[0] in ("‘", "“")):
        return False
    words = inner.split()
    if len(words) <= 10 and not _INCOMPLETE_TAIL_WORD_RE.search(inner):
        return True
    return False


def _has_unclosed_double_quote(bq_body: str) -> bool:
    if bq_body.count("“") > bq_body.count("”"):
        return True
    if bq_body.count('"') % 2 == 1:
        return True
    return False


def _find_blockquote_end_offset(post_text: str, seek_closing_quote: bool) -> tuple[int, bool]:
    """
    Finds the character offset in `post_text` where a premature `</blockquote>` should be placed.
    Returns `(insert_offset, needs_review_warning)`.
    """
    # Hard stop before any structural section boundary or another blockquote tag
    stop_m = re.search(
        r"\n(?=={2,6}\s|__NOTOC__|\[\[Category:|<blockquote\b|</blockquote\b|==\s*Footnotes)",
        post_text,
        flags=re.IGNORECASE,
    )
    window = post_text[:stop_m.start()] if stop_m else post_text

    # Split window into paragraph spans separated by blank lines (\n\n+)
    para_spans: list[tuple[int, int, str]] = []
    pos = 0
    for m_gap in re.finditer(r"\n[ \t]*\n+", window):
        chunk = window[pos:m_gap.start()]
        if chunk.strip():
            para_spans.append((pos, m_gap.start(), chunk))
        pos = m_gap.end()
    if window[pos:].strip():
        para_spans.append((pos, len(window), window[pos:].rstrip()))

    if not para_spans:
        return len(window.rstrip()), False

    if seek_closing_quote:
        # Check up to the first 4 paragraphs for the matching closing `”` or `"`
        for idx, (_, p_end, p_txt) in enumerate(para_spans[:4]):
            stripped_p = _strip_trailing_inline_markup(p_txt)
            if "”" in p_txt or stripped_p.endswith('"') or p_txt.rstrip().endswith(('"', "”", '."', '.”', '!"', '!”', '?"', '?”')):
                return p_end, False

    # Default: close at the end of the interrupted first paragraph
    first_end = para_spans[0][1]
    has_more_prose_paras = len(para_spans) > 1
    return first_end, (has_more_prose_paras and not seek_closing_quote)


def rejoin_mid_paragraph_page_seams(
    wikitext: str,
    is_index_or_front_matter: bool = False,
) -> tuple[str, list[str], list[str], int]:
    """
    Repairs HTML/MediaWiki block-splitting page-break artifacts (`{{page|...}}`):
      1. `</blockquote>` + `{{page|...}}` + `<blockquote>` mid-sentence (`BQ_BOTH`)
      2. Premature `</blockquote>` + `{{page|...}}` mid-sentence without reopening `<blockquote>` (`BQ_ONE_MID`)
      3. Colon-indented (`:...`) mid-sentence breaks across `\\n{{page|...}}` losing indentation
      4. Double-newline (`\\n\\n`) mid-sentence paragraph splits immediately before/after `{{page|...}}`
    Leaves normal single-newline `\\n{{page|...}}` (already joined by MediaWiki into one `<p>`)
    and legitimate paragraph/quote endings untouched.
    Returns `(new_wikitext, notes, warnings, total_fixes)`.
    """
    if not wikitext or not _PAGE_TAG_RE.search(wikitext):
        return wikitext, [], [], 0

    curr = wikitext
    bq_merged = 0
    bq_extended = 0
    colon_joined = 0
    blank_joined = 0
    warnings: list[str] = []

    # ------------------------------------------------------------------
    # Pass 1: Merge `</blockquote>` + `{{page|...}}` + `<blockquote>`
    # ------------------------------------------------------------------
    bq_both_re = re.compile(
        r"(\s*)</blockquote\s*>\s*(" + _PAGE_TAG_RE.pattern + r")\s*<blockquote\b[^>]*>(\s*)",
        re.IGNORECASE,
    )
    pos = 0
    while True:
        m = bq_both_re.search(curr, pos)
        if not m:
            break
        before = curr[:m.start()]
        open_idx = before.lower().rfind("<blockquote")
        bq_inner = before[open_idx:] if open_idx != -1 else before[-300:]
        bq_inner = re.sub(r"^<blockquote\b[^>]*>", "", bq_inner, flags=re.IGNORECASE)

        after_txt = curr[m.end():m.end() + 200].lstrip()
        pre_clean = _strip_trailing_inline_markup(bq_inner)
        post_clean = re.sub(r"^['(\[“\"‘]+", "", after_txt)

        is_mid = (
            (bool(pre_clean) and not _TERMINAL_SENTENCE_PUNCT_RE.search(pre_clean))
            or (bool(post_clean) and post_clean[0].islower())
            or _has_unclosed_double_quote(bq_inner)
        )
        if is_mid:
            pg_tag = m.group(2)
            rep = f"\n{pg_tag}"
            curr = curr[:m.start()] + rep + curr[m.end():]
            pos = m.start() + len(rep)
            bq_merged += 1
        else:
            pos = m.end()

    # ------------------------------------------------------------------
    # Pass 2: Extend premature `</blockquote>` + `{{page|...}}` (no reopened <blockquote>)
    # ------------------------------------------------------------------
    bq_one_re = re.compile(
        r"[ \t]*\r?\n?[ \t]*</blockquote\s*>\s*(" + _PAGE_TAG_RE.pattern + r")[ \t]*\r?\n?",
        re.IGNORECASE,
    )
    pos = 0
    while True:
        m = bq_one_re.search(curr, pos)
        if not m:
            break
        after_all = curr[m.end():]
        after_stripped = after_all.lstrip(" \t\r\n")
        if not after_stripped or _is_structural_next_line(after_stripped) or after_stripped.startswith((":", "'''")):
            pos = m.end()
            continue

        before = curr[:m.start()]
        last_open = before.lower().rfind("<blockquote")
        last_close = before.lower().rfind("</blockquote")
        if last_open == -1 or last_close > last_open:
            pos = m.end()
            continue

        bq_inner = re.sub(r"^<blockquote\b[^>]*>", "", before[last_open:], flags=re.IGNORECASE)
        pre_clean = _strip_trailing_inline_markup(bq_inner)
        post_clean = re.sub(r"^['(\[“\"‘]+", "", after_stripped)
        unclosed_q = _has_unclosed_double_quote(bq_inner)

        is_mid = (
            (bool(pre_clean) and not _TERMINAL_SENTENCE_PUNCT_RE.search(pre_clean))
            or (bool(post_clean) and post_clean[0].islower())
            or unclosed_q
        )
        if not is_mid:
            pos = m.end()
            continue

        lead_ws_len = len(after_all) - len(after_stripped)
        rel_end, needs_warn = _find_blockquote_end_offset(after_stripped, seek_closing_quote=unclosed_q)
        pg_tag = m.group(1)
        moved_quote_tail = after_stripped[:rel_end].rstrip()
        remainder = after_stripped[rel_end:]

        rebuilt_mid = f"\n{pg_tag}{moved_quote_tail}\n</blockquote>"
        curr = before.rstrip() + rebuilt_mid + remainder
        pos = len(before.rstrip()) + len(rebuilt_mid)
        bq_extended += 1
        if needs_warn:
            warnings.append(
                f"Moved premature </blockquote> across {pg_tag[:28]} to end of paragraph; verify if multi-paragraph quote continues"
            )

    # ------------------------------------------------------------------
    # Pass 3a: Colon-indented (`:...`) mid-sentence breaks across `\n{{page|...}}`
    # ------------------------------------------------------------------
    if not is_index_or_front_matter:
        colon_re = re.compile(
            r"^(:+[^\r\n]+?)[ \t]*\r?\n[ \t]*(" + _PAGE_TAG_RE.pattern + r")[ \t]*\r?\n?[ \t]*([^\r\n]+)",
            re.IGNORECASE | re.MULTILINE,
        )

        def _repl_colon(m: re.Match) -> str:
            nonlocal colon_joined
            prev_ln, pg_tag, next_ln = m.group(1), m.group(2), m.group(3)
            next_s = next_ln.strip()
            if not next_s or next_s.startswith(":") or next_s.startswith("'''") or _is_structural_next_line(next_s):
                return m.group(0)
            prev_body = prev_ln.lstrip(":").strip()
            prev_clean = _strip_trailing_inline_markup(prev_body)
            if len(prev_clean.split()) < 5 or re.search(r"\b\d+\s*$", prev_clean):
                return m.group(0)
            next_unq = re.sub(r"^['(\[“\"‘]+", "", next_s)
            is_mid = (
                (bool(prev_clean) and not _TERMINAL_SENTENCE_PUNCT_RE.search(prev_clean))
                or (bool(next_unq) and next_unq[0].islower())
            )
            if not is_mid:
                return m.group(0)
            colon_joined += 1
            # Merge redundant `''` + `''` italic close/reopen across the joined line
            p_r = prev_ln.rstrip()
            n_l = next_ln.lstrip()
            if p_r.endswith("''") and not p_r.endswith("'''") and n_l.startswith("''") and not n_l.startswith("'''"):
                return f"{p_r[:-2]} {pg_tag}{n_l[2:]}"
            return f"{p_r} {pg_tag}{n_l}"

        curr = colon_re.sub(_repl_colon, curr)

    # ------------------------------------------------------------------
    # Pass 3b: Blank-line (`\n\n`) mid-sentence paragraph splits around `{{page|...}}`
    # ------------------------------------------------------------------
    blank_gap_re = re.compile(
        r"([^\r\n]+?)([ \t]*(?:\r?\n[ \t]*)+)(" + _PAGE_TAG_RE.pattern + r")([ \t]*(?:\r?\n[ \t]*)*)([^\r\n]+)",
        re.IGNORECASE,
    )
    pos = 0
    while True:
        m = blank_gap_re.search(curr, pos)
        if not m:
            break
        prev_ln, ws_before, pg_tag, ws_after, next_ln = m.groups()
        nl_before = ws_before.count("\n")
        nl_after = ws_after.count("\n")
        # Only target seams with a blank-line paragraph break (\n\n before, \n\n after, or \n before + \n after)
        if nl_before < 2 and nl_after < 2 and not (nl_before >= 1 and nl_after >= 1):
            pos = m.end(3)
            continue

        prev_s = prev_ln.strip()
        next_s = next_ln.strip()
        if (
            not prev_s
            or not next_s
            or _HEADING_LINE_RE.match(prev_s)
            or prev_s.endswith("==")
            or _is_structural_next_line(prev_s)
            or _is_structural_next_line(next_s)
            or next_s.startswith((":", "'''"))
            or (_PAGE_TAG_RE.match(prev_s) and _PAGE_TAG_RE.sub("", prev_s).strip() == "")
            or _PAGE_TAG_RE.match(next_s)
            or _is_short_standalone_italic_caption(prev_s)
        ):
            pos = m.end(3)
            continue

        prev_clean = _strip_trailing_inline_markup(prev_s)
        next_unq = re.sub(r"^['(\[“\"‘]+", "", next_s)
        is_mid = (
            (bool(prev_clean) and not _TERMINAL_SENTENCE_PUNCT_RE.search(prev_clean))
            or (bool(next_unq) and next_unq[0].islower())
        )
        if not is_mid:
            pos = m.end(3)
            continue

        rep = f"{prev_ln.rstrip()}\n{pg_tag}{next_ln.lstrip()}"
        curr = curr[:m.start()] + rep + curr[m.end():]
        pos = m.start() + len(prev_ln.rstrip()) + 1 + len(pg_tag)
        blank_joined += 1

    notes: list[str] = []
    if bq_merged:
        notes.append(f"Merged {bq_merged} split </blockquote>...<blockquote> page seam(s)")
    if bq_extended:
        notes.append(f"Extended {bq_extended} premature </blockquote> tag(s) past {{{{page}}}}")
    if colon_joined:
        notes.append(f"Rejoined {colon_joined} colon-indented mid-sentence page seam(s)")
    if blank_joined:
        notes.append(f"Collapsed {blank_joined} mid-sentence blank-line page split(s)")

    total = bq_merged + bq_extended + colon_joined + blank_joined
    return curr, notes, warnings, total

