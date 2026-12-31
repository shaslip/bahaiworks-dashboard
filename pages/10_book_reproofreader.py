import streamlit as st
import os
import sys
import json
import re
import time
import requests
import fitz  # PyMuPDF
import concurrent.futures
import threading
import math
import unicodedata
from pathlib import Path
from urllib.parse import unquote

# --- Path Setup ---
current_dir = os.path.dirname(os.path.abspath(__file__))
project_root = os.path.dirname(current_dir)
if project_root not in sys.path:
    sys.path.append(project_root)

# --- Imports ---
from src.batch_worker import process_pdf_batch, process_single_page, _fitz_lock
from src.periodical_batch import (
    TERMINAL_STATES as BATCH_TERMINAL_STATES,
    cancel_periodical_batch_run,
    ingest_periodical_batch_results,
    load_periodical_batch_registry,
    mark_batch_issue_uploaded,
    refresh_periodical_batch_run,
    remove_periodical_batch_run,
    run_docai_fallback_for_items,
    submit_periodical_batch_run,
)
from src.mediawiki_uploader import (
    upload_to_bahaiworks, 
    API_URL, 
    fetch_wikitext,
    fetch_wikitext_batch,
    inject_text_into_page, 
    get_csrf_token,
    cleanup_page_seams,
    update_header_ps_tag
)
from src.gemini_processor import apply_chunked_split
from src.processor import analyze_split_boundaries, split_pdf_doubles
from src.calibration import calculate_start_offset
from src.ocr_engine import OcrEngine, OcrConfig
from src.text_processing import parse_text_file, find_best_match_for_title
from src.pdf_resolver import (
    normalize_filename,
    find_all_local_pdfs,
    find_local_pdf,
    resolve_pdf_candidates,
    get_pdf_page_count,
    format_pdf_candidate_label,
    inspect_master_json,
)

# --- Configuration ---
if 'GEMINI_API_KEY' not in os.environ:
    st.error("GEMINI_API_KEY not found. Check your .env file.")
    st.stop()

QUEUE_FILE = os.path.join(project_root, "book_sweeper_queue.json")
CACHE_DIR = os.path.join(project_root, "book_cache")
OFFLINE_DIR = os.path.join(project_root, "offline_proofs")

for d in [CACHE_DIR, OFFLINE_DIR]:
    if not os.path.exists(d):
        os.makedirs(d)

def apply_final_formatting(text, title, year):
    """Deletes {{ocr}} and {{Publicationinfo}}, removes blank pages, cleans seams, injects or updates the {{header}}, and appends __NOTOC__."""
    text = re.sub(r'\{\{ocr.*?\}\}\n?', '', text, flags=re.IGNORECASE)
    
    # Delete {{Publicationinfo}}
    text = re.sub(r'\{\{Publicationinfo.*?\}\}\n?', '', text, flags=re.IGNORECASE)
    
    # Delete blank pages including the {{page}} reference
    text = re.sub(r'\{\{page\|[^}]*\}\}\s*--BLANK--\s*\n?', '', text, flags=re.IGNORECASE)
    
    # 1. Clean seams AFTER all text chunks (like overflow) have been combined
    text = cleanup_page_seams(text)
    
    # 2. Header Logic
    if "{{header" not in text.lower():
        section_name = title.split('/')[-1]
        cat_str = year if year else ""
        
        # Formatted to match the exact spacing and structure of the standard book subpage header
        header = f"""{{{{header
 | title      = [[../]]
 | author     = 
 | translator = 
 | section    = {section_name}
 | previous   = 
 | next       = 
 | notes      = {{{{ps|1}}}}
 | categories = {cat_str}
}}}}"""
        
        access_match = re.match(r'^\s*<accesscontrol>.*?</accesscontrol>\s*', text, re.DOTALL | re.IGNORECASE)
        if access_match:
            access_tag = access_match.group(0).strip()
            remaining_body = text[access_match.end():].lstrip()
            text = access_tag + "\n" + header + "\n" + remaining_body
        else:
            text = header + "\n" + text.lstrip()
    else:
        text = update_header_ps_tag(text)
        
    # 3. Ensure __NOTOC__ is at the bottom
    if "__NOTOC__" not in text:
        text += "\n__NOTOC__"
        
    return text

st.set_page_config(page_title="Book Re-Proofreader", page_icon="📚", layout="wide")

st.markdown("""
    <style>
        [data-testid="stAppViewContainer"],
        [data-testid="stMain"] {
            overflow-y: auto !important;
        }
    </style>
""", unsafe_allow_html=True)

# ==============================================================================
# 1. QUEUE & STATE MANAGEMENT
# ==============================================================================

def load_queue():
    if os.path.exists(QUEUE_FILE):
        with open(QUEUE_FILE, 'r') as f:
            return json.load(f)
    return {}

def save_queue(queue_data):
    with open(QUEUE_FILE, 'w') as f:
        json.dump(queue_data, f, indent=4)

def load_book_state(safe_title):
    state_file = os.path.join(CACHE_DIR, f"{safe_title}_state.json")
    if os.path.exists(state_file):
        with open(state_file, 'r') as f:
            return json.load(f)
    return {"completed_subpages": [], "route_map": {}, "subpages": [], "master_pdf": None}

def save_book_state(safe_title, state):
    state_file = os.path.join(CACHE_DIR, f"{safe_title}_state.json")
    with open(state_file, 'w') as f:
        json.dump(state, f, indent=4)

# ==============================================================================
# 2. WIKI & MAP HELPERS
# ==============================================================================

# --- CUSTOM TEMPLATE CONFIGURATION ---
CUSTOM_PAGE_CONFIGS = {
    "swpage": {
        "module_title": "Module:SotW",
        "file_format": "SW_Volume{vol}.pdf",
        "offset_map_name": "pdfOffset_map"
    },
    "bwpage": {
        "module_title": "Module:BahaiWorld", 
        "file_format": "BW_Volume{vol}.pdf", 
        "offset_map_name": "pdfOffset_map"
    }
}

def get_module_offsets(module_title, map_name, session):
    """Fetches the Lua module and extracts the offset map into a Python dict."""
    wikitext, error = fetch_wikitext(module_title, session=session)
    if error:
        st.error(f"Failed to fetch {module_title}: {error}")
        return {}

    offsets = {}
    # Find the table block: local pdfOffset_map = { ... }
    table_match = re.search(fr'local\s+{map_name}\s*=\s*\{{([^}}]+)\}}', wikitext, re.IGNORECASE)
    if table_match:
        table_content = table_match.group(1)
        # Find all [key]="value" or [key]=value pairs
        pairs = re.finditer(r'\[(\d+)\]\s*=\s*["\']?(-?\d+)["\']?', table_content)
        for p in pairs:
            offsets[int(p.group(1))] = int(p.group(2))
    return offsets

def normalize_page_templates(wikitext, session):
    """Finds custom templates and converts them to standard {{page|...}} tags."""
    offset_caches = {}

    for template_name, config in CUSTOM_PAGE_CONFIGS.items():
        # Matches {{swpage|11|105}} -> group 1: vol, group 2: page
        pattern = fr'\{{\{{\s*{template_name}\s*\|\s*(\d+)\s*\|\s*(\d+)\s*\}}\}}'

        def repl(match):
            vol = int(match.group(1))
            page = int(match.group(2))

            # Lazy load the module offset map only if needed
            if template_name not in offset_caches:
                offset_caches[template_name] = get_module_offsets(
                    config["module_title"],
                    config["offset_map_name"],
                    session
                )

            offset = offset_caches[template_name].get(vol, 0)
            pdf_page = page + offset
            filename = config["file_format"].format(vol=vol)

            return f"{{{{page|{page}|file={filename}|page={pdf_page}}}}}"

        wikitext = re.sub(pattern, repl, wikitext, flags=re.IGNORECASE)

    return wikitext

NAMESPACE_MAP = {
    "edition": 3150,
    "author": 4000,
    "audio": 4010,
    "video": 4020,
    "transcript": 4030,
    "bahaiworks": 4,
    "project": 4,
}

def parse_wiki_toc_for_recovery(target_page, session=None):
    """Fetches the existing main book page from Bahai.works and extracts subpage links."""
    wikitext, err = fetch_wikitext(target_page, session=session)
    if err or not wikitext:
        return None, False, err or "Empty page content."

    has_restricted = bool(re.search(r'\{\{\s*restricted\s+use', wikitext, re.IGNORECASE))

    contents_match = re.search(r'==+\s*Contents\s*==+(.*)', wikitext, re.IGNORECASE | re.DOTALL)
    toc_block = contents_match.group(1) if contents_match else wikitext

    toc_items = []
    link_pattern = re.compile(r'\[\[/([^\]|]+)(?:\|([^\]]+))?\]\]')
    for match in link_pattern.finditer(toc_block):
        subpage_path = match.group(1).strip().replace("_", " ")
        display_title = (match.group(2) or subpage_path.split("/")[-1]).strip()

        page_guess = ""
        sub_text, sub_err = fetch_wikitext(f"{target_page}/{match.group(1).strip()}", session=session)
        if not sub_err and sub_text:
            p_match = re.search(r'\{\{page\|\s*([^|}\s]+)', sub_text, re.IGNORECASE)
            if p_match:
                page_guess = p_match.group(1).strip()

        toc_items.append({
            "title": display_title,
            "page_name": match.group(1).strip(),
            "display_title": display_title,
            "prefix": "",
            "level": 1,
            "page_range": page_guess,
            "author": []
        })

    if not toc_items:
        return None, has_restricted, f"No [[/Subpage]] links found on '{target_page}'."

    return toc_items, has_restricted, None

def get_all_subpages(root_title, session):
    pages = []
    ns_id = 0
    prefix_title = root_title

    if ":" in root_title:
        potential_ns, remainder = root_title.split(":", 1)
        if potential_ns.strip().lower() in NAMESPACE_MAP:
            ns_id = NAMESPACE_MAP[potential_ns.strip().lower()]
            prefix_title = remainder.strip()

    params = {
        "action": "query",
        "list": "allpages",
        "apnamespace": str(ns_id),
        "apprefix": f"{prefix_title}/",
        "aplimit": "500",
        "format": "json"
    }
    
    while True:
        try:
            res = session.get(API_URL, params=params).json()
            chunk = res.get('query', {}).get('allpages', [])
            
            # EXCLUDE AC-Message pages
            for p in chunk:
                if not p['title'].endswith("AC-Message"):
                    pages.append(p['title'])
            
            if 'continue' in res:
                params.update(res['continue'])
            else:
                break
        except Exception as e:
            st.error(f"Network Error fetching subpages: {e}")
            break
            
    # Natural sort
    pages.sort(key=lambda x: [int(c) if c.isdigit() else c.lower() for c in re.split(r'(\d+)', x)])
    return pages

def extract_page_content(wikitext, pdf_page_num):
    tags = re.finditer(r'(\{\{page\|(.*?)\}\})(.*?)(?=\{\{page\||\Z)', wikitext, re.IGNORECASE | re.DOTALL)
    for match in tags:
        params = match.group(2)
        content = match.group(3).strip()
        
        page_check = re.search(r'page\s*=\s*(\d+)', params, re.IGNORECASE)
        if page_check and int(page_check.group(1)) == pdf_page_num:
            content = re.sub(r'\{\{ocr\}\}\s*\Z', '', content, flags=re.IGNORECASE).strip()
            return content
    return ""

def has_ps1_tag(wikitext):
    """Checks if the wikitext already contains {{ps|1}}."""
    if not wikitext:
        return False
    return bool(re.search(r'\{\{\s*ps\s*\|\s*1\s*\}\}', wikitext, re.IGNORECASE))

def parse_page_tags_with_slices(wikitext):
    """Parses all {{page|...}} tags in wikitext along with their current text slices."""
    tag_matches = list(re.finditer(r'\{\{page\|(.*?)\}\}', wikitext, re.IGNORECASE | re.DOTALL))
    pages = []
    for idx, m in enumerate(tag_matches):
        params = m.group(1)
        label = params.split('|')[0].strip()
        file_m = re.search(r'file\s*=\s*([^|}\n]+)', params, re.IGNORECASE)
        page_m = re.search(r'page\s*=\s*(\d+)', params, re.IGNORECASE)
        if not (file_m and page_m):
            continue

        slice_start = m.end()
        if idx + 1 < len(tag_matches):
            slice_end = tag_matches[idx + 1].start()
            raw_slice = wikitext[slice_start:slice_end]
        else:
            raw_slice = wikitext[slice_start:]
            footer_m = re.search(
                r'(\n?\s*(?:__(?:NO)?TOC__|\[\[Category:[^\]]+\]\])\s*)+$',
                raw_slice,
                re.IGNORECASE
            )
            if footer_m:
                raw_slice = raw_slice[:footer_m.start()]

        clean_slice = re.sub(r'\{\{ocr.*?\}\}\n?', '', raw_slice, flags=re.IGNORECASE).strip()
        pages.append({
            "label": label,
            "filename": file_m.group(1).strip(),
            "pdf_num": int(page_m.group(1)),
            "tag_str": m.group(0),
            "current_text": clean_slice,
        })
    return pages

def splice_single_page_content(wikitext, page_label, pdf_page_num, new_content, clean_seam=True):
    """
    Surgically replaces only the content belonging to a single {{page|LABEL|...|page=PDF_NUM}} tag.
    Preserves trailing __NOTOC__ / categories on the last page and optionally cleans seams only around this tag.
    """
    tag_pattern = re.compile(
        r'\{\{page\s*\|\s*' + re.escape(str(page_label)) + r'\b[^}]*?page\s*=\s*' + re.escape(str(pdf_page_num)) + r'\b[^}]*\}\}',
        re.IGNORECASE | re.DOTALL
    )
    match = tag_pattern.search(wikitext)
    if not match:
        return None, f"Could not find {{{{page|{page_label}|...|page={pdf_page_num}}}}} in wikitext."

    before_tag = wikitext[:match.start()]
    tag_str = match.group(0)
    content_start_pos = match.end()

    # Preserve {{BN_header_...}} immediately after the page tag if present
    preserved_after_tag = ""
    bn_match = re.match(r'^\s*\{\{BN_header_.*?\}\}', wikitext[content_start_pos:], re.DOTALL | re.IGNORECASE)
    if bn_match:
        preserved_after_tag = bn_match.group(0)
        content_start_pos += bn_match.end()

    # Determine end of this page's slice
    next_page_match = re.search(r'\{\{page\s*\|', wikitext[content_start_pos:], re.IGNORECASE)
    if next_page_match:
        content_end_pos = content_start_pos + next_page_match.start()
    else:
        tail_text = wikitext[content_start_pos:]
        footer_match = re.search(
            r'(\n?\s*(?:__(?:NO)?TOC__|\[\[Category:[^\]]+\]\])\s*)+$',
            tail_text,
            re.IGNORECASE
        )
        content_end_pos = content_start_pos + footer_match.start() if footer_match else len(wikitext)

    after_slice = wikitext[content_end_pos:]
    new_text = new_content.strip()

    # Optional surgical seam cleanup at the start & end boundaries of this page
    joiner = "\n"
    sep_after = "\n" if after_slice and not after_slice.startswith("\n") else ""

    if clean_seam and new_text and not preserved_after_tag:
        hyphen_before = re.search(r'([a-zA-Z]+)-\s*\n\s*$', before_tag)
        word_after = re.match(r'^([a-z]+)', new_text)
        if hyphen_before and word_after:
            before_tag = before_tag[:hyphen_before.start()]
            new_text = hyphen_before.group(1) + new_text
            joiner = ""
        elif not re.match(r'^[{\|!=*#]', new_text):
            joiner = ""

        # If this page ends with a hyphenated word continuing onto the next {{page|...}}
        if next_page_match:
            hyphen_end = re.search(r'([a-zA-Z]+)-\s*$', new_text)
            next_seam = re.match(r'^(\s*\{\{page\|[^}]+\}\})\s*([a-z]+)', after_slice, re.IGNORECASE)
            if hyphen_end and next_seam:
                new_text = new_text[:hyphen_end.start()]
                after_slice = next_seam.group(1).lstrip() + hyphen_end.group(1) + after_slice[next_seam.end(1):].lstrip()
                sep_after = ""

    updated = before_tag + tag_str + preserved_after_tag + joiner + new_text + sep_after + after_slice
    return updated, None

def build_sequential_route_map(subpages, session, input_folder):
    route_map = {}
    master_pdf_filename = None
    wikitext_cache = {}
    proofread_count = 0
    
    # Pre-fetch all subpages in batches of 50 per HTTP request
    batched_texts = fetch_wikitext_batch(subpages, session=session)
    
    for title in subpages:
        text = batched_texts.get(title)
        if not text:
            text, err = fetch_wikitext(title, session=session)
            if err or not text:
                continue
            
        # --- Normalize Custom Templates (e.g. {{swpage}}, {{bwpage}}) ---
        text = normalize_page_templates(text, session)
            
        # --- Skip redirects ---
        if re.match(r'^\s*#redirect\s*\[\[', text, flags=re.IGNORECASE):
            continue
            
        # --- Detect {{ps|1}} proofread status (Check unproofread by default) ---
        is_proofread = has_ps1_tag(text)
        if is_proofread:
            proofread_count += 1

        wikitext_cache[title] = text
        route_map[title] = {
            "pdf_pages": [],
            "old_texts": {},
            "needs_split": False,
            "is_proofread": is_proofread,
            "selected": not is_proofread
        }
        
        tags = list(re.finditer(r'(\{\{page\|(.*?)\}\})', text, re.IGNORECASE))
        
        for match in tags:
            params = match.group(2)
            label = params.split('|')[0].strip()
            page_check = re.search(r'page\s*=\s*(\d+)', params, re.IGNORECASE)
            file_check = re.search(r'file\s*=\s*([^|}\n]+)', params, re.IGNORECASE)
            
            if page_check and file_check:
                pdf_num = int(page_check.group(1))
                filename = file_check.group(1).strip()
                
                if not master_pdf_filename:
                    master_pdf_filename = filename
                
                route_map[title]["pdf_pages"].append({
                    "pdf_num": pdf_num,
                    "label": label
                })
                
                old_text = extract_page_content(text, pdf_num)
                route_map[title]["old_texts"][pdf_num] = old_text

    # --- Resolve Duplicate Pages ---
    pdf_to_chapters = {}
    for ch in subpages:
        if ch not in route_map: continue
        for p in route_map[ch]["pdf_pages"]:
            pdf_num = p["pdf_num"]
            if pdf_num not in pdf_to_chapters:
                pdf_to_chapters[pdf_num] = []
            pdf_to_chapters[pdf_num].append(ch)
            
    for pdf_num, chapters in pdf_to_chapters.items():
        if len(chapters) > 1:
            # Sort by number of mapped pages ascending (standalone pages win over multi-page spans)
            chapters.sort(key=lambda c: len(route_map[c]["pdf_pages"]))
            winner = chapters[0]
            losers = chapters[1:]
            
            for loser in losers:
                # Remove from the route_map
                route_map[loser]["pdf_pages"] = [p for p in route_map[loser]["pdf_pages"] if p["pdf_num"] != pdf_num]
                route_map[loser]["old_texts"].pop(pdf_num, None)
                
                # Remove the {{page|...}} tag from local wikitext copy
                pattern = re.compile(rf'\{{\{{page\|[^}}]*?page\s*=\s*{pdf_num}[^}}]*\}}\}}\s*', re.IGNORECASE)
                wikitext_cache[loser] = pattern.sub('', wikitext_cache[loser])

    # --- Evaluate Split Logic AFTER Duplicate Resolution ---
    for ch in route_map:
        text = wikitext_cache.get(ch, "")
        stripped_text = text.lstrip()
        
        # Ignore common leading tags that shouldn't trigger a split
        prefix_pattern = r'^(?:<accesscontrol>.*?</accesscontrol>\s*|\{\{(?:header|Publicationinfo)(?:[^{}]|\{\{[^}]*\}\})*\}\}\s*)*'
        clean_text = re.sub(prefix_pattern, '', stripped_text, flags=re.IGNORECASE | re.DOTALL)
        
        if clean_text and not clean_text.lower().startswith("{{page|"):
            route_map[ch]["needs_split"] = True

    # --- Re-sort subpages strictly by their lowest PDF page number ---
    sorted_subpages = []
    for sp in subpages:
        if sp not in route_map: continue
        pages = route_map[sp].get("pdf_pages", [])
        if pages:
            min_page = min(p["pdf_num"] for p in pages)
            sorted_subpages.append((min_page, sp))
        else:
            sorted_subpages.append((999999, sp)) # Push unmapped pages to the end

    sorted_subpages.sort(key=lambda x: x[0])
    ordered_subpages = [sp for _, sp in sorted_subpages]

    # --- Save a text file per chapter in the local PDF directory ---
    if master_pdf_filename:
        local_pdf_path = find_local_pdf(master_pdf_filename, input_folder)
        if local_pdf_path:
            pdf_dir = os.path.dirname(local_pdf_path)
            for sp in ordered_subpages:
                safe_sp = sp.replace("/", "_")
                ch_file_path = os.path.join(pdf_dir, f"{safe_sp}.txt")
                with open(ch_file_path, "w", encoding="utf-8") as f:
                    f.write(wikitext_cache.get(sp, ""))

    return route_map, master_pdf_filename, wikitext_cache, ordered_subpages, proofread_count

def resolve_pdf_path(state, root_folder):
    """Returns custom_pdf_path from state if valid, or the single unambiguous match in root_folder."""
    resolved, _ = resolve_pdf_candidates(state, root_folder)
    return resolved

def render_ocr_telemetry(pages_to_process, page_futures, shared_results, shared_log_list, ui_holders):
    """Updates the live metric cards, straggler radar, full-height color-coded page grid, and filtered warning log."""
    total_pages = len(pages_to_process)
    docai_pages = set()
    error_pages = set()
    skipped_cached_pages = set()
    warning_logs = []

    for msg in shared_log_list:
        if any(w in msg for w in ["⚠️", "❌", "🚨", "🤖"]):
            warning_logs.append(msg)
        m = re.search(r'Page\s+(\d+)', msg)
        if m:
            p = int(m.group(1))
            if "Falling back to DocAI" in msg or "DocAI Only Mode" in msg:
                docai_pages.add(p)
            if "❌ SKIPPING" in msg or "🚨" in msg:
                error_pages.add(p)
            if "⏩ Skipping" in msg:
                skipped_cached_pages.add(p)

    completed_count = 0
    running_pages = []
    unfinished_pages = []
    badges_html = []

    for p in pages_to_process:
        f = page_futures[p]
        val = shared_results.get(str(p))

        if f.done():
            completed_count += 1
            if p in error_pages or (val == "" and str(p) in shared_results):
                bg, fg, border, title = "#ffebee", "#c62828", "#ef9a9a", "Error / Failed"
            elif p in docai_pages:
                bg, fg, border, title = "#fff8e1", "#f57f17", "#ffe082", "DocAI Fallback"
            elif p in skipped_cached_pages:
                bg, fg, border, title = "#e0f2f1", "#00695c", "#80cbc4", "Resumed from Cache"
            else:
                bg, fg, border, title = "#e8f5e9", "#2e7d32", "#a5d6a7", "Gemini Success"
        elif f.running():
            running_pages.append(p)
            unfinished_pages.append(p)
            bg, fg, border, title = "#e3f2fd", "#1565c0", "#90caf9", "Running Now"
        else:
            unfinished_pages.append(p)
            bg, fg, border, title = "#f5f5f5", "#757575", "#e0e0e0", "Queued"

        badges_html.append(
            f'<span title="Page {p}: {title}" style="display:inline-block; width:38px; text-align:center; '
            f'margin:2px; padding:3px 0; border-radius:4px; font-size:11px; font-weight:600; font-family:monospace; '
            f'background:{bg}; color:{fg}; border:1px solid {border};">{p}</span>'
        )

    ui_holders["progress"].progress(completed_count / total_pages if total_pages > 0 else 1.0)

    # 1. Metric Cards
    ui_holders["m_done"].metric("✅ Completed", f"{completed_count} / {total_pages}")
    ui_holders["m_flight"].metric("⚡ Running Now", len(running_pages))
    ui_holders["m_docai"].metric("🤖 DocAI Fallbacks", len(docai_pages))
    ui_holders["m_err"].metric("❌ Errors", len(error_pages))

    # 2. Only show straggler list when <= 15 pages remain at the very end
    if 0 < len(unfinished_pages) <= 15:
        straggler_str = ", ".join(str(p) for p in unfinished_pages)
        ui_holders["stragglers"].info(f"⏳ **Waiting on final {len(unfinished_pages)} page(s):** `{straggler_str}`")
    else:
        ui_holders["stragglers"].empty()

    # 3. Full-View Color-Coded Page Heatmap (No max-height or scrollbar)
    legend = (
        '<div style="margin-bottom:6px; font-size:12px;">'
        '<b>Legend:</b> '
        '<span style="background:#e8f5e9;color:#2e7d32;padding:2px 6px;border-radius:4px;border:1px solid #a5d6a7;">🟩 Gemini</span> '
        '<span style="background:#e0f2f1;color:#00695c;padding:2px 6px;border-radius:4px;border:1px solid #80cbc4;">🧼 Resumed</span> '
        '<span style="background:#fff8e1;color:#f57f17;padding:2px 6px;border-radius:4px;border:1px solid #ffe082;">🟨 DocAI Fallback</span> '
        '<span style="background:#e3f2fd;color:#1565c0;padding:2px 6px;border-radius:4px;border:1px solid #90caf9;">🟦 Running</span> '
        '<span style="background:#f5f5f5;color:#757575;padding:2px 6px;border-radius:4px;border:1px solid #e0e0e0;">⬜ Queued</span> '
        '<span style="background:#ffebee;color:#c62828;padding:2px 6px;border-radius:4px;border:1px solid #ef9a9a;">🟥 Error</span>'
        '</div>'
    )
    grid_box = (
        f'{legend}<div style="line-height:1.4; padding:8px; '
        f'border:1px solid rgba(128,128,128,0.25); border-radius:6px;">{"".join(badges_html)}</div>'
    )
    ui_holders["grid"].markdown(grid_box, unsafe_allow_html=True)

    # 4. Filtered Warnings & Fallbacks Log
    if warning_logs:
        ui_holders["warnings"].code("\n".join(warning_logs[-100:]), language="text")
    else:
        ui_holders["warnings"].caption("🎉 No warnings, blocks, or DocAI fallbacks triggered so far.")

    return completed_count == total_pages

def upload_subpages_parallel(subpages_to_upload, pdf_dir, safe_title, state, session, progress_bar, status_text, log_container, max_workers=2):
    """Uploads chapters with low concurrency using a cached CSRF token to avoid MediaWiki DB deadlocks."""
    state_lock = threading.Lock()
    if "uploaded_subpages" not in state:
        state["uploaded_subpages"] = []

    # Warm up the cached CSRF token once before threads start
    get_csrf_token(session)

    total = len(subpages_to_upload)
    results_log = []
    spam_blocked = False
    hard_failures = []

    def _upload_one(sp):
        nonlocal spam_blocked
        safe_sp = sp.replace("/", "_")
        ch_file_path = os.path.join(pdf_dir, f"{safe_sp}.txt")
        if not os.path.exists(ch_file_path):
            return ("MISSING", sp, "Local file missing")

        with open(ch_file_path, "r", encoding="utf-8") as f:
            final_wikitext = f.read()

        for attempt in range(4):
            try:
                res = upload_to_bahaiworks(sp, final_wikitext, "Bot: Parallel Batch Reproofread", session=session)
            except Exception as e:
                res = {"error": str(e)}

            if res.get('edit', {}).get('result') == 'Success':
                with state_lock:
                    if sp not in state["uploaded_subpages"]:
                        state["uploaded_subpages"].append(sp)
                    save_book_state(safe_title, state)
                return ("SUCCESS", sp, None)
            else:
                err_str = str(res)
                if "spam filter" in err_str.lower():
                    if attempt == 0:
                        trigger_match = re.search(r'triggered our spam filter:\s*([^\s\'"}]+)', err_str, re.IGNORECASE)
                        if trigger_match:
                            bad_domain = trigger_match.group(1).strip()
                            url_pattern = re.compile(rf'(?<!<nowiki>)(?:https?://|www\.)?[^\s<>\[\]"\'|]*{re.escape(bad_domain)}[^\s<>\[\]"\'|]*', re.IGNORECASE)
                            final_wikitext = url_pattern.sub(lambda m: f"<nowiki>{m.group(0)}</nowiki>", final_wikitext)
                            with open(ch_file_path, "w", encoding="utf-8") as f:
                                f.write(final_wikitext)
                            results_log.append(f"⚠️ Wrapped spam trigger `{bad_domain}` in `<nowiki>` on `{sp}` and retrying...")
                            continue
                    spam_blocked = True
                    return ("SPAM_BLOCKED", sp, err_str)

                if attempt < 3:
                    time.sleep(2 * (attempt + 1))
                    continue
                return ("FAILED", sp, err_str)

        return ("FAILED", sp, "Unknown upload error")

    executor = concurrent.futures.ThreadPoolExecutor(max_workers=max_workers)
    futures = {executor.submit(_upload_one, sp): sp for sp in subpages_to_upload}

    while True:
        done_count = sum(1 for f in futures if f.done())
        progress_bar.progress(done_count / total if total > 0 else 1.0)
        status_text.markdown(f"**Uploading Concurrently ({max_workers} workers):** `{done_count} / {total}` chapters finished")
        if done_count == total:
            break
        time.sleep(0.3)

    executor.shutdown(wait=True)

    for f, sp in futures.items():
        status, _, detail = f.result()
        if status == "MISSING":
            log_container.error(f"❌ Local file missing for {sp}")
            hard_failures.append((sp, detail))
        elif status == "SPAM_BLOCKED":
            log_container.error(f"❌ Spam filter blocked {sp}: {detail}")
        elif status == "FAILED":
            log_container.error(f"❌ Upload failed for {sp}: {detail}")
            hard_failures.append((sp, detail))

    for msg in results_log:
        log_container.warning(msg)

    return spam_blocked, hard_failures


BOOK_BATCH_STATE_PATH = Path(project_root) / "book_batch_jobs.json"


def _build_page_to_chapter_map(route_map, subpages):
    """Maps str(pdf_page_num) -> chapter short title for Gemini running-head stripping."""
    mapping = {}
    for ch in subpages:
        ch_short = ch.split('/')[-1]
        for p in route_map.get(ch, {}).get("pdf_pages", []):
            p_num = str(p["pdf_num"])
            if p_num not in mapping:
                mapping[p_num] = ch_short
    return mapping


def _apply_book_batch_run(run_id):
    """Downloads batch outputs, runs DocAI fallback on blocked pages, and writes each book's master_*.json."""
    prog = st.progress(0)
    status_box = st.container(border=True)
    log_area = st.empty()

    def _cb(msg, pct):
        log_area.info(msg)
        prog.progress(min(1.0, max(0.0, pct)))

    updated_run, ingested_cnt, fallback_items = ingest_periodical_batch_results(
        run_id, state_path=BOOK_BATCH_STATE_PATH, progress_callback=_cb
    )
    books = updated_run.get("issues", [])

    if fallback_items:
        status_box.warning(f"🤖 Running DocAI fallback for **{len(fallback_items)}** blocked/missing page(s)...")
        fb_prog = st.progress(0)
        run_docai_fallback_for_items(
            books,
            fallback_items,
            max_workers=10,
            progress_callback=lambda done, total: fb_prog.progress(done / total if total else 1.0),
        )

    saved_books = 0
    for bk in books:
        if bk.get("uploaded"):
            continue
        temp_path = bk["temp_master_path"]
        master_path = bk["master_json_path"]
        if not os.path.exists(temp_path):
            status_box.warning(f"⚠️ No checkpoint found for `{bk['wiki_title']}` — skipping.")
            continue
        try:
            with open(temp_path, "r", encoding="utf-8") as f:
                new_data = {str(k): v for k, v in json.load(f).items() if isinstance(v, str) and v.strip()}
        except Exception as e:
            status_box.error(f"❌ Could not read checkpoint for `{bk['wiki_title']}`: {e}")
            continue

        if not new_data:
            status_box.warning(f"⚠️ 0 non-empty pages for `{bk['wiki_title']}` — skipping.")
            continue

        merged = {}
        if os.path.exists(master_path):
            try:
                with open(master_path, "r", encoding="utf-8") as f:
                    merged = json.load(f)
            except Exception:
                merged = {}
        merged.update(new_data)
        with open(master_path, "w", encoding="utf-8") as f:
            json.dump(merged, f, indent=4)

        try:
            os.remove(temp_path)
        except OSError:
            pass

        mark_batch_issue_uploaded(run_id, bk["wiki_title"], state_path=BOOK_BATCH_STATE_PATH)
        status_box.success(f"✅ Saved Master JSON for `{bk['wiki_title']}` ({len(new_data)} pages) → `{os.path.basename(master_path)}`")
        saved_books += 1

    st.success(f"🎉 Saved Master JSON for **{saved_books}** book(s)! You can now run Steps 3–4 (or Production Loop).")
    st.rerun()


def _poll_book_batch_until_ready(run_id, poll_interval_sec=60):
    """Polls a Book Batch Run every `poll_interval_sec`s and saves Master JSONs once all shards finish."""
    st.info("🔁 Auto-polling Gemini Batch API. Reload or close this tab anytime to stop polling without affecting Google Batch jobs.")
    status_holder = st.empty()
    countdown_holder = st.empty()

    while True:
        try:
            updated_run = refresh_periodical_batch_run(run_id, state_path=BOOK_BATCH_STATE_PATH)
        except Exception as e:
            status_holder.warning(f"⚠️ Transient poll error ({e}). Will retry on next tick...")
            for rem in range(poll_interval_sec, 0, -1):
                countdown_holder.caption(f"Next check in {rem}s...")
                time.sleep(1)
            continue

        shards = updated_run.get("shards", [])
        succ_shards = sum(1 for s in shards if s.get("state") in ("JOB_STATE_SUCCEEDED", "JOB_STATE_PARTIALLY_SUCCEEDED"))
        failed_shards = sum(1 for s in shards if s.get("state") in ("JOB_STATE_FAILED", "JOB_STATE_CANCELLED", "JOB_STATE_EXPIRED"))
        all_terminal = bool(shards) and all(s.get("state") in BATCH_TERMINAL_STATES for s in shards)

        shard_summary = ", ".join(
            f"S{s.get('shard_index', 0) + 1}: `{s.get('state', '?').replace('JOB_STATE_', '')}` ({s.get('page_count', 0)}p)"
            for s in shards
        )
        status_holder.markdown(
            f"**Last checked at `{time.strftime('%H:%M:%S')}`** — Shards: **{succ_shards}/{len(shards)}** succeeded"
            + (f" ({failed_shards} failed/cancelled)" if failed_shards else "")
            + f"  \n{shard_summary}"
        )

        if all_terminal:
            countdown_holder.empty()
            if succ_shards > 0:
                _apply_book_batch_run(run_id)
            else:
                st.error("❌ All shards ended without succeeding. Nothing to download.")
            return

        for rem in range(poll_interval_sec, 0, -1):
            countdown_holder.caption(f"Next check in {rem}s...")
            time.sleep(1)


def render_book_batch_panel(key_prefix="bk"):
    """Renders the full-width persistent Async Gemini Batch Jobs panel for Book Re-Proofreader."""
    runs = load_periodical_batch_registry(BOOK_BATCH_STATE_PATH)
    if not runs:
        return

    with st.expander(f"📦 Async Book Batch Jobs ({len(runs)} saved)", expanded=True):
        for run in runs:
            run_id = run["run_id"]
            shards = run.get("shards", [])
            books = run.get("issues", [])
            succ_shards = sum(1 for s in shards if s.get("state") in ("JOB_STATE_SUCCEEDED", "JOB_STATE_PARTIALLY_SUCCEEDED"))
            failed_shards = sum(1 for s in shards if s.get("state") in ("JOB_STATE_FAILED", "JOB_STATE_CANCELLED", "JOB_STATE_EXPIRED"))
            all_terminal = bool(shards) and all(s.get("state") in BATCH_TERMINAL_STATES for s in shards)
            saved_books = sum(1 for b in books if b.get("uploaded"))

            with st.container(border=True):
                st.markdown(
                    f"**`{run.get('display_name', run_id)}`** — "
                    f"**{len(books)}** book(s) (**{run.get('submitted_pages', 0)}** submitted / **{run.get('total_pages', 0)}** total pages) | "
                    f"Shards: **{succ_shards}/{len(shards)}** succeeded"
                    + (f" ({failed_shards} failed/cancelled)" if failed_shards else "")
                    + f" | Master JSONs Saved: **{saved_books}/{len(books)}**"
                )
                shard_summary = ", ".join(
                    f"S{s.get('shard_index', 0) + 1}: `{s.get('state', '?').replace('JOB_STATE_', '')}` ({s.get('page_count', 0)}p)"
                    for s in shards
                )
                st.caption(f"Created: {run.get('created_at', '')[:19]} UTC | {shard_summary}")

                bc1, bc2, bc3, bc4, bc5 = st.columns([1.2, 1.3, 2.3, 1.0, 1.0])
                with bc1:
                    refresh_clicked = st.button("🔄 Refresh", key=f"{key_prefix}_bref_{run_id}", width='stretch')
                with bc2:
                    poll_clicked = st.button(
                        "🔁 Poll for Me",
                        key=f"{key_prefix}_bpoll_{run_id}",
                        disabled=all_terminal,
                        width='stretch',
                        help="Polls every 60s and automatically downloads, runs DocAI rescue, and saves Master JSONs when done.",
                    )
                with bc3:
                    can_apply = all_terminal and succ_shards > 0 and saved_books < len(books)
                    apply_clicked = st.button(
                        "⬇️ Download, DocAI Rescue & Save Master JSON" if all_terminal else "⏳ Waiting for All Shards...",
                        key=f"{key_prefix}_bapply_{run_id}",
                        type="primary",
                        disabled=not can_apply,
                        width='stretch',
                    )
                with bc4:
                    cancel_clicked = st.button("🛑 Cancel", key=f"{key_prefix}_bcancel_{run_id}", disabled=all_terminal, width='stretch')
                with bc5:
                    remove_clicked = st.button("🗑️ Remove", key=f"{key_prefix}_brem_{run_id}", width='stretch')

                if refresh_clicked:
                    with st.spinner("Polling Gemini Batch API..."):
                        refresh_periodical_batch_run(run_id, state_path=BOOK_BATCH_STATE_PATH)
                    st.rerun()
                if poll_clicked:
                    _poll_book_batch_until_ready(run_id, poll_interval_sec=60)
                if apply_clicked:
                    _apply_book_batch_run(run_id)
                if cancel_clicked:
                    with st.spinner("Cancelling active shards..."):
                        cancel_periodical_batch_run(run_id, state_path=BOOK_BATCH_STATE_PATH)
                    st.rerun()
                if remove_clicked:
                    remove_periodical_batch_run(run_id, state_path=BOOK_BATCH_STATE_PATH)
                    st.rerun()


# ==============================================================================
# 3. UI & MAIN LOGIC
# ==============================================================================

st.title("📚 Book Re-Proofreader (Parallel Batch)")

st.sidebar.header("Configuration")
execution_mode = st.sidebar.radio("Execution Mode", ["1 Book (Test)", "All Books (Production)"])
input_folder = st.sidebar.text_input("Local PDF Root Folder", value="/home/sarah/Desktop/Projects/Bahai.works/English/")
ocr_strategy = st.sidebar.radio("OCR Strategy", ["Gemini (Default)", "DocAI Only"])

session = requests.Session()
try:
    get_csrf_token(session)
except Exception as e:
    st.error(f"Authentication Failed: {e}")
    st.stop()

# --- Master Queue Display ---
queue_data = load_queue()

def reset_book_cache(book_title, root_folder):
    """Deletes the local state JSON and any generated chapter .txt files for a book."""
    safe_t = book_title.replace("/", "_")
    state_file = os.path.join(CACHE_DIR, f"{safe_t}_state.json")
    state_to_delete = load_book_state(safe_t)
    master_pdf = state_to_delete.get("master_pdf")
    if master_pdf:
        local_pdf_path = resolve_pdf_path(state_to_delete, root_folder)
        if local_pdf_path:
            pdf_dir = os.path.dirname(local_pdf_path)
            for sp in state_to_delete.get("subpages", []):
                safe_sp = sp.replace("/", "_")
                ch_file_path = os.path.join(pdf_dir, f"{safe_sp}.txt")
                if os.path.exists(ch_file_path):
                    os.remove(ch_file_path)
    if os.path.exists(state_file):
        os.remove(state_file)

tab_main, tab_nomap, tab_single = st.tabs([
    "📚 Re-Proofreader Pipeline",
    "🛠️ Fix 'No Map' Books",
    "🎯 Single Page Fixer"
])

with tab_nomap:
    st.subheader("🛠️ One-Stop 'No Map' Recovery (Page 02 + Page 03 Consolidated)")
    st.caption("Automatically calibrates offsets, generates fallback OCR `.txt` with live progress, imports the existing Wiki TOC, and splits/uploads `{{page}}` tags.")

    no_map_books = sorted([
        title for title, data in queue_data.items()
        if "NO MAP" in data.get("status", "").upper()
    ])
    all_queue_books = sorted(list(queue_data.keys()))
    dropdown_books = no_map_books if no_map_books else all_queue_books

    nm_col1, nm_col2 = st.columns([2, 3])
    with nm_col1:
        nm_book = st.selectbox(
            f"1. Select Book ({len(no_map_books)} 'ERROR: No Map' in queue)",
            options=dropdown_books,
            key="nm_selected_book"
        )

    # Reset splitter state when switching books
    if st.session_state.get("nm_active_book") != nm_book:
        st.session_state["nm_active_book"] = nm_book
        for k in ["nm_pdf_path", "nm_pdf_input_box", "nm_offset", "nm_is_double", "nm_calibrated", "nm_toc_list", "nm_is_copyright", "nm_page_map", "nm_page_order", "nm_splitter_indices"]:
            st.session_state.pop(k, None)
        if nm_book:
            guessed_pdf = find_local_pdf(f"{nm_book}.pdf", input_folder)
            if guessed_pdf:
                st.session_state["nm_pdf_path"] = guessed_pdf
                st.session_state["nm_pdf_input_box"] = guessed_pdf

    with nm_col2:
        if "nm_pdf_input_box" not in st.session_state:
            st.session_state["nm_pdf_input_box"] = st.session_state.get("nm_pdf_path", "")
        nm_pdf_input = st.text_input(
            "2. Full Local PDF Path (Auto-searched in Root Folder if found)",
            placeholder="/path/to/Book.pdf",
            key="nm_pdf_input_box"
        )
        clean_nm_pdf = nm_pdf_input.strip().strip('"').strip("'")
        if clean_nm_pdf != st.session_state.get("nm_pdf_path", ""):
            st.session_state["nm_pdf_path"] = clean_nm_pdf

    valid_pdf = bool(clean_nm_pdf and os.path.isfile(clean_nm_pdf) and clean_nm_pdf.lower().endswith(".pdf"))
    if clean_nm_pdf and not valid_pdf:
        st.error(f"❌ File not found or not a PDF: `{clean_nm_pdf}`")

    if valid_pdf:
        txt_output_path = clean_nm_pdf[:-4] + ".txt"
        txt_already_exists = os.path.exists(txt_output_path)

        # Calibrate only when explicitly requested
        if st.button("🔍 Auto-Calibrate Offset & Fetch Wiki TOC", width="stretch"):
            with st.spinner("🔍 Auto-detecting page offset, double-page layout, and Wiki TOC..."):
                try:
                    with fitz.open(clean_nm_pdf) as pdf:
                        total_pages = len(pdf)
                    start_off, is_dbl = calculate_start_offset(clean_nm_pdf, total_pages)
                    st.session_state["nm_offset"] = start_off if start_off else 1
                    st.session_state["nm_is_double"] = bool(is_dbl)
                except Exception as e:
                    st.warning(f"Auto-calibration fallback used: {e}")
                    st.session_state["nm_offset"] = 1
                    st.session_state["nm_is_double"] = False

                toc_items, has_restricted, toc_err = parse_wiki_toc_for_recovery(nm_book, session=session)
                if toc_err:
                    st.error(f"⚠️ Wiki TOC fetch warning: {toc_err}")
                    st.session_state["nm_toc_list"] = []
                    st.session_state["nm_is_copyright"] = False
                else:
                    st.session_state["nm_toc_list"] = toc_items
                    st.session_state["nm_is_copyright"] = has_restricted

                st.session_state["nm_calibrated"] = True

        with st.container(border=True):
            st.markdown("#### Step A: Prep & Generate Fallback OCR `.txt`")
            c_cfg1, c_cfg2, c_cfg3, c_cfg4, c_cfg5 = st.columns([1.2, 1.5, 1.2, 1.2, 1.5])
            with c_cfg1:
                nm_offset_val = st.number_input(
                    "Offset (Index of Page 1)",
                    min_value=0,
                    value=int(st.session_state.get("nm_offset", 1)),
                    help="0-based index where printed Page 1 starts (same as Page 02 Prep tab)."
                )
            with c_cfg2:
                nm_ranges_str = st.text_input(
                    "Unnumbered Ranges",
                    value="",
                    placeholder="e.g. 48-52, 102-105",
                    help="Optional 0-based PDF page ranges for unnumbered illustrations."
                )
            with c_cfg3:
                nm_lang = st.selectbox("OCR Language", ["eng", "deu", "fra", "fas", "ara"], index=0)
            with c_cfg4:
                st.write("")
                nm_is_dbl = st.checkbox("2-Up Double Page?", value=st.session_state.get("nm_is_double", False))
                nm_use_text_layer = st.checkbox("Use Embedded Text Layer", value=False, help="Skip Tesseract if PDF has clean digital text.")
            with c_cfg5:
                st.write("")
                nm_is_copy = st.checkbox("Copyright Protected?", value=st.session_state.get("nm_is_copyright", False))
                st.session_state["nm_is_copyright"] = nm_is_copy

            btn_col1, btn_col2 = st.columns([2, 2])
            with btn_col1:
                run_prep_label = "🔄 Re-Run OCR & Load Splitter" if txt_already_exists else "🚀 Run OCR & Load Chapter Splitter"
                run_prep_clicked = st.button(run_prep_label, type="primary", width="stretch")
            with btn_col2:
                skip_ocr_clicked = False
                if txt_already_exists:
                    skip_ocr_clicked = st.button("⚡ Existing `.txt` Found — Load Splitter Immediately", width="stretch")

            if run_prep_clicked:
                active_pdf_path = clean_nm_pdf
                final_offset = nm_offset_val
                prog_bar = st.progress(0, text="Starting preparation...")
                status_box = st.empty()

                # 1. Optional 2-up split
                if nm_is_dbl:
                    status_box.info("✂️ Splitting 2-up double-page spreads...")
                    s_start, s_end = analyze_split_boundaries(active_pdf_path)
                    split_name = f"split_{os.path.basename(active_pdf_path)}"
                    split_path = os.path.join(os.path.dirname(active_pdf_path), split_name)
                    if split_pdf_doubles(active_pdf_path, split_path, s_start, s_end):
                        active_pdf_path = split_path
                        st.session_state["nm_pdf_path"] = active_pdf_path
                        st.session_state["nm_pdf_input_box"] = active_pdf_path
                        with fitz.open(active_pdf_path) as pdf:
                            recalc_start, _ = calculate_start_offset(active_pdf_path, len(pdf))
                            final_offset = recalc_start if recalc_start else 0
                        st.toast(f"Split complete! Re-calibrated offset: {final_offset}")
                    else:
                        st.error("Failed to split double-page PDF.")
                        st.stop()

                # 2. Parse illustration ranges
                ranges_list = []
                if nm_ranges_str.strip():
                    for r in nm_ranges_str.split(","):
                        if "-" in r:
                            s, e = r.split("-")
                            ranges_list.append((int(s.strip()), int(e.strip())))

                config = OcrConfig(
                    has_cover_image=True,
                    first_numbered_page_index=final_offset,
                    illustration_ranges=ranges_list,
                    language=nm_lang
                )
                ocr_eng = OcrEngine(active_pdf_path)

                # 3. Run OCR or Text Layer with live progress bar
                if nm_use_text_layer:
                    def _tl_cb(done, total):
                        prog_bar.progress(done / total if total else 1.0, text=f"Extracting text layer: Page {done}/{total}")
                    txt_output_path = ocr_eng.extract_text_layer(config, progress_callback=_tl_cb)
                else:
                    status_box.info("🖼️ Rendering PDF pages to 300 DPI images via pdftoppm (parallel chunks)...")
                    prog_bar.progress(0.05, text="Rendering PDF pages to PNGs...")
                    total_imgs = ocr_eng.generate_images()
                    status_box.info(f"🔍 Running parallel Tesseract OCR across {total_imgs} pages...")

                    def _ocr_cb(done, total):
                        pct = 0.1 + 0.85 * (done / total if total else 1.0)
                        prog_bar.progress(pct, text=f"Tesseract OCR: {done}/{total} pages completed")

                    txt_output_path = ocr_eng.run_ocr(config, progress_callback=_ocr_cb)
                    prog_bar.progress(0.98, text="Cleaning up temporary images...")
                    ocr_eng.cleanup(config)

                prog_bar.progress(1.0, text="✅ Fallback .txt generation complete!")
                status_box.success(f"Saved `{os.path.basename(txt_output_path)}`")
                for k in ["nm_page_map", "nm_page_order", "nm_splitter_indices"]:
                    st.session_state.pop(k, None)
                skip_ocr_clicked = True

            if skip_ocr_clicked and os.path.exists(txt_output_path):
                p_map, p_order = parse_text_file(txt_output_path)
                st.session_state["nm_page_map"] = p_map
                st.session_state["nm_page_order"] = p_order
                st.session_state.pop("nm_splitter_indices", None)
                st.rerun()

        # --- STEP B: INTERACTIVE CHAPTER SPLITTER ---
        if "nm_page_map" in st.session_state and st.session_state.get("nm_toc_list"):
            st.divider()
            st.markdown(f"#### Step B: Verify Chapter Start Pages & Upload (`{len(st.session_state['nm_toc_list'])}` chapters)")

            page_map = st.session_state["nm_page_map"]
            page_order = st.session_state["nm_page_order"]
            toc_list = [
                item for item in st.session_state["nm_toc_list"]
                if item.get("page_name") and str(item.get("page_name")).strip() != ""
            ]

            if not page_order:
                st.error("No `{{page|...}}` tags found in the `.txt` file.")
            else:
                if "nm_splitter_indices" not in st.session_state:
                    indices = {}
                    last_valid_idx = 0
                    for i, item in enumerate(toc_list):
                        title = item["title"]
                        raw_range = str(item.get("page_range", "")).strip()
                        guess = raw_range.split("-")[0].strip() if "-" in raw_range else (raw_range or None)

                        if title.lower() in ["preface", "contents", "introduction", "foreword"] and not guess:
                            guess = find_best_match_for_title(title, page_map, page_order, search_all=False)
                        elif not guess:
                            guess = find_best_match_for_title(title, page_map, page_order, search_all=True, min_index=last_valid_idx)

                        if guess and guess in page_order:
                            idx = page_order.index(guess)
                            if idx < last_valid_idx and not raw_range:
                                idx = last_valid_idx
                        else:
                            idx = last_valid_idx

                        indices[i] = idx
                        last_valid_idx = idx
                    st.session_state["nm_splitter_indices"] = indices

                def _nm_adjust_idx(i, direction):
                    curr = st.session_state["nm_splitter_indices"][i]
                    new = curr + direction
                    if 0 <= new < len(page_order):
                        st.session_state["nm_splitter_indices"][i] = new
                        st.session_state[f"nm_lbl_{i}"] = page_order[new]

                def _nm_set_lbl(i):
                    typed = st.session_state.get(f"nm_lbl_{i}", "").strip()
                    if typed in page_order:
                        st.session_state["nm_splitter_indices"][i] = page_order.index(typed)

                for i, item in enumerate(toc_list):
                    curr_idx = st.session_state["nm_splitter_indices"][i]
                    curr_lbl = page_order[curr_idx]
                    if f"nm_lbl_{i}" not in st.session_state:
                        st.session_state[f"nm_lbl_{i}"] = curr_lbl

                    c_title, c_nav, c_prev = st.columns([2, 1, 4])
                    with c_title:
                        st.subheader(item.get("page_name", item["title"]))
                        st.caption(f"Hint: {item.get('page_range') or 'Auto-matched'}")
                    with c_nav:
                        st.text_input(
                            "Page Tag",
                            key=f"nm_lbl_{i}",
                            on_change=_nm_set_lbl,
                            args=(i,)
                        )
                        b_m, b_p = st.columns(2)
                        with b_m:
                            st.button("◀", key=f"nm_prev_{i}", width="stretch", on_click=_nm_adjust_idx, args=(i, -1))
                        with b_p:
                            st.button("▶", key=f"nm_next_{i}", width="stretch", on_click=_nm_adjust_idx, args=(i, 1))
                    with c_prev:
                        p_text = page_map.get(curr_lbl, "Error: Content missing")
                        st.text_area("Preview", value=p_text[:400] + "...", height=120, key=f"nm_pv_{i}_{curr_idx}", disabled=True)
                    st.divider()

                if st.button("✂️ Split, Upload to Bahai.works & Reset to PENDING", type="primary", width="stretch"):
                    target_base = nm_book
                    pdf_filename = os.path.basename(st.session_state["nm_pdf_path"])
                    is_copyright = st.session_state.get("nm_is_copyright", False)

                    if is_copyright:
                        access_group = target_base.replace(" ", "")
                        header_content = f"<accesscontrol>Access:{access_group}</accesscontrol>{{{{Publicationinfo}}}}\n"
                    else:
                        header_content = "{{Publicationinfo}}\n"

                    up_prog = st.progress(0)
                    up_status = st.empty()

                    try:
                        if is_copyright:
                            file_page_title = f"File:{pdf_filename}"
                            up_status.write(f"🔒 Securing {file_page_title}...")
                            upload_to_bahaiworks(
                                file_page_title,
                                f"<accesscontrol>Access:{access_group}</accesscontrol>",
                                "Automated: Applied Access Control tag to File page",
                                check_exists=False,
                                session=session
                            )

                        final_split_data = [
                            {
                                "title": item["title"],
                                "page_name": item.get("page_name", item["title"]),
                                "start_idx": st.session_state["nm_splitter_indices"][i],
                                "original_item": item
                            }
                            for i, item in enumerate(toc_list)
                        ]

                        for i, chapter in enumerate(final_split_data):
                            start_idx = chapter["start_idx"]
                            end_idx = max(start_idx, final_split_data[i + 1]["start_idx"]) if i + 1 < len(final_split_data) else len(page_order)
                            safe_end_idx = max(start_idx, end_idx - 1)
                            chapter["original_item"]["page_range"] = f"{page_order[start_idx]}-{page_order[safe_end_idx]}"

                            up_status.write(f"Uploading `{target_base}/{chapter['page_name']}` ({i+1}/{len(final_split_data)})...")
                            raw_text = "".join(
                                page_map.get(page_order[p_idx], "") + "\n\n"
                                for p_idx in range(start_idx, end_idx)
                                if 0 <= p_idx < len(page_order)
                            )
                            full_content = f"{header_content}\n{raw_text}"
                            upload_to_bahaiworks(f"{target_base}/{chapter['page_name']}", full_content, "Splitter Upload", session=session)
                            up_prog.progress((i + 1) / len(final_split_data))

                        # Save toc.json alongside PDF
                        toc_path = os.path.join(os.path.dirname(st.session_state["nm_pdf_path"]), "toc.json")
                        with open(toc_path, "w", encoding="utf-8") as f:
                            json.dump(st.session_state["nm_toc_list"], f, indent=2, ensure_ascii=False)

                        # Clear cached state, save custom_pdf_path, and mark book PENDING in queue
                        reset_book_cache(target_base, input_folder)
                        new_state = load_book_state(target_base.replace("/", "_"))
                        new_state["custom_pdf_path"] = st.session_state["nm_pdf_path"]
                        save_book_state(target_base.replace("/", "_"), new_state)

                        queue_data[target_base] = {"status": "PENDING", "last_updated": time.time()}
                        save_queue(queue_data)
                        st.session_state["selected_book"] = target_base

                        for k in ["nm_page_map", "nm_page_order", "nm_splitter_indices", "nm_calibrated"]:
                            st.session_state.pop(k, None)

                        up_status.success(f"🎉 Uploaded all chapters for **{target_base}** and reset queue status to `PENDING`! Switch to Tab 1 ('📚 Re-Proofreader Pipeline') to run it.")
                        time.sleep(1.5)
                        st.rerun()
                    except Exception as e:
                        st.error(f"Upload failed: {e}")

with tab_single:
    st.subheader("🎯 Targeted Single-Page Proofreader")
    st.caption("Paste a Bahai.works URL (optionally with `#pg651`), pick specific printed page(s) to OCR, review/edit the text, and upload a surgical update.")

    c_url, c_fetch = st.columns([4, 1])
    with c_url:
        sp_url_input = st.text_input(
            "Bahai.works Page URL or Title",
            placeholder="https://bahai.works/Bah%C3%A1%E2%80%99%C3%AD_World/Volume_18/Hasan_Balyuzi#pg651",
            key="sp_url_input"
        )
    with c_fetch:
        st.write("")
        st.write("")
        sp_fetch_clicked = st.button("🔍 Fetch Wiki Page", type="primary", width="stretch")

    if sp_fetch_clicked:
        raw_val = sp_url_input.strip()
        if not raw_val:
            st.error("Please enter a Bahai.works URL or page title.")
        else:
            url_part, _, fragment = raw_val.partition("#")
            if "bahai.works/" in url_part:
                url_part = url_part.split("bahai.works/")[-1]
            url_part = url_part.split("?")[0]
            wiki_title = unquote(url_part).replace("_", " ").strip("/")
            anchor_hint = re.sub(r'^pg', '', unquote(fragment).strip(), flags=re.IGNORECASE)

            with st.spinner(f"🔍 Fetching `{wiki_title}`..."):
                raw_wt, err = fetch_wikitext(wiki_title, session=session)
                if err or not raw_wt:
                    st.error(f"❌ Failed to fetch `{wiki_title}`: {err or 'Empty page'}")
                else:
                    norm_wt = normalize_page_templates(raw_wt, session)
                    parsed_pages = parse_page_tags_with_slices(norm_wt)
                    if not parsed_pages:
                        st.error(f"❌ No `{{{{page|...|file=...|page=...}}}}` tags found on `{wiki_title}`.")
                    else:
                        first_pdf_name = parsed_pages[0]["filename"]
                        guessed_pdf = find_local_pdf(first_pdf_name, input_folder) or ""

                        st.session_state["sp_wiki_title"] = wiki_title
                        st.session_state["sp_wikitext"] = norm_wt
                        st.session_state["sp_parsed_pages"] = parsed_pages
                        st.session_state["sp_pdf_filename"] = first_pdf_name
                        st.session_state["sp_pdf_path_input"] = guessed_pdf
                        st.session_state["sp_ocr_results"] = {}

                        matching_defaults = [
                            f"Page {p['label']} (PDF p.{p['pdf_num']})"
                            for p in parsed_pages
                            if anchor_hint and p["label"].lower() == anchor_hint.lower()
                        ]
                        st.session_state["sp_selected_options"] = matching_defaults
                        st.rerun()

    if "sp_parsed_pages" in st.session_state:
        sp_wiki_title = st.session_state["sp_wiki_title"]
        sp_wikitext = st.session_state["sp_wikitext"]
        sp_parsed_pages = st.session_state["sp_parsed_pages"]
        sp_pdf_filename = st.session_state["sp_pdf_filename"]

        st.success(f"📄 Loaded **{sp_wiki_title}** — `{len(sp_parsed_pages)}` page tag(s) found (`{sp_pdf_filename}`)")

        with st.expander("📋 Overview of All Page Tags on This Wiki Page", expanded=False):
            overview_rows = [
                {
                    "Printed Label": p["label"],
                    "PDF Page": p["pdf_num"],
                    "Current Chars": len(p["current_text"]),
                    "Preview": (p["current_text"][:100] + "...") if len(p["current_text"]) > 100 else (p["current_text"] or "⚠️ EMPTY")
                }
                for p in sp_parsed_pages
            ]
            st.dataframe(overview_rows, width="stretch", hide_index=True)

        option_map = {
            f"Page {p['label']} (PDF p.{p['pdf_num']})": p
            for p in sp_parsed_pages
        }

        c_sel, c_pdf = st.columns([2, 3])
        with c_sel:
            selected_labels = st.multiselect(
                "1. Select Target Page(s) to Proofread",
                options=list(option_map.keys()),
                key="sp_selected_options"
            )
        with c_pdf:
            sp_pdf_path = st.text_input(
                f"2. Local PDF Path (`{sp_pdf_filename}`)",
                placeholder="/path/to/BW_Volume18.pdf",
                key="sp_pdf_path_input"
            ).strip().strip('"').strip("'")

        c_opt1, c_opt2, c_run = st.columns([1.5, 1.5, 2])
        with c_opt1:
            sp_clean_seam = st.checkbox("Clean page break seams", value=True, key="sp_clean_seam")
        with c_opt2:
            sp_update_ps1 = st.checkbox("Ensure {{ps|1}} in header", value=True, key="sp_update_ps1")
        with c_run:
            run_sp_ocr = st.button(
                f"🤖 Run OCR ({ocr_strategy}) on {len(selected_labels)} Page(s)",
                type="primary",
                width="stretch",
                disabled=(len(selected_labels) == 0)
            )

        if run_sp_ocr:
            if not sp_pdf_path or not os.path.isfile(sp_pdf_path):
                st.error(f"❌ Local PDF not found at: `{sp_pdf_path}`")
            else:
                selected_infos = [option_map[lbl] for lbl in selected_labels]
                temp_sp_path = os.path.join(CACHE_DIR, f"temp_single_page_{int(time.time())}.json")
                sp_results = {}
                sp_logs = []

                title_parts = sp_wiki_title.rsplit("/", 1)
                sp_book_title = title_parts[0] if len(title_parts) == 2 else sp_wiki_title
                sp_chapter_title = title_parts[-1]

                with st.spinner(f"🤖 Running {ocr_strategy} OCR on {len(selected_infos)} page(s)..."):
                    try:
                        with fitz.open(sp_pdf_path) as pdf_doc:
                            for p_info in selected_infos:
                                process_single_page(
                                    p_info["pdf_num"],
                                    pdf_doc,
                                    ocr_strategy,
                                    temp_sp_path,
                                    sp_results,
                                    sp_logs,
                                    book_title=sp_book_title,
                                    chapter_title=sp_chapter_title
                                )
                    finally:
                        if os.path.exists(temp_sp_path):
                            os.remove(temp_sp_path)

                fatal_logs = [m for m in sp_logs if "FATAL_RATE_LIMIT" in m]
                if fatal_logs:
                    st.error(f"❌ OCR failed: `{fatal_logs[0]}`")
                else:
                    if "sp_ocr_results" not in st.session_state:
                        st.session_state["sp_ocr_results"] = {}
                    for p_info in selected_infos:
                        p_key = str(p_info["pdf_num"])
                        ocr_text = sp_results.get(p_key, "")
                        st.session_state["sp_ocr_results"][p_key] = ocr_text
                        st.session_state[f"sp_edit_{p_key}"] = ocr_text
                    if sp_logs:
                        st.session_state["sp_last_logs"] = sp_logs
                    st.rerun()

        if st.session_state.get("sp_last_logs"):
            with st.expander("📝 OCR Worker Log", expanded=False):
                st.code("\n".join(st.session_state["sp_last_logs"]), language="text")

        # --- Review, Edit & Surgical Upload ---
        ocr_results_map = st.session_state.get("sp_ocr_results", {})
        ready_infos = [
            option_map[lbl]
            for lbl in selected_labels
            if str(option_map[lbl]["pdf_num"]) in ocr_results_map
        ]

        if ready_infos:
            st.divider()
            st.markdown("#### 3. Review, Edit & Upload")
            st.caption("Edit the OCR text below if needed (for example, trim off the start of the next article if this page ends mid-page).")

            edited_texts = {}
            for p_info in ready_infos:
                p_key = str(p_info["pdf_num"])
                st.markdown(f"**Page {p_info['label']}** (`{p_info['tag_str']}`)")
                col_old, col_new = st.columns(2)
                with col_old:
                    st.text_area(
                        "Current Wiki Text",
                        value=p_info["current_text"] or "(empty)",
                        height=280,
                        disabled=True,
                        key=f"sp_old_{p_key}"
                    )
                with col_new:
                    edited_texts[p_key] = st.text_area(
                        "New Proofread Text (Editable)",
                        height=280,
                        key=f"sp_edit_{p_key}"
                    )

            # Build stitched preview using the latest edits
            preview_wikitext = sp_wikitext
            splice_err = None
            for p_info in ready_infos:
                p_key = str(p_info["pdf_num"])
                preview_wikitext, splice_err = splice_single_page_content(
                    preview_wikitext,
                    p_info["label"],
                    p_info["pdf_num"],
                    edited_texts[p_key],
                    clean_seam=sp_clean_seam
                )
                if splice_err:
                    break

            if splice_err:
                st.error(f"❌ Splice error: {splice_err}")
            else:
                if sp_update_ps1:
                    preview_wikitext = update_header_ps_tag(preview_wikitext)

                with st.expander("👀 Preview Stitched Context Around Edited Page(s)", expanded=True):
                    for p_info in ready_infos:
                        idx_pos = preview_wikitext.find(p_info["tag_str"])
                        if idx_pos != -1:
                            start_ctx = max(0, idx_pos - 200)
                            end_ctx = min(len(preview_wikitext), idx_pos + len(p_info["tag_str"]) + len(edited_texts[str(p_info["pdf_num"])]) + 200)
                            st.code(preview_wikitext[start_ctx:end_ctx], language="text")

                page_list_str = ", ".join(p["label"] for p in ready_infos)
                if st.button(f"🚀 Upload Surgical Update (Page {page_list_str}) to Bahai.works", type="primary", width="stretch"):
                    summary = f"Targeted Proofread: Page {page_list_str}"
                    try:
                        with st.spinner(f"🚀 Uploading `{sp_wiki_title}`..."):
                            res = upload_to_bahaiworks(sp_wiki_title, preview_wikitext, summary, session=session)
                        if res.get("edit", {}).get("result") == "Success":
                            st.success(f"✅ Successfully uploaded `{sp_wiki_title}` ({summary})!")
                            st.session_state["sp_wikitext"] = preview_wikitext
                            st.session_state["sp_parsed_pages"] = parse_page_tags_with_slices(preview_wikitext)
                            st.session_state["sp_ocr_results"] = {}
                        else:
                            st.error(f"❌ Upload rejected: {res}")
                    except Exception as e:
                        st.error(f"❌ Upload failed: {e}")

with tab_main:
    col_input, col_add_btn = st.columns([4, 1])
    with col_input:
        new_book_input = st.text_input(
            "Load Book (Paste Bahai.works URL or Wiki Title)", 
            placeholder="e.g., https://bahai.works/The_B%C3%A1b_(Balyuzi) or The Báb (Balyuzi)",
            label_visibility="collapsed"
        )
    with col_add_btn:
        if st.button("🎯 Load Book", width='stretch'):
            if new_book_input.strip():
                raw_val = new_book_input.strip()
                if "bahai.works/" in raw_val:
                    raw_val = raw_val.split("bahai.works/")[-1].split("?")[0].split("#")[0]
                clean_title = unquote(raw_val).replace("_", " ").strip("/")
                
                if clean_title not in queue_data:
                    queue_data[clean_title] = {"status": "PENDING"}
                    save_queue(queue_data)
                    
                st.session_state["selected_book"] = clean_title
                st.rerun()

    if queue_data:
        with st.expander("📋 Processing Queue & Triage", expanded=True):
            # Categorize statuses so all "ERROR: ..." variations group cleanly
            def get_status_category(status_str):
                s = status_str.upper()
                if s.startswith("ERROR"): return "ERROR"
                if s in ["PENDING", "READY", "SKIPPED", "COMPLETED"]: return s
                return "OTHER"

            counts = {"ERROR": 0, "PENDING": 0, "READY": 0, "SKIPPED": 0, "COMPLETED": 0, "OTHER": 0}
            for data in queue_data.values():
                cat = get_status_category(data.get("status", "UNKNOWN"))
                counts[cat] = counts.get(cat, 0) + 1

            # Display live metrics
            m_cols = st.columns(5)
            m_cols[0].metric("🚨 Errors", counts["ERROR"])
            m_cols[1].metric("⏳ Pending", counts["PENDING"])
            m_cols[2].metric("👀 Ready (Review)", counts["READY"])
            m_cols[3].metric("⏭️ Skipped", counts["SKIPPED"])
            m_cols[4].metric("✅ Completed", counts["COMPLETED"])

            # Filter & Bulk Select Controls
            col_filter, col_select_all = st.columns([4, 1])
            with col_filter:
                all_categories = ["ERROR", "PENDING", "READY", "SKIPPED", "COMPLETED"]
                if counts["OTHER"] > 0:
                    all_categories.append("OTHER")
                default_filters = [c for c in ["ERROR", "PENDING", "READY", "SKIPPED"] if counts[c] > 0]
                if not default_filters:
                    default_filters = all_categories

                selected_categories = st.multiselect(
                    "Filter by Status Category",
                    options=all_categories,
                    default=default_filters
                )
            with col_select_all:
                st.write("")
                st.write("")
                select_all_visible = st.checkbox("Select All Visible", value=False)

            # Build filtered dataframe
            df = []
            for title, data in queue_data.items():
                raw_status = data.get("status", "UNKNOWN")
                if get_status_category(raw_status) in selected_categories:
                    df.append({
                        "Select": select_all_visible,
                        "Book Title": title,
                        "Status": raw_status
                    })

            edited_df = st.data_editor(
                df,
                width='stretch',
                height=350,
                hide_index=True,
                disabled=["Book Title", "Status"],
                column_config={
                    "Select": st.column_config.CheckboxColumn("Select", default=False),
                    "Book Title": st.column_config.TextColumn("Book Title"),
                    "Status": st.column_config.TextColumn("Status"),
                },
                key="queue_table"
            )

            # Multi-Action Toolbar
            b_col1, b_col2, b_col3 = st.columns(3)
            with b_col1:
                if st.button("🔄 Mark Fixed & Reset to PENDING", type="primary", width='stretch', help="Sets status to PENDING and wipes cached state/.txt files so the pipeline can cleanly re-run."):
                    changed = False
                    for row in edited_df:
                        if row.get("Select") and row.get("Book Title") in queue_data:
                            title = row["Book Title"]
                            reset_book_cache(title, input_folder)
                            queue_data[title]["status"] = "PENDING"
                            changed = True
                    if changed:
                        save_queue(queue_data)
                        st.rerun()

            with b_col2:
                if st.button("🚫 Mark SKIPPED", width='stretch'):
                    changed = False
                    for row in edited_df:
                        if row.get("Select") and row.get("Book Title") in queue_data:
                            queue_data[row["Book Title"]]["status"] = "SKIPPED"
                            changed = True
                    if changed:
                        save_queue(queue_data)
                        st.rerun()

            with b_col3:
                if st.button("✅ Force COMPLETED", width='stretch'):
                    changed = False
                    for row in edited_df:
                        if row.get("Select") and row.get("Book Title") in queue_data:
                            queue_data[row["Book Title"]]["status"] = "COMPLETED"
                            changed = True
                    if changed:
                        save_queue(queue_data)
                        st.rerun()

    all_books = list(queue_data.keys())
    if not all_books:
        st.warning("Queue is empty. Check your queue JSON file.")
        st.stop()

    # ==============================================================================
    # AUTOMATED PRODUCTION MODE (ALL BOOKS)
    # ==============================================================================
    if execution_mode == "All Books (Production)":
        st.divider()
        st.header("🤖 Automated Production Mode")
        
        pending_books = [b for b, d in queue_data.items() if d.get("status", "").upper() == "PENDING"]
        
        if not pending_books:
            st.session_state["auto_running"] = False
            st.success("No 'PENDING' books found in the queue.")
            st.stop()
            
        # Sort alphabetically and allow selection of starting point
        pending_books.sort()
        starting_book = st.selectbox("Start Production From:", pending_books)
        start_idx = pending_books.index(starting_book)
        target_pending_books = pending_books[start_idx:]
            
        st.info(f"Found {len(target_pending_books)} book(s) to process starting from `{starting_book}`. The script will process Steps 1-3, auto-upload if no splits are needed, and sleep for 5 minutes between books.")
        
        col_start, col_batch_n, col_batch_btn, col_stop = st.columns([1.4, 0.8, 1.8, 1.0])
        with col_start:
            if st.button("▶️ Start Automation Loop", type="primary", width='stretch'):
                st.session_state["auto_running"] = True
        with col_batch_n:
            prod_batch_n = st.number_input("Batch Books", min_value=1, max_value=100, value=min(10, len(target_pending_books)), step=1, label_visibility="collapsed")
        with col_batch_btn:
            prod_batch_submit = st.button(
                f"📦 Submit Next {int(prod_batch_n)} Book(s) to Gemini Batch API (50% Off)",
                disabled=(ocr_strategy == "DocAI Only"),
                width='stretch',
                help="Maps up to N pending books, renders all uncached pages into 500-page JSONL shards, and submits to Gemini Batch API at 50% cost.",
            )
        with col_stop:
            if st.button("🛑 Stop Execution", width='stretch'):
                st.session_state["auto_running"] = False
                st.warning("Automation stopped.")
                st.stop()

        if prod_batch_submit:
            batch_targets = target_pending_books[:int(prod_batch_n)]
            prep_status = st.empty()
            prep_prog = st.progress(0)
            prepared_books = []

            for b_i, target_book in enumerate(batch_targets):
                prep_status.info(f"🗺️ Preparing book {b_i + 1}/{len(batch_targets)}: `{target_book}`...")
                prep_prog.progress((b_i + 1) / len(batch_targets))
                safe_title = target_book.replace("/", "_")
                b_state = load_book_state(safe_title)
                if not b_state.get("subpages") or not b_state.get("route_map") or not b_state.get("master_pdf"):
                    subpages = get_all_subpages(target_book, session)
                    r_map, m_pdf, wt_cache, ord_sp, _ = build_sequential_route_map(subpages, session, input_folder)
                    if not r_map or not m_pdf:
                        queue_data[target_book]["status"] = "ERROR: No Map"
                        save_queue(queue_data)
                        continue
                    b_state["subpages"] = ord_sp
                    b_state["route_map"] = r_map
                    b_state["master_pdf"] = m_pdf
                    b_state["wikitext_cache"] = wt_cache
                    save_book_state(safe_title, b_state)
                else:
                    ord_sp = b_state["subpages"]
                    r_map = b_state["route_map"]
                    m_pdf = b_state["master_pdf"]

                l_pdf_path, _ = resolve_pdf_candidates(b_state, input_folder)
                if not l_pdf_path:
                    continue
                p_dir = os.path.dirname(l_pdf_path)
                m_json_path = os.path.join(p_dir, f"master_{m_pdf}.json")
                all_pgs = sorted({p["pdf_num"] for ch in ord_sp for p in r_map.get(ch, {}).get("pdf_pages", [])})
                if not all_pgs or inspect_master_json(m_json_path, all_pgs)["is_ready"]:
                    continue

                prepared_books.append({
                    "wiki_title": target_book,
                    "book_title": target_book,
                    "pdf_path": l_pdf_path,
                    "page_count": len(all_pgs),
                    "pages_to_process": all_pgs,
                    "page_to_chapter": _build_page_to_chapter_map(r_map, ord_sp),
                    "temp_master_path": os.path.join(p_dir, f"temp_master_{m_pdf}.json"),
                    "master_json_path": m_json_path,
                    "uploaded": False,
                })

            if not prepared_books:
                st.warning("No uncached books ready to submit (all checked books either already have Master JSONs or are missing local PDFs).")
            else:
                try:
                    rec = submit_periodical_batch_run(
                        prepared_issues=prepared_books,
                        base_title=f"Books_{len(prepared_books)}_{starting_book[:25]}",
                        shard_size=500,
                        state_path=BOOK_BATCH_STATE_PATH,
                        progress_callback=lambda msg, pct: (prep_status.info(msg), prep_prog.progress(min(1.0, max(0.0, pct)))),
                    )
                    st.success(f"🎉 Submitted Batch Run `{rec['run_id']}`: **{len(rec['shards'])}** shard(s), **{rec['submitted_pages']}** page(s) across **{len(prepared_books)}** book(s)!")
                    time.sleep(1.5)
                    st.rerun()
                except Exception as e:
                    st.error(f"❌ Batch submission failed: {e}")

        render_book_batch_panel(key_prefix="prod")
                
        if st.session_state.get("auto_running", False):
            overall_progress = st.progress(0)
            overall_status = st.empty()
            
            for idx, target_book in enumerate(target_pending_books):
                overall_status.markdown(f"### Processing Book {idx+1}/{len(target_pending_books)}: `{target_book}`")
                log_container = st.container(border=True)
                safe_title = target_book.replace("/", "_")
                state = load_book_state(safe_title)

                # --- AUTO STEP 1: Generate Map ---
                if not state.get("subpages") or not state.get("route_map") or not state.get("master_pdf"):
                    log_container.write(f"🔍 Generating Chapter Map for {target_book}...")
                    subpages = get_all_subpages(target_book, session)
                    route_map, master_pdf_filename, wikitext_cache, ordered_subpages, proofread_count = build_sequential_route_map(
                        subpages, session, input_folder
                    )
                    
                    if not route_map or not master_pdf_filename:
                        log_container.error(f"❌ Could not find PDF references for {target_book}. Marking ERROR and skipping.")
                        queue_data[target_book]["status"] = "ERROR: No Map"
                        save_queue(queue_data)
                        continue
                        
                    state["subpages"] = ordered_subpages
                    state["route_map"] = route_map
                    state["master_pdf"] = master_pdf_filename
                    state["wikitext_cache"] = wikitext_cache
                    save_book_state(safe_title, state)
                else:
                    log_container.write(f"🗺️ Loaded existing Chapter Map for {target_book} from cache.")
                    ordered_subpages = state["subpages"]
                    route_map = state["route_map"]
                    master_pdf_filename = state["master_pdf"]
                    wikitext_cache = state.get("wikitext_cache", {})

                selected_subpages = [
                    sp for sp in ordered_subpages
                    if route_map.get(sp, {}).get("selected", not route_map.get(sp, {}).get("is_proofread", False))
                ]
                if not selected_subpages:
                    log_container.success(f"✅ All {len(ordered_subpages)} subpage(s) for {target_book} already have `{{{{ps|1}}}}`. Marking COMPLETED.")
                    queue_data[target_book]["status"] = "COMPLETED"
                    save_queue(queue_data)
                    continue
                
                # --- AUTO STEP 2: Generate Master JSON ---
                local_pdf_path, pdf_candidates = resolve_pdf_candidates(state, input_folder)
                if not local_pdf_path:
                    if len(pdf_candidates) > 1:
                        cand_lines = "\n".join(f"  - `{format_pdf_candidate_label(c)}`" for c in pdf_candidates)
                        log_container.error(
                            f"❌ Multiple local PDFs match '{master_pdf_filename}'. "
                            f"Please choose the correct PDF in '1 Book (Test)' mode:\n{cand_lines}"
                        )
                        queue_data[target_book]["status"] = f"ERROR: Multiple PDFs match ({len(pdf_candidates)})"
                    else:
                        log_container.error(f"❌ Local PDF not found for '{master_pdf_filename}'. Marking ERROR and skipping.")
                        queue_data[target_book]["status"] = "ERROR: Missing PDF"
                    save_queue(queue_data)
                    continue
                    
                pdf_dir = os.path.dirname(local_pdf_path)
                master_json_path = os.path.join(pdf_dir, f"master_{master_pdf_filename}.json")

                all_mapped_pages = set()
                page_to_chapter = {}
                for ch in selected_subpages:
                    ch_short = ch.split("/")[-1].strip()
                    for p in route_map.get(ch, {}).get("pdf_pages", []):
                        all_mapped_pages.add(p["pdf_num"])
                        page_to_chapter[p["pdf_num"]] = ch_short
                pages_to_process = sorted(list(all_mapped_pages))

                master_info = inspect_master_json(master_json_path, pages_to_process)

                if not master_info["is_ready"]:
                    if master_info["exists"]:
                        log_container.warning(
                            f"⚠️ Existing Master JSON for {master_pdf_filename} has 0/{len(pages_to_process)} mapped pages. Re-generating..."
                        )
                    else:
                        log_container.write(f"⚙️ Generating Master JSON for {master_pdf_filename}...")

                    pdf_page_count = get_pdf_page_count(local_pdf_path)
                    if pages_to_process and pdf_page_count is not None and max(pages_to_process) > pdf_page_count:
                        log_container.error(
                            f"❌ PDF page count mismatch for '{local_pdf_path}': PDF has only {pdf_page_count} page(s), "
                            f"but chapters map up to page {max(pages_to_process)}. Marking ERROR and skipping."
                        )
                        queue_data[target_book]["status"] = f"ERROR: PDF has {pdf_page_count} pages (need {max(pages_to_process)})"
                        save_queue(queue_data)
                        continue
                    
                    temp_master_path = os.path.join(pdf_dir, f"temp_master_{master_pdf_filename}.json")
                    shared_results = {}
                    if os.path.exists(temp_master_path):
                        try:
                            with open(temp_master_path, "r", encoding="utf-8") as f:
                                loaded_temp = json.load(f)
                                shared_results = {str(k): v for k, v in loaded_temp.items() if v}
                            if shared_results:
                                log_container.info(f"🔄 Resuming from checkpoint: **{len(shared_results)} / {len(pages_to_process)}** pages already saved.")
                        except json.JSONDecodeError:
                            shared_results = {}

                    ocr_progress_bar = log_container.progress(0)
                    m_cols = log_container.columns(4)
                    straggler_holder = log_container.empty()
                    grid_holder = log_container.empty()
                    with log_container.expander("⚠️ Warnings & DocAI Fallbacks Log", expanded=True):
                        warnings_holder = st.empty()

                    ui_holders = {
                        "progress": ocr_progress_bar,
                        "m_done": m_cols[0].empty(),
                        "m_flight": m_cols[1].empty(),
                        "m_docai": m_cols[2].empty(),
                        "m_err": m_cols[3].empty(),
                        "stragglers": straggler_holder,
                        "grid": grid_holder,
                        "warnings": warnings_holder,
                    }
                    
                    for attempt in range(2):
                        fatal_error = False
                        fatal_error_msg = ""
                        shared_log_list = []
                        
                        pdf_doc = fitz.open(local_pdf_path)
                        executor = concurrent.futures.ThreadPoolExecutor(max_workers=100)
                        page_futures = {
                            page_num: executor.submit(
                                process_single_page, page_num, pdf_doc, ocr_strategy,
                                temp_master_path, shared_results, shared_log_list,
                                book_title=target_book,
                                chapter_title=page_to_chapter.get(page_num)
                            )
                            for page_num in pages_to_process
                        }
                        
                        # Live visibility loop with 429 monitoring
                        while True:
                            all_done = render_ocr_telemetry(
                                pages_to_process, page_futures, shared_results, shared_log_list, ui_holders
                            )
                            for log_msg in list(shared_log_list):
                                if "FATAL_RATE_LIMIT" in log_msg:
                                    fatal_error = True
                                    fatal_error_msg = log_msg
                                    break
                                        
                            if fatal_error or all_done:
                                break
                            time.sleep(1)
                            
                        executor.shutdown(wait=False, cancel_futures=True)
                        with _fitz_lock:
                            if not pdf_doc.is_closed:
                                pdf_doc.close()
                            
                        if fatal_error:
                            if attempt == 0:
                                log_container.warning(f"⚠️ Fatal API/Network error detected: `{fatal_error_msg}`. Sleeping for 15 minutes before retrying once...")
                                retry_countdown = log_container.empty()
                                for remaining in range(900, 0, -1):
                                    mins, secs = divmod(remaining, 60)
                                    retry_countdown.code(f"Retrying OCR in: {mins:02d}:{secs:02d}")
                                    time.sleep(1)
                                retry_countdown.empty()
                                log_container.info("🔄 Retrying OCR page processing...")
                            else:
                                log_container.error(f"❌ FATAL (Failed twice): `{fatal_error_msg}`. Halting execution.")
                                queue_data[target_book]["status"] = f"ERROR: {fatal_error_msg[:80]}"
                                save_queue(queue_data)
                                st.stop()
                        else:
                            break
                        
                    log_container.write("🔄 Assembling pages into Master JSON...")
                    master_data = {
                        str(k): shared_results[str(k)]
                        for k in sorted((int(x) for x in shared_results.keys()))
                        if isinstance(shared_results[str(k)], str) and shared_results[str(k)].strip()
                    }
                    if not master_data:
                        log_container.error(
                            f"❌ OCR produced 0 valid pages for '{local_pdf_path}'. "
                            f"Refusing to save empty Master JSON. Marking ERROR and skipping."
                        )
                        queue_data[target_book]["status"] = "ERROR: OCR produced 0 pages"
                        save_queue(queue_data)
                        continue
                    with open(master_json_path, 'w', encoding='utf-8') as f:
                        json.dump(master_data, f, indent=4)
                    if os.path.exists(temp_master_path):
                        os.remove(temp_master_path)
                else:
                    log_container.write(f"📄 Master JSON already exists for {master_pdf_filename}.")
                    with open(master_json_path, 'r', encoding='utf-8') as f:
                        master_data = json.load(f)

                # --- CHECK IF SPLIT / MANUAL REVIEW IS NEEDED BEFORE STEP 3 ---
                split_reasons = []
                for sp in selected_subpages:
                    route_info = state.get("route_map", {}).get(sp, {})
                    if not route_info.get("pdf_pages"):
                        split_reasons.append(f"`{sp}` (Unmapped / No {{page}} tags)")
                    elif route_info.get("needs_split", False):
                        split_reasons.append(f"`{sp}` (Needs Split / Text before first {{page}} tag)")

                if split_reasons:
                    queue_data[target_book]["status"] = "READY"
                    save_queue(queue_data)
                    reasons_str = "\n  - ".join(split_reasons)
                    log_container.warning(
                        f"⏸️ **{target_book}** paused before Step 3 (Marked `READY` for manual split in Test Mode).\n"
                        f"**Chapters requiring split/review:**\n  - {reasons_str}"
                    )
                else:
                    # --- AUTO STEP 3: Offline Batch Processing (No Splits Needed) ---
                    log_container.write("💾 Processing subpages locally...")
                    subpages_to_process = [sp for sp in selected_subpages if sp not in state.get("completed_subpages", [])]
                    auto_step3_failed = False
                    
                    for active_chapter in subpages_to_process:
                        current_wikitext_for_year = state["wikitext_cache"].get(active_chapter, "")
                        found_year = None
                        cat_match = re.search(r'\[\[Category:\s*(\d{4})\s*\]\]', current_wikitext_for_year, re.IGNORECASE)
                        if cat_match: found_year = cat_match.group(1)
                        
                        page_data = state["route_map"].get(active_chapter, {})
                        pdf_targets = page_data.get("pdf_pages", [])
                        pages_to_process_ch = [t["pdf_num"] for t in pdf_targets]
                        all_extracted_text = {
                            int(p): master_data[str(p)]
                            for p in pages_to_process_ch
                            if str(p) in master_data and isinstance(master_data[str(p)], str) and master_data[str(p)].strip()
                        }
                        if pages_to_process_ch and not all_extracted_text:
                            log_container.error(
                                f"❌ Master JSON has 0/{len(pages_to_process_ch)} pages for `{active_chapter}`. "
                                f"Aborting book to avoid stamping `{{{{ps|1}}}}` on unproofread text."
                            )
                            queue_data[target_book]["status"] = "ERROR: Master JSON missing chapter pages"
                            save_queue(queue_data)
                            auto_step3_failed = True
                            break
                        
                        # Inject current chapter text
                        current_wikitext = state["wikitext_cache"].get(active_chapter, "")
                        for target in pdf_targets:
                            if all_extracted_text.get(target["pdf_num"]):
                                current_wikitext, _ = inject_text_into_page(current_wikitext, target["label"], all_extracted_text[target["pdf_num"]], master_pdf_filename)
                                
                        final_wikitext = current_wikitext
                        preserved_prefix = ""
                        match = re.search(r'\{\{page\|', final_wikitext, flags=re.IGNORECASE)
                        if match:
                            leading_text = final_wikitext[:match.start()]
                            safe_tags = []
                            access_match = re.search(r'<accesscontrol>.*?</accesscontrol>', leading_text, flags=re.IGNORECASE | re.DOTALL)
                            if access_match: safe_tags.append(access_match.group(0))
                            header_match = re.search(r'\{\{header(?:[^{}]|\{\{[^}]*\}\})*\}\}', leading_text, flags=re.IGNORECASE | re.DOTALL)
                            if header_match: safe_tags.append(header_match.group(0))
                            preserved_prefix = "\n".join(safe_tags) + "\n" if safe_tags else ""
                            final_wikitext = final_wikitext[match.start():]
                        else:
                            final_wikitext = ""
                            
                        final_wikitext = preserved_prefix + final_wikitext
                        final_wikitext = apply_final_formatting(final_wikitext, active_chapter, found_year)
                        
                        safe_sp = active_chapter.replace("/", "_")
                        with open(os.path.join(pdf_dir, f"{safe_sp}.txt"), "w", encoding="utf-8") as f:
                            f.write(final_wikitext)
                            
                        state["completed_subpages"].append(active_chapter)
                        save_book_state(safe_title, state)

                    if auto_step3_failed:
                        continue
                        
                    # --- AUTO STEP 4: Wiki Upload ---
                    log_container.write("🌐 No split logic required. Auto-uploading to Wiki in parallel...")
                    remaining_uploads = [sp for sp in selected_subpages if sp not in state.get("uploaded_subpages", [])]
                    up_prog = log_container.progress(0)
                    up_status = log_container.empty()

                    spam_blocked_book, hard_failures = upload_subpages_parallel(
                        remaining_uploads, pdf_dir, safe_title, state, session, up_prog, up_status, log_container
                    )

                    if hard_failures and not spam_blocked_book:
                        log_container.warning(f"⚠️ {len(hard_failures)} chapter(s) failed upload. Sleeping 15 minutes before retrying remaining chapters...")
                        retry_countdown = log_container.empty()
                        for remaining in range(900, 0, -1):
                            mins, secs = divmod(remaining, 60)
                            retry_countdown.code(f"Retrying upload in: {mins:02d}:{secs:02d}")
                            time.sleep(1)
                        retry_countdown.empty()

                        remaining_uploads = [sp for sp in selected_subpages if sp not in state.get("uploaded_subpages", [])]
                        spam_blocked_book, hard_failures = upload_subpages_parallel(
                            remaining_uploads, pdf_dir, safe_title, state, session, up_prog, up_status, log_container
                        )
                        if hard_failures and not spam_blocked_book:
                            log_container.error("❌ Upload failed a second time. Halting pipeline.")
                            queue_data[target_book]["status"] = "ERROR: Upload Failed"
                            save_queue(queue_data)
                            st.stop()
                    
                    if spam_blocked_book:
                        save_book_state(safe_title, state)
                        queue_data[target_book]["status"] = "ERROR: Spam Filter"
                        save_queue(queue_data)
                        continue
                    
                    save_book_state(safe_title, state)
                    queue_data[target_book]["status"] = "COMPLETED"
                    save_queue(queue_data)
                    
                    # Cleanup local chapter .txt files
                    deleted_count = 0
                    for sp in state["subpages"]:
                        safe_sp = sp.replace("/", "_")
                        ch_file_path = os.path.join(pdf_dir, f"{safe_sp}.txt")
                        if os.path.exists(ch_file_path):
                            os.remove(ch_file_path)
                            deleted_count += 1
                            
                    log_container.success(f"✅ {target_book} automatically uploaded, marked COMPLETED, and cleaned up ({deleted_count} local .txt files removed).")
                    
                overall_progress.progress((idx + 1) / len(target_pending_books))
                
                # Sleep logic between books
                if idx < len(target_pending_books) - 1:
                    log_container.info("⏳ Sleeping for 5 minutes before processing the next book...")
                    col_timer, col_skip = log_container.columns([3, 1])
                    countdown = col_timer.empty()
                    if col_skip.button("⏭️ Skip Wait", key=f"skip_wait_{idx}", width='stretch'):
                        st.rerun()
                    for remaining in range(300, 0, -1):
                        mins, secs = divmod(remaining, 60)
                        hours, mins = divmod(mins, 60)
                        countdown.code(f"Next book starts in: {hours:02d}:{mins:02d}:{secs:02d}")
                        time.sleep(1)
                    countdown.empty()
                    
            st.session_state["auto_running"] = False
            st.success("🎉 Automated queue complete! Switch back to '1 Book (Test)' to manually upload books marked as READY.")
            
        st.stop()

    # ==============================================================================
    # MANUAL MODE UI HERE
    # ==============================================================================
    st.divider()

    # --- Select Any Book & Reset State ---
    col1, col2 = st.columns([3, 1])
    with col1:
        if "selected_book" not in st.session_state or st.session_state["selected_book"] not in all_books:
            st.session_state["selected_book"] = all_books[0]
        target_book = st.selectbox("Select Target Book (All Statuses Available)", all_books, key="selected_book")
    with col2:
        st.write("")
        st.write("")
        if st.button("🗑️ Reset Book State", width='stretch', help="Deletes the local map cache so you can re-process a completed book."):
            safe_title = target_book.replace("/", "_")
            state_file = os.path.join(CACHE_DIR, f"{safe_title}_state.json")
            
            # --- Clean up chapter .txt files ---
            state_to_delete = load_book_state(safe_title)
            master_pdf = state_to_delete.get("master_pdf")
            if master_pdf:
                local_pdf_path = resolve_pdf_path(state_to_delete, input_folder)
                if local_pdf_path:
                    pdf_dir = os.path.dirname(local_pdf_path)
                    for sp in state_to_delete.get("subpages", []):
                        safe_sp = sp.replace("/", "_")
                        ch_file_path = os.path.join(pdf_dir, f"{safe_sp}.txt")
                        if os.path.exists(ch_file_path):
                            os.remove(ch_file_path)
                            
            if os.path.exists(state_file):
                os.remove(state_file)
            queue_data[target_book]["status"] = "PENDING"
            save_queue(queue_data)
            st.rerun()

    safe_title = target_book.replace("/", "_")
    state = load_book_state(safe_title)

    # --- STEP 1: EXPLICIT AUTHORIZATION FOR ROUTE MAPPING ---
    st.divider()
    st.subheader("Step 1: Generate Chapter Map & Select Chapters")

    if not state.get("subpages"):
        st.info(f"Route map is missing or has been reset for **{target_book}**.")
        if st.button("🛠️ Generate Chapter Map", type="primary"):
            with st.spinner("🔍 Scanning wiki subpages, checking `{{ps|1}}` status, and building route map..."):
                subpages = get_all_subpages(target_book, session)
                route_map, master_pdf_filename, wikitext_cache, ordered_subpages, _ = build_sequential_route_map(
                    subpages, session, input_folder
                )
                
                if not route_map or not master_pdf_filename:
                    st.error(f"❌ No `{{{{page|...}}}}` tags with `file=` and `page=` parameters were found across {len(subpages)} subpage(s) of **{target_book}**.")
                    st.stop()
                    
                state["subpages"] = ordered_subpages
                state["route_map"] = route_map
                state["master_pdf"] = master_pdf_filename
                state["wikitext_cache"] = wikitext_cache
                save_book_state(safe_title, state)
                st.session_state[f"map_ed_ver_{safe_title}"] = st.session_state.get(f"map_ed_ver_{safe_title}", 0) + 1
                st.rerun()
        st.stop() # Halts all execution until authorized

    # Backfill `is_proofread` and `selected` for any older cached state files
    for sp in state["subpages"]:
        r_info = state["route_map"].setdefault(sp, {})
        if "is_proofread" not in r_info:
            r_info["is_proofread"] = has_ps1_tag(state.get("wikitext_cache", {}).get(sp, ""))
        if "selected" not in r_info:
            r_info["selected"] = not r_info["is_proofread"]

    total_ch = len(state["subpages"])
    proofread_ch = sum(1 for sp in state["subpages"] if state["route_map"].get(sp, {}).get("is_proofread", False))
    unproofread_ch = total_ch - proofread_ch
    split_ch = sum(
        1 for sp in state["subpages"]
        if state["route_map"].get(sp, {}).get("needs_split", False) or not state["route_map"].get(sp, {}).get("pdf_pages")
    )

    m1, m2, m3, m4 = st.columns(4)
    m1.metric("📚 Total Chapters", total_ch)
    m2.metric("⏳ Unproofread", unproofread_ch)
    m3.metric("✅ Already Proofread ({{ps|1}})", proofread_ch)
    m4.metric("✂️ Needs Split / Unmapped", split_ch)

    b_col1, b_col2, b_col3 = st.columns(3)
    with b_col1:
        if st.button("☑️ Select All Unproofread", width='stretch'):
            for sp in state["subpages"]:
                state["route_map"][sp]["selected"] = not state["route_map"][sp].get("is_proofread", False)
            save_book_state(safe_title, state)
            st.session_state[f"map_ed_ver_{safe_title}"] = st.session_state.get(f"map_ed_ver_{safe_title}", 0) + 1
            st.rerun()
    with b_col2:
        if st.button("✅ Select All Chapters", width='stretch'):
            for sp in state["subpages"]:
                state["route_map"][sp]["selected"] = True
            save_book_state(safe_title, state)
            st.session_state[f"map_ed_ver_{safe_title}"] = st.session_state.get(f"map_ed_ver_{safe_title}", 0) + 1
            st.rerun()
    with b_col3:
        if st.button("⬜ Deselect All", width='stretch'):
            for sp in state["subpages"]:
                state["route_map"][sp]["selected"] = False
            save_book_state(safe_title, state)
            st.session_state[f"map_ed_ver_{safe_title}"] = st.session_state.get(f"map_ed_ver_{safe_title}", 0) + 1
            st.rerun()

    map_ed_ver = st.session_state.get(f"map_ed_ver_{safe_title}", 0)
    map_display = []
    for idx, sp in enumerate(state["subpages"]):
        r_info = state["route_map"].get(sp, {})
        pdf_pages = r_info.get("pdf_pages", [])
        page_labels = [str(p["pdf_num"]) for p in pdf_pages]
        needs_split = r_info.get("needs_split", False)
        is_proofread = r_info.get("is_proofread", False)

        if not pdf_pages:
            status_label = "⚠️ Unmapped (Ghost)"
        elif is_proofread:
            status_label = "✅ Proofread ({{ps|1}})"
        else:
            status_label = "⏳ Unproofread"

        map_display.append({
            "#": idx + 1,
            "Select": r_info.get("selected", not is_proofread),
            "Wiki Subpage": sp,
            "Status": status_label,
            "Mapped PDF Pages": ", ".join(page_labels) if page_labels else "None",
            "Needs Split Logic": "Yes" if needs_split else "No"
        })

    edited_map_rows = st.data_editor(
        map_display,
        width='stretch',
        height=35 * len(map_display) + 38,
        hide_index=True,
        disabled=["#", "Wiki Subpage", "Status", "Mapped PDF Pages", "Needs Split Logic"],
        column_config={
            "#": st.column_config.NumberColumn("#", width="small"),
            "Select": st.column_config.CheckboxColumn("Select", default=True, width="small"),
            "Wiki Subpage": st.column_config.TextColumn("Wiki Subpage", width="large"),
            "Status": st.column_config.TextColumn("Status", width="medium"),
            "Mapped PDF Pages": st.column_config.TextColumn("Mapped PDF Pages", width="medium"),
            "Needs Split Logic": st.column_config.TextColumn("Needs Split Logic", width="small"),
        },
        key=f"book_map_table_{safe_title}_{map_ed_ver}"
    )

    # Persist any checkbox changes back into state
    selection_changed = False
    for row in edited_map_rows:
        sp_title = row["Wiki Subpage"]
        new_sel = bool(row["Select"])
        if state["route_map"].get(sp_title, {}).get("selected") != new_sel:
            state["route_map"][sp_title]["selected"] = new_sel
            selection_changed = True
    if selection_changed:
        save_book_state(safe_title, state)

    selected_subpages = [
        sp for sp in state["subpages"]
        if state["route_map"].get(sp, {}).get("selected", True)
    ]

    if not selected_subpages:
        st.warning("⚠️ No chapters are selected in the table above. Check at least one chapter to proceed.")
        st.stop()

    page_to_chapter = {}
    for sp in selected_subpages:
        ch_short = sp.split("/")[-1].strip()
        for p in state["route_map"].get(sp, {}).get("pdf_pages", []):
            page_to_chapter[p["pdf_num"]] = ch_short

    selected_pdf_pages = sorted(page_to_chapter.keys())

    # ==============================================================================
    # STEP 2: MASTER JSON GENERATION
    # ==============================================================================
    st.divider()
    st.subheader("Step 2: Generate Master JSON")

    def _save_selected_pdf_path(chosen_path):
        state["custom_pdf_path"] = chosen_path
        save_book_state(safe_title, state)
        # Also write out initial chapter .txt files if missing
        new_pdf_dir = os.path.dirname(chosen_path)
        for sp in state.get("subpages", []):
            safe_sp = sp.replace("/", "_")
            ch_file_path = os.path.join(new_pdf_dir, f"{safe_sp}.txt")
            if not os.path.exists(ch_file_path):
                with open(ch_file_path, "w", encoding="utf-8") as f:
                    f.write(state.get("wikitext_cache", {}).get(sp, ""))

    local_pdf_path, pdf_candidates = resolve_pdf_candidates(state, input_folder)
    pdf_dir = os.path.dirname(local_pdf_path) if local_pdf_path else ""
    master_json_path = os.path.join(pdf_dir, f"master_{state.get('master_pdf')}.json") if pdf_dir else ""
    master_info = inspect_master_json(master_json_path, selected_pdf_pages)
    master_json_ready = master_info["is_ready"]
    max_mapped_page = max(selected_pdf_pages) if selected_pdf_pages else 0

    if not local_pdf_path:
        if len(pdf_candidates) > 1:
            st.warning(
                f"⚠️ **Multiple Matching PDFs Found ({len(pdf_candidates)}):** "
                f"Found more than one local PDF matching `{state.get('master_pdf')}` inside `{input_folder}` "
                f"(selected chapters map up to page **{max_mapped_page}**). Choose which PDF to use:"
            )
            chosen_candidate = st.radio(
                "Select Local PDF",
                options=pdf_candidates,
                format_func=format_pdf_candidate_label,
                key=f"pdf_candidate_radio_{safe_title}",
            )
            if st.button("💾 Use Selected PDF", type="primary"):
                _save_selected_pdf_path(chosen_candidate)
                st.rerun()
        else:
            st.error(
                f"❌ **Local PDF Not Found:** Could not locate `{state.get('master_pdf')}` "
                f"inside `{input_folder}`."
            )

        col_p1, col_p2 = st.columns([4, 1])
        with col_p1:
            manual_pdf_input = st.text_input(
                "Or Paste Direct Full Path to Local PDF:",
                value=state.get("custom_pdf_path", ""),
                placeholder="/media/sarah/4TB/Projects/.../Book.pdf"
            )
        with col_p2:
            st.write("")
            st.write("")
            if st.button("💾 Save PDF Path", width='stretch'):
                clean_path = manual_pdf_input.strip().strip('"').strip("'")
                if os.path.isfile(clean_path):
                    _save_selected_pdf_path(clean_path)
                    st.rerun()
                else:
                    st.error(f"File does not exist at: `{clean_path}`")
        st.stop()
    pdf_page_count = get_pdf_page_count(local_pdf_path)
    page_count_note = f" ({pdf_page_count} pages)" if pdf_page_count is not None else ""
    st.caption(f"📁 Using PDF: `{local_pdf_path}`{page_count_note}")

    if pdf_page_count is not None and max_mapped_page > pdf_page_count:
        st.error(
            f"❌ **PDF Page Count Mismatch:** Selected PDF has only **{pdf_page_count}** page(s), "
            f"but the selected chapters map up to page **{max_mapped_page}**. "
            f"Use **Change PDF Path** below to select the correct PDF."
        )

    with st.expander(
        f"📂 Change PDF Path ({len(pdf_candidates)} matching file(s) found)" if len(pdf_candidates) > 1 else "📂 Change PDF Path",
        expanded=(pdf_page_count is not None and max_mapped_page > pdf_page_count)
    ):
        if len(pdf_candidates) > 1:
            default_idx = pdf_candidates.index(local_pdf_path) if local_pdf_path in pdf_candidates else 0
            switched_candidate = st.radio(
                "Choose from matching PDFs:",
                options=pdf_candidates,
                index=default_idx,
                format_func=format_pdf_candidate_label,
                key=f"pdf_switch_radio_{safe_title}",
            )
            if st.button("💾 Switch to Selected PDF", key=f"btn_switch_pdf_{safe_title}"):
                _save_selected_pdf_path(switched_candidate)
                st.rerun()
        col_cp1, col_cp2 = st.columns([4, 1])
        with col_cp1:
            override_pdf_input = st.text_input(
                "Or Paste Direct Full Path to Local PDF:",
                value=local_pdf_path,
                key=f"override_pdf_input_{safe_title}",
            )
        with col_cp2:
            st.write("")
            st.write("")
            if st.button("💾 Save Path", key=f"btn_override_pdf_{safe_title}", width='stretch'):
                clean_path = override_pdf_input.strip().strip('"').strip("'")
                if os.path.isfile(clean_path):
                    _save_selected_pdf_path(clean_path)
                    st.rerun()
                else:
                    st.error(f"File does not exist at: `{clean_path}`")

    if master_json_ready:
        if master_info["missing_pages"]:
            st.warning(
                f"⚠️ Master JSON exists for `{state['master_pdf']}`, with **{master_info['matched_pages']} / {len(selected_pdf_pages)}** "
                f"selected pages populated ({len(master_info['missing_pages'])} missing)."
            )
        else:
            st.success(
                f"✅ Master JSON already exists for {state['master_pdf']} "
                f"({master_info['matched_pages']} / {len(selected_pdf_pages)} selected pages populated)!"
            )
        with st.expander("Re-generate Master JSON"):
            st.warning("Only do this if you need to re-OCR the selected chapters. This will overwrite the existing file.")
            col_gen, col_batch, col_stop = st.columns([1.4, 1.6, 0.8])
            with col_gen:
                regenerate_master = st.button(
                    f"🔄 Live Re-OCR ({len(selected_subpages)} Ch, {len(selected_pdf_pages)} Pages)",
                    width='stretch'
                )
            with col_batch:
                batch_submit_single = st.button(
                    f"📦 Submit Gemini Batch API — 50% Off ({len(selected_pdf_pages)} Pages)",
                    key="batch_regen_single",
                    disabled=(ocr_strategy == "DocAI Only" or not selected_pdf_pages),
                    width='stretch'
                )
            with col_stop:
                if st.button("🛑 Stop", key="stop_regen", width='stretch'):
                    st.warning("Execution stopped.")
                    st.stop()
    else:
        if master_info["exists"]:
            st.warning(
                f"⚠️ Existing Master JSON at `{master_json_path}` contains **0 / {len(selected_pdf_pages)}** "
                f"of the selected pages (empty or from another file). Please generate it below."
            )
        else:
            st.info(
                f"Master JSON not found for `{state['master_pdf']}`. "
                f"This step will OCR **{len(selected_pdf_pages)}** mapped PDF page(s) across **{len(selected_subpages)}** selected chapter(s)."
            )
        col_gen, col_batch, col_stop = st.columns([1.4, 1.6, 0.8])
        with col_gen:
            regenerate_master = st.button(
                f"🚀 Live Generate Master JSON ({len(selected_subpages)} Ch, {len(selected_pdf_pages)} Pages)",
                type="primary",
                width='stretch'
            )
        with col_batch:
            batch_submit_single = st.button(
                f"📦 Submit Gemini Batch API — 50% Off ({len(selected_pdf_pages)} Pages)",
                key="batch_gen_single",
                disabled=(ocr_strategy == "DocAI Only" or not selected_pdf_pages),
                width='stretch'
            )
        with col_stop:
            if st.button("🛑 Stop", key="stop_gen", width='stretch'):
                st.warning("Execution stopped.")
                st.stop()

    if master_json_path and locals().get("batch_submit_single", False):
        if not selected_pdf_pages:
            st.warning("No PDF pages found in the selected chapters to submit.")
        else:
            sb_prog = st.progress(0)
            sb_status = st.empty()
            temp_master_path = os.path.join(pdf_dir, f"temp_master_{state['master_pdf']}.json")
            prepared_one = [{
                "wiki_title": selected_book,
                "book_title": selected_book,
                "pdf_path": local_pdf_path,
                "page_count": len(selected_pdf_pages),
                "pages_to_process": selected_pdf_pages,
                "page_to_chapter": _build_page_to_chapter_map(state["route_map"], selected_subpages),
                "temp_master_path": temp_master_path,
                "master_json_path": master_json_path,
                "uploaded": False,
            }]
            try:
                rec = submit_periodical_batch_run(
                    prepared_issues=prepared_one,
                    base_title=selected_book,
                    shard_size=500,
                    state_path=BOOK_BATCH_STATE_PATH,
                    progress_callback=lambda msg, pct: (sb_status.info(msg), sb_prog.progress(min(1.0, max(0.0, pct)))),
                )
                st.success(f"🎉 Submitted Batch Run `{rec['run_id']}`: **{len(rec['shards'])}** shard(s), **{rec['submitted_pages']}** page(s)! Track it below.")
                time.sleep(1.5)
                st.rerun()
            except Exception as e:
                st.error(f"❌ Batch submission failed: {e}")

    render_book_batch_panel(key_prefix="single")

    if master_json_path and locals().get('regenerate_master', False):
        pages_to_process = selected_pdf_pages

        if not pages_to_process:
            st.warning("No PDF pages found in the selected chapters to process.")
        else:
            master_log = st.container(border=True)
            master_log.write(f"⚙️ Initiating full OCR processing for {len(pages_to_process)} pages...")
            
            temp_master_path = os.path.join(pdf_dir, f"temp_master_{state['master_pdf']}.json")
            shared_results = {}
            if os.path.exists(temp_master_path):
                try:
                    with open(temp_master_path, "r", encoding="utf-8") as f:
                        loaded_temp = json.load(f)
                        shared_results = {str(k): v for k, v in loaded_temp.items() if v}
                    if shared_results:
                        master_log.info(f"🔄 Resuming from checkpoint: **{len(shared_results)} / {len(pages_to_process)}** pages already saved.")
                except json.JSONDecodeError:
                    shared_results = {}

            ocr_progress_bar = master_log.progress(0)
            m_cols = master_log.columns(4)
            straggler_holder = master_log.empty()
            grid_holder = master_log.empty()
            with master_log.expander("⚠️ Warnings & DocAI Fallbacks Log", expanded=True):
                warnings_holder = st.empty()

            ui_holders = {
                "progress": ocr_progress_bar,
                "m_done": m_cols[0].empty(),
                "m_flight": m_cols[1].empty(),
                "m_docai": m_cols[2].empty(),
                "m_err": m_cols[3].empty(),
                "stragglers": straggler_holder,
                "grid": grid_holder,
                "warnings": warnings_holder,
            }

            shared_log_list = []

            pdf_doc = fitz.open(local_pdf_path)
            if max(pages_to_process) > len(pdf_doc):
                actual_len = len(pdf_doc)
                pdf_doc.close()
                master_log.error(
                    f"❌ PDF page count mismatch: `{local_pdf_path}` only has **{actual_len}** page(s), "
                    f"but selected chapters require up to page **{max(pages_to_process)}**. "
                    f"Please select the correct PDF above."
                )
                st.stop()
            executor = concurrent.futures.ThreadPoolExecutor(max_workers=100)
            page_futures = {
                page_num: executor.submit(
                    process_single_page,
                    page_num, pdf_doc, ocr_strategy, 
                    temp_master_path, shared_results, shared_log_list,
                    book_title=target_book,
                    chapter_title=page_to_chapter.get(page_num)
                )
                for page_num in pages_to_process
            }

            fatal_error = False
            fatal_error_msg = ""
            while True:
                all_done = render_ocr_telemetry(
                    pages_to_process, page_futures, shared_results, shared_log_list, ui_holders
                )
                for log_msg in list(shared_log_list):
                    if "FATAL_RATE_LIMIT" in log_msg:
                        fatal_error = True
                        fatal_error_msg = log_msg
                        break
                if fatal_error or all_done:
                    break
                time.sleep(1)

            executor.shutdown(wait=False, cancel_futures=True)
            with _fitz_lock:
                if not pdf_doc.is_closed:
                    pdf_doc.close()

            if fatal_error:
                master_log.error(f"❌ FATAL: `{fatal_error_msg}`. Halting execution to prevent raw text saving.")
                st.stop()

            master_log.write("🔄 Assembling pages into Master JSON...")
            master_data = {
                str(k): shared_results[str(k)]
                for k in sorted((int(x) for x in shared_results.keys()))
                if isinstance(shared_results[str(k)], str) and shared_results[str(k)].strip()
            }
            if not master_data:
                master_log.error(
                    "❌ OCR completed with **0** valid pages. Refusing to save an empty Master JSON. "
                    "Check the selected PDF and error log above."
                )
                st.stop()
            
            with open(master_json_path, 'w', encoding='utf-8') as f:
                json.dump(master_data, f, indent=4)
            if os.path.exists(temp_master_path):
                os.remove(temp_master_path)
            
            st.success("🎉 Master JSON successfully generated!")
            st.rerun()

    # Halt execution if Master JSON is not complete
    if not master_json_ready:
        st.stop()

    # --- STEP 3 & 4: AUTOMATED BATCH PROCESSING & WIKI UPLOAD ---
    subpages_to_process = [sp for sp in selected_subpages if sp not in state.get("completed_subpages", [])]
    subpages_to_upload = [sp for sp in selected_subpages if sp not in state.get("uploaded_subpages", [])]

    # ==============================================================================
    # STEP 3: OFFLINE BATCH PROCESSING
    # ==============================================================================
    if subpages_to_process:
        st.divider()
        st.subheader("Step 3: Offline Batch Processing")
        st.info(f"Ready to process {len(subpages_to_process)} remaining sections locally.")

        # --- Evaluate if LLM Split is needed ---
        split_reasons = []
        for sp in subpages_to_process:
            route_info = state.get("route_map", {}).get(sp, {})
            if not route_info.get("pdf_pages"):
                split_reasons.append(f"- `{sp}` *(Unmapped / No {{page}} tags)*")
            elif route_info.get("needs_split", False):
                split_reasons.append(f"- `{sp}` *(Needs Split / Text before first {{page}} tag)*")

        split_prompt = ""
        if split_reasons:
            reasons_md = "\n".join(split_reasons)
            st.warning(
                f"⚠️ **The map indicates that the following chapter(s) require splits:**\n{reasons_md}\n\n"
                f"Review the LLM split instruction below before starting."
            )
            split_prompt = st.text_area(
                "Custom Split Instruction", 
                value="Look for the start of a new chapter. The chapter is usually in all caps or a distinct heading.",
                help="Context to help the LLM identify where a specific chapter begins."
            )

        col_start, col_stop = st.columns([1, 1])
        with col_start:
            start_batch = st.button("🚀 Start Processing All Chapters", type="primary", width='stretch')
        with col_stop:
            if st.button("🛑 Stop Execution", width='stretch'):
                st.warning("Execution stopped.")
                st.stop()

        if start_batch:
            progress_bar = st.progress(0)
            status_text = st.empty()
            log_container = st.container(border=True)
            
            # Initialize safe overflow cache
            if "overflow_cache" not in state:
                state["overflow_cache"] = {}
            
            local_pdf_path = resolve_pdf_path(state, input_folder)
            if not local_pdf_path:
                st.error(f"Local PDF not found for '{state['master_pdf']}'")
                st.stop()
                
            pdf_dir = os.path.dirname(local_pdf_path)

            # --- MASTER JSON CHECK & LOAD (MOVED OUTSIDE LOOP) ---
            master_json_path = os.path.join(pdf_dir, f"master_{state['master_pdf']}.json")
            master_data = {}
            
            if os.path.exists(master_json_path):
                log_container.write(f"📄 Master JSON found. Loading text into memory...")
                with open(master_json_path, 'r', encoding='utf-8') as f:
                    master_data = json.load(f)
            else:
                log_container.error(f"❌ Master JSON not found! Please complete Step 2 (Generate Master JSON) first.")
                st.stop()

            for idx, active_chapter in enumerate(subpages_to_process):
                active_chapter_idx = state["subpages"].index(active_chapter)
                next_chapter = state["subpages"][active_chapter_idx + 1] if active_chapter_idx + 1 < len(state["subpages"]) else None

                status_text.markdown(f"**Processing {idx+1}/{len(subpages_to_process)}:** `{active_chapter}`")
                progress_bar.progress(idx / len(subpages_to_process))
                
                log_container.write(f"--- Starting {active_chapter} ---")
                
                # --- Capture Year ---
                current_wikitext_for_year = state["wikitext_cache"].get(active_chapter, "")
                found_year = None
                cat_match = re.search(r'\[\[Category:\s*(\d{4})\s*\]\]', current_wikitext_for_year, re.IGNORECASE)
                if cat_match:
                    found_year = cat_match.group(1)
                
                page_data = state["route_map"].get(active_chapter, {})
                pdf_targets = page_data.get("pdf_pages", [])
                
                # --- UNMAPPED CHAPTER HANDLING ---
                if not pdf_targets:
                    current_wikitext = state["wikitext_cache"].get(active_chapter, "")
                    overflow = state.get("overflow_cache", {}).get(active_chapter, "")
                    
                    # Preserve accesscontrol and header tags before overwriting with overflow
                    safe_tags = []
                    access_match = re.search(r'<accesscontrol>.*?</accesscontrol>', current_wikitext, flags=re.IGNORECASE | re.DOTALL)
                    if access_match:
                        safe_tags.append(access_match.group(0))
                    header_match = re.search(r'\{\{header(?:[^{}]|\{\{[^}]*\}\})*\}\}', current_wikitext, flags=re.IGNORECASE | re.DOTALL)
                    if header_match:
                        safe_tags.append(header_match.group(0))
                        
                    preserved_prefix = "\n".join(safe_tags) + "\n" if safe_tags else ""
                    
                    # If overflow exists from the previous split, it replaces the legacy text entirely
                    if overflow:
                        combined_text = preserved_prefix + overflow.strip()
                    else:
                        combined_text = current_wikitext.strip()
                    
                    if combined_text:
                        log_container.write("💾 Saving unmapped middle section locally...")
                        
                        # --- Apply cleanup, header formatting, and NOTOC ---
                        combined_text = apply_final_formatting(combined_text, active_chapter, found_year)
                        
                        safe_sp = active_chapter.replace("/", "_")
                        ch_file_path = os.path.join(pdf_dir, f"{safe_sp}.txt")
                        with open(ch_file_path, "w", encoding="utf-8") as f:
                            f.write(combined_text)
                        
                        state["completed_subpages"].append(active_chapter)
                        save_book_state(safe_title, state)
                        continue
                    else:
                        log_container.write("No PDF pages mapped and no cached text. Skipping section.")
                        state["completed_subpages"].append(active_chapter)
                        save_book_state(safe_title, state)
                        continue

                pages_to_process = [t["pdf_num"] for t in pdf_targets]
                
                # --- TEXT EXTRACTION FROM PRE-LOADED JSON ---
                all_extracted_text = {}
                for p_num in pages_to_process:
                    val = master_data.get(str(p_num))
                    if isinstance(val, str) and val.strip():
                        all_extracted_text[int(p_num)] = val
                    else:
                        log_container.warning(f"⚠️ Page {p_num} missing from master JSON.")

                if pages_to_process and not all_extracted_text:
                    log_container.error(
                        f"❌ Master JSON contains 0 of the {len(pages_to_process)} mapped page(s) for `{active_chapter}`. "
                        f"Halting so `{{{{ps|1}}}}` is not stamped onto unproofread text. "
                        f"Please verify the selected PDF and re-generate the Master JSON in Step 2."
                    )
                    st.stop()

                # --- TARGETED LLM SPLIT LOGIC ---
                # 1. Identify all "ghost chapters" (no mapped pages)
                all_ghost_chapters = [ch for ch in state["subpages"] if not state["route_map"].get(ch, {}).get("pdf_pages")]
                
                # 2. Filter out ghosts that are already completed OR already found and cached
                pending_ghosts = [
                    ch for ch in all_ghost_chapters 
                    if ch not in state.get("completed_subpages", []) 
                    and ch not in state.get("overflow_cache", {}) 
                    and ch != active_chapter
                ]
                
                # 3. Check if the NEXT chapter explicitly needs a split
                next_chapter_needs_split = False
                if next_chapter:
                    next_chapter_needs_split = state["route_map"].get(next_chapter, {}).get("needs_split", False)

                # Trigger LLM if we are still hunting for unfound ghost chapters, OR if the next chapter needs a split
                if pages_to_process and (pending_ghosts or next_chapter_needs_split):
                    last_page_num = pages_to_process[-1]
                    last_page_text = all_extracted_text.get(last_page_num, "")
                    
                    if last_page_text:
                        if next_chapter_needs_split:
                            log_container.write(f"🧠 Asking LLM to split page {last_page_num} (Next chapter requires split)...")
                        else:
                            log_container.write(f"🧠 Asking LLM to scan page {last_page_num} (Because {len(pending_ghosts)} unmapped ghost chapter(s) exist)...")
                        
                        # Pass the next chapter AND the remaining unfound ghost chapters
                        unmapped_to_pass = [ch for ch in pending_ghosts if ch != next_chapter]
                        
                        split_results = apply_chunked_split(last_page_text, next_chapter, unmapped_to_pass, split_prompt)
                        
                        if "_previous_" in split_results:
                            all_extracted_text[last_page_num] = split_results["_previous_"]
                            
                        for found_chap, text_content in split_results.items():
                            if found_chap == "_previous_" or not text_content.strip(): 
                                continue
                            
                            # Store remainder safely in overflow cache
                            existing_overflow = state["overflow_cache"].get(found_chap, "")
                            
                            # Prevent duplicates and append
                            if text_content.strip() not in existing_overflow:
                                state["overflow_cache"][found_chap] = f"{existing_overflow}\n\n{text_content}".strip()

                # Inject Current Chapter
                current_wikitext = state["wikitext_cache"].get(active_chapter, "")
                for target in pdf_targets:
                    pdf_num = target["pdf_num"]
                    label = target["label"]
                    chunk_to_inject = all_extracted_text.get(pdf_num, "")
                    
                    if chunk_to_inject:
                        current_wikitext, err = inject_text_into_page(current_wikitext, label, chunk_to_inject, state["master_pdf"])

                # Final Cleanup & Local Save (NO WIKI UPLOAD)
                final_wikitext = current_wikitext
                preserved_prefix = ""
                
                # Clear legacy unproofread text before the first {{page| template
                if pdf_targets:
                    match = re.search(r'\{\{page\|', final_wikitext, flags=re.IGNORECASE)
                    if match:
                        leading_text = final_wikitext[:match.start()]

                        # Explicitly preserve accesscontrol tags and the header
                        safe_tags = []
                        access_match = re.search(r'<accesscontrol>.*?</accesscontrol>', leading_text, flags=re.IGNORECASE | re.DOTALL)
                        if access_match:
                            safe_tags.append(access_match.group(0))
                            
                        header_match = re.search(r'\{\{header(?:[^{}]|\{\{[^}]*\}\})*\}\}', leading_text, flags=re.IGNORECASE | re.DOTALL)
                        if header_match:
                            safe_tags.append(header_match.group(0))

                        preserved_prefix = "\n".join(safe_tags) + "\n" if safe_tags else ""

                        final_wikitext = final_wikitext[match.start():]
                    else:
                        # If no page template is found, delete the legacy content entirely
                        final_wikitext = ""
                
                # Pull any overflow belonging to this chapter and prepend it
                overflow = state.get("overflow_cache", {}).get(active_chapter, "")
                if overflow:
                    final_wikitext = f"{overflow}\n\n{final_wikitext}".strip()
                    
                # Reattach the preserved prefix at the very top so apply_final_formatting can see it
                final_wikitext = preserved_prefix + final_wikitext
                    
                # --- Apply Header, Seam Cleanup, NOTOC, & OCR Cleanup ---
                final_wikitext = apply_final_formatting(final_wikitext, active_chapter, found_year)
                    
                log_container.write(f"💾 Saving {active_chapter} to local txt file...")
                
                safe_sp = active_chapter.replace("/", "_")
                ch_file_path = os.path.join(pdf_dir, f"{safe_sp}.txt")
                with open(ch_file_path, "w", encoding="utf-8") as f:
                    f.write(final_wikitext)
                    
                state["completed_subpages"].append(active_chapter)
                save_book_state(safe_title, state)

            # After loop finishes
            progress_bar.progress(1.0)
            st.success("✅ All chapters processed and saved locally!")
            st.rerun()

        st.stop() # Halts execution here so the wiki upload UI below is hidden until offline is complete


    # ==============================================================================
    # STEP 4: WIKI UPLOAD PHASE (Runs when Offline is complete)
    # ==============================================================================
    st.success(f"✅ Offline processing complete for {target_book}! Local txt files are ready for review.")

    if subpages_to_upload:
        st.divider()
        st.subheader("Step 4: Wiki Upload Phase")
        st.info(f"Ready to upload {len(subpages_to_upload)} sections to the wiki.")

        if st.button("🌐 Upload All Chapters to Wiki", type="primary", width='stretch'):
            progress_bar = st.progress(0)
            status_text = st.empty()
            log_container = st.container(border=True)
            
            local_pdf_path = resolve_pdf_path(state, input_folder)
            pdf_dir = os.path.dirname(local_pdf_path) if local_pdf_path else ""
            
            spam_blocked, hard_failures = upload_subpages_parallel(
                subpages_to_upload, pdf_dir, safe_title, state, session, progress_bar, status_text, log_container
            )

            if spam_blocked or hard_failures:
                st.stop()
                    
            progress_bar.progress(1.0)
            queue_data[target_book]["status"] = "COMPLETED"
            save_queue(queue_data)
            status_text.success("🎉 All chapters successfully uploaded to the wiki!")
            time.sleep(1)
            st.rerun()

    # ==============================================================================
    # STEP 5: CLEANUP PHASE
    # ==============================================================================
    else:
        st.divider()
        st.subheader("Step 5: Cleanup Phase")
        st.success(f"🎉 All sections for {target_book} have been uploaded to the wiki!")
        
        if st.button("🧹 Finalize & Cleanup Local Text Files", type="primary", width='stretch'):
            
            # Ensure the queue status is explicitly marked as COMPLETED
            queue_data[target_book]["status"] = "COMPLETED"
            save_queue(queue_data)
            
            # Locate the directory and delete the .txt files
            local_pdf_path = resolve_pdf_path(state, input_folder)
            if local_pdf_path:
                pdf_dir = os.path.dirname(local_pdf_path)
                deleted_count = 0
                
                for sp in state.get("subpages", []):
                    safe_sp = sp.replace("/", "_")
                    ch_file_path = os.path.join(pdf_dir, f"{safe_sp}.txt")
                    
                    if os.path.exists(ch_file_path):
                        os.remove(ch_file_path)
                        deleted_count += 1
                
                st.success(f"✅ Cleanup complete! {deleted_count} local `.txt` files were removed. The Master JSON remains intact.")
            else:
                st.error("❌ Could not locate the local PDF directory to perform cleanup.")
