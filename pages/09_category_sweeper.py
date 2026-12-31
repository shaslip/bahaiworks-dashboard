import streamlit as st
import os
import sys
import json
import re
import time
import requests
import fitz  # PyMuPDF
from PIL import Image
import io
import concurrent.futures
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

# --- Path Setup ---
current_dir = os.path.dirname(os.path.abspath(__file__))
project_root = os.path.dirname(current_dir)
if project_root not in sys.path:
    sys.path.append(project_root)

# --- Imports ---
from src.batch_worker import process_single_page, _fitz_lock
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
from src.mediawiki_uploader import upload_to_bahaiworks, API_URL, fetch_wikitext, inject_text_into_page, get_csrf_token, cleanup_page_seams

# --- Configuration ---
if 'GEMINI_API_KEY' not in os.environ:
    st.error("GEMINI_API_KEY not found. Check your .env file.")
    st.stop()

STATE_FILE = os.path.join(project_root, "category_sweeper_state.json")

# Titles (Periodicals/Reports) to skip automatically
EXCLUDED_TITLES = [
    "The American Bahá’í",
    "Annual Reports",
    "Australian Baha’i Report",
    "Bahai Bulletin",
    "Bahai News India",
    "Bahá’í Canada",
    "Bahá’í Journal",
    "Bahá’í News Bulletin",
    "Bahá’í Youth Bulletin",
    "Brilliant Star",
    "Bulletin",
    "Canadian Bahá’í News",
    "Child's Way",
    "Dialogue",
    "Herald of the South",
    "In Memoriam 1992-1997",
    "Light of the Pacific",
    "Living Nation",
    "Malaysian Bahá’í News",
    "Najm-i-Bák̲h̲tar",
    "National Bahá’í Review",
    "National Teaching Committee Bulletins",
    "One Country",
    "Pulse of the Pioneer",
    "Star of the West",
    "Teach! Canada",
    "Teaching Bulletin of the Nine Year Plan",
    "U.S. Supplement",
    "UK Bahá’í Review",
    "World Order",
    "World Unity"
]

st.set_page_config(page_title="Category Sweeper", page_icon="🧹", layout="wide")

# ==============================================================================
# 1. HELPER FUNCTIONS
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
    table_match = re.search(fr'local\s+{map_name}\s*=\s*\{{([^}}]+)\}}', wikitext, re.IGNORECASE)
    if table_match:
        table_content = table_match.group(1)
        pairs = re.finditer(r'\[(\d+)\]\s*=\s*["\']?(-?\d+)["\']?', table_content)
        for p in pairs:
            offsets[int(p.group(1))] = int(p.group(2))
    return offsets

def normalize_page_templates(wikitext, session):
    """Finds custom templates and converts them to standard {{page|...}} tags."""
    offset_caches = {}

    for template_name, config in CUSTOM_PAGE_CONFIGS.items():
        pattern = fr'\{{\{{\s*{template_name}\s*\|\s*(\d+)\s*\|\s*(\d+)\s*\}}\}}'

        def repl(match):
            vol = int(match.group(1))
            page = int(match.group(2))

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

def int_to_roman(num):
    """Converts an integer to a lowercase roman numeral (1 -> i, 5 -> v)."""
    val = [1000, 900, 500, 400, 100, 90, 50, 40, 10, 9, 5, 4, 1]
    syb = ["m", "cm", "d", "cd", "c", "xc", "l", "xl", "x", "ix", "v", "iv", "i"]
    roman_num = ''
    i = 0
    num = abs(num)
    if num == 0: return "i" 

    while num > 0:
        for _ in range(num // val[i]):
            roman_num += syb[i]
            num -= val[i]
        i += 1
    return roman_num

def calculate_page_label(pdf_page_num, anchor_pdf_page):
    """
    Determines if a page should be Roman (i, ii) or Arabic (1, 2).
    anchor_pdf_page: The PDF page number that corresponds to Book Page 1.
    """
    if anchor_pdf_page is None:
        # No anchor found, assume PDF page 1 = Book page 1
        return str(pdf_page_num)
        
    if pdf_page_num < anchor_pdf_page:
        # Front matter (before Page 1) -> Roman Numerals based on PDF page
        return int_to_roman(pdf_page_num)
    else:
        # Main content -> Offset Calculation
        # Ex: PDF 10 is Page 1. So PDF 10 - 10 + 1 = 1.
        return str(pdf_page_num - anchor_pdf_page + 1)

def parse_page_range(range_string):
    """
    Parses a string like "1-5, 8, 11-13" into a sorted list of integers.
    """
    pages = []
    if not range_string: return []
    try:
        for part in range_string.split(','):
            part = part.strip()
            if '-' in part:
                a, b = part.split('-')
                pages.extend(range(int(a), int(b) + 1))
            elif part.isdigit():
                pages.append(int(part))
        return sorted(list(set(pages)))
    except ValueError:
        return []

def log_small(msg, color="black"):
    """Prints a compact log line."""
    st.markdown(f"<span style='font-size:13px; font-family:monospace; color:{color};'>{msg}</span>", unsafe_allow_html=True)
    
def find_anchor_offset(wikitext):
    """
    Scans for any {{page|N|...|page=X}} where N is an integer to establish the offset.
    Returns X (the PDF page number) corresponding to Book Page 1.
    """
    tags = re.finditer(r'\{\{page\|(.*?)\}\}', wikitext, re.IGNORECASE | re.DOTALL)
    
    for match in tags:
        params = match.group(1)
        # The first parameter is the page label (e.g., '42' in {{page|42|...}})
        label = params.split('|')[0].strip()
        
        if label.isdigit():
            # Find the internal PDF page number
            page_match = re.search(r'page\s*=\s*(\d+)', params, re.IGNORECASE)
            if page_match:
                book_page = int(label)
                pdf_page = int(page_match.group(1))
                # Calculate Anchor: PDF Page corresponding to Book Page 1
                # Formula: Anchor = PDF_Page - Book_Page + 1
                return pdf_page - book_page + 1
    return None

def fetch_parent_author(subpage_title, session=None):
    """
    If title is 'Book/Text', fetches 'Book' and extracts the author from its header.
    Returns the author string or empty string if not found.
    """
    # 1. Determine Parent Title (strip /Text or other subpages)
    if "/" not in subpage_title:
        return ""
    
    parent_title = subpage_title.rsplit("/", 1)[0]
    
    # 2. Fetch Parent Text
    # We use the existing fetch_wikitext function imported from src.mediawiki_uploader
    parent_text, err = fetch_wikitext(parent_title, session=session)
    
    if err or not parent_text:
        return ""

    # 3. Extract Author
    # Looks for | author = Name (multiline safe)
    author_match = re.search(r'\|\s*author\s*=\s*([^\n|]+)', parent_text, re.IGNORECASE)
    
    if author_match:
        return author_match.group(1).strip()
    
    return ""

def get_processing_bounds(wikitext, total_pdf_pages, is_text_subpage):
    """
    Returns (start_page, end_page) for PDF processing.
    If /Text, returns (1, total_pdf_pages).
    Otherwise, scans for the first {{page|...|page=X}} to start,
    and counts total {{page}} tags to determine the end.
    """
    if is_text_subpage:
        return 1, total_pdf_pages

    tags = list(re.finditer(r'\{\{page\|(.*?)\}\}', wikitext, re.IGNORECASE | re.DOTALL))
    
    if not tags:
        # Fallback: If no tags found, process whole PDF
        return 1, total_pdf_pages
        
    # Parse the first tag to find the starting PDF page
    first_params = tags[0].group(1)
    page_match = re.search(r'page\s*=\s*(\d+)', first_params, re.IGNORECASE)
    
    if page_match:
        start_page = int(page_match.group(1))
        # End page is start + count - 1
        end_page = start_page + len(tags) - 1
        # Clamp to physical PDF limit just in case
        return start_page, min(end_page, total_pdf_pages)
        
    return 1, total_pdf_pages

def process_header(wikitext, wiki_title, session=None):
    """
    Updates existing header OR creates a new one.
    - Enforces {{ps|1}} in 'notes'.
    - Adds {{bnreturn}} ONLY if title ends in /Text.
    - Adds 'categories = YYYY' if creating new header and Year category found.
    - Fills 'author' from Parent Page if missing.
    """
    is_text_page = wiki_title.endswith("/Text")
    
    # --- Parent Author Lookup ---
    # We only look this up if we need it (lazy loading inside the logic below)
    parent_author = None 

    def get_author_fill():
        nonlocal parent_author
        if parent_author is None:
            parent_author = fetch_parent_author(wiki_title, session=session)
        return parent_author

    # 1. Check for Existing Header
    header_match = re.search(r'(\{\{header\s*\|.*?\n\}\})', wikitext, re.IGNORECASE | re.DOTALL)
    
    if header_match:
        old_header = header_match.group(1)
        new_header = old_header
        
        # --- Update Notes Section ---
        # (Same logic as before for ps|1 and bnreturn)
        if re.search(r'\|\s*notes\s*=', new_header):
            if "{{ps|" in new_header:
                new_header = re.sub(r'\{\{ps\|\d+\}\}', '{{ps|1}}', new_header)
            else:
                new_header = re.sub(r'(\|\s*notes\s*=\s*)(.*)', r'\1{{ps|1}}\2', new_header)
            
            if is_text_page and "{{bnreturn}}" not in new_header:
                new_header = re.sub(r'(\|\s*notes\s*=\s*)(.*)', r'\1\2{{bnreturn}}', new_header)
            if not is_text_page and "{{bnreturn}}" in new_header:
                new_header = new_header.replace("{{bnreturn}}", "")
        else:
            notes_val = "{{ps|1}}"
            if is_text_page: notes_val += "{{bnreturn}}"
            new_header = new_header.rstrip("}") + f"\n | notes       = {notes_val}\n}}"

        # --- Update Author Section ---
        # Check if author param exists but is empty OR doesn't exist
        author_param_match = re.search(r'\|\s*author\s*=\s*([^\n|]*)', new_header, re.IGNORECASE)
        
        if author_param_match:
            current_val = author_param_match.group(1).strip()
            if not current_val:
                # Param exists but is empty -> Fill it
                found_author = get_author_fill()
                if found_author:
                    # Replace "| author = " with "| author = Horace Holley"
                    new_header = re.sub(r'(\|\s*author\s*=\s*)', f"\\1{found_author}", new_header, count=1)
        else:
            # Param missing entirely -> Add it
            found_author = get_author_fill()
            if found_author:
                # Insert author param after title (or at start if title missing)
                if "| title" in new_header:
                    new_header = re.sub(r'(\|\s*title\s*=.*?\n)', f"\\1 | author      = {found_author}\n", new_header)
                else:
                    new_header = new_header.replace("{{header", f"{{header\n | author      = {found_author}")

        # Replace in text
        if new_header != old_header:
            return wikitext.replace(old_header, new_header)
        return wikitext

    else:
        # 2. Create New Header
        cat_match = re.search(r'\[\[Category:\s*(\d{4})', wikitext)
        cat_str = cat_match.group(1) if cat_match else ""

        notes_str = "{{ps|1}}"
        if is_text_page:
            notes_str += "{{bnreturn}}"

        # Try to find author for the new header
        found_author = get_author_fill()

        new_header = f"""{{{{header
 | title      = [[../]]
 | author     = {found_author}
 | translator = 
 | section    = 
 | previous   = 
 | next       = 
 | notes      = {notes_str}
 | categories = {cat_str}
}}}}"""
        
        return new_header + "\n" + wikitext.lstrip()

def find_and_fix_tag_by_page_num(wikitext, pdf_filename, pdf_page_num, correct_label):
    """
    Robustly finds {{page|...|file=...|page=X}} regardless of the existing label.
    Replaces the ENTIRE tag block (including any trailing {{ocr}}) with the correct clean tag.
    """
    # 1. Find all {{page}} tags in the text
    # Group 1: The full {{page}} tag
    # Group 2: The inner content of {{page}}
    # Group 3: The optional {{ocr}} tag following it
    tags = list(re.finditer(r'(\{\{page\|(.*?)\}\})(\s*\{\{ocr\}\})?', wikitext, re.IGNORECASE | re.DOTALL))
    
    for match in tags:
        full_tag_block = match.group(0) # Includes {{ocr}} if present
        params = match.group(2)         # Content inside {{page|...}}
        
        # Check if this tag belongs to our file and page
        file_check = re.search(r'file\s*=\s*([^|}\n]+)', params, re.IGNORECASE)
        page_check = re.search(r'page\s*=\s*(\d+)', params, re.IGNORECASE)
        
        if file_check and page_check:
            found_filename = file_check.group(1).strip()
            
            # Simple filename match (ignore case/paths)
            if int(page_check.group(1)) == pdf_page_num and \
               os.path.basename(found_filename).lower() == os.path.basename(pdf_filename).lower():
                
                # Found it. Create clean new tag with correct label.
                # Note: We do NOT append {{ocr}}. 
                # This effectively deletes {{ocr}} from the page if it was in 'full_tag_block'.
                new_tag = f"{{{{page|{correct_label}|file={pdf_filename}|page={pdf_page_num}}}}}"
                
                # Replace the entire old block with the new tag
                wikitext = wikitext.replace(full_tag_block, new_tag)
                
                st.toast(f"Fixed Tag: PDF {pdf_page_num} -> {correct_label}", icon="🔧")
                return wikitext
                
    return wikitext

def remove_tag_by_page_num(wikitext, pdf_filename, pdf_page_num):
    """
    Removes the {{page|...}} tag completely if the page is returned as --BLANK--.
    """
    tags = list(re.finditer(r'(\{\{page\|(.*?)\}\})(\s*\{\{ocr\}\})?', wikitext, re.IGNORECASE | re.DOTALL))
    
    for match in tags:
        full_tag_block = match.group(0) # Includes {{ocr}} if present
        params = match.group(2)         # Content inside {{page|...}}
        
        file_check = re.search(r'file\s*=\s*([^|}\n]+)', params, re.IGNORECASE)
        page_check = re.search(r'page\s*=\s*(\d+)', params, re.IGNORECASE)
        
        if file_check and page_check:
            found_filename = file_check.group(1).strip()
            
            if int(page_check.group(1)) == pdf_page_num and \
               os.path.basename(found_filename).lower() == os.path.basename(pdf_filename).lower():
                
                # Remove the entire tag block
                wikitext = wikitext.replace(full_tag_block, "")
                # Clean up any leftover excess newlines caused by removal
                wikitext = re.sub(r'\n{3,}', '\n\n', wikitext)
                
                st.toast(f"Removed Blank Tag: PDF {pdf_page_num}", icon="🗑️")
                return wikitext
                
    return wikitext

def build_pdf_index(root_folder):
    """
    Recursively scans the folder and creates a dictionary:
    { "filename.pdf": "/full/path/to/filename.pdf" }
    """
    pdf_index = {}
    st.toast(f"Indexing PDFs in {root_folder}...", icon="🔍")
    
    for dirpath, _, filenames in os.walk(root_folder):
        for f in filenames:
            if f.lower().endswith(".pdf"):
                # We store just the filename as key
                pdf_index[f] = os.path.join(dirpath, f)
                
    return pdf_index

def get_category_members(category_name, limit=5000, session=None):
    """
    Fetches pages belonging to a specific category.
    Handles pagination to get all members.
    """
    members = []
    params = {
        "action": "query",
        "list": "categorymembers",
        "cmtitle": category_name,
        "cmlimit": "500", # Max for non-bots, 5000 for bots
        "format": "json"
    }
    
    headers = {"User-Agent": "BahaiWorksSweeper/1.0"}
    req_obj = session if session else requests
    
    while True:
        try:
            response = req_obj.get(API_URL, params=params, headers=headers, timeout=30)
            data = response.json()
            
            if 'error' in data:
                st.error(f"API Error: {data['error']}")
                break
                
            chunk = data.get('query', {}).get('categorymembers', [])
            members.extend(chunk)
            
            # Check for continuation
            if 'continue' in data:
                params.update(data['continue'])
            else:
                break
                
            if len(members) >= limit:
                break
                
        except Exception as e:
            st.error(f"Network Error fetching category: {e}")
            break
            
    return members

def get_page_image_data(pdf_path, page_num_1_based):
    """Extracts image from local PDF using PyMuPDF."""
    try:
        doc = fitz.open(pdf_path)
        if page_num_1_based > len(doc) or page_num_1_based < 1:
            doc.close()
            return None
        
        page = doc.load_page(page_num_1_based - 1)
        pix = page.get_pixmap(matrix=fitz.Matrix(2, 2)) # High res for OCR
        img = Image.open(io.BytesIO(pix.tobytes("png")))
        doc.close()
        return img
    except Exception as e:
        st.error(f"Error reading PDF {pdf_path}: {e}")
        return None

def render_ocr_telemetry(pages_to_process, page_futures, shared_results, shared_log_list, ui_holders):
    """Updates the live metric cards, straggler radar, full-height color-coded page grid, and filtered warning log."""
    total_pages = len(pages_to_process)
    docai_pages = set()
    error_pages = set()
    skipped_cached_pages = set()
    warning_logs = []

    for msg in list(shared_log_list):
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

    # 3. Full-View Color-Coded Page Heatmap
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

def run_parallel_proofreading(
    pages_to_process,
    local_path,
    pdf_filename,
    ocr_strategy,
    wiki_title,
    container,
    max_workers=100,
    retry_on_rate_limit=False,
):
    """
    Runs high-concurrency per-page proofreading using ThreadPoolExecutor(max_workers=100)
    and a single shared fitz.Document, matching book_reproofreader's fast OCR engine.
    Returns (all_extracted_text_dict, checkpoint_path).
    """
    safe_pdf_name = os.path.basename(pdf_filename)
    checkpoint_path = os.path.join(project_root, f"temp_{safe_pdf_name}_checkpoint.json")

    shared_results = {}
    if os.path.exists(checkpoint_path):
        try:
            with open(checkpoint_path, "r", encoding="utf-8") as f:
                loaded_temp = json.load(f)
                shared_results = {str(k): v for k, v in loaded_temp.items() if v}
            if shared_results:
                container.info(
                    f"🔄 Resuming from checkpoint: **{len(shared_results)} / {len(pages_to_process)}** pages already saved."
                )
        except json.JSONDecodeError:
            shared_results = {}

    if wiki_title.endswith("/Text"):
        book_title = wiki_title.rsplit("/", 1)[0]
        chapter_title = None
    elif "/" in wiki_title:
        book_title = wiki_title.split("/", 1)[0]
        chapter_title = wiki_title.rsplit("/", 1)[1]
    else:
        book_title = wiki_title
        chapter_title = None

    ocr_progress_bar = container.progress(0)
    m_cols = container.columns(4)
    straggler_holder = container.empty()
    grid_holder = container.empty()
    with container.expander("⚠️ Warnings & DocAI Fallbacks Log", expanded=True):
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

    attempts = 2 if retry_on_rate_limit else 1
    for attempt in range(attempts):
        fatal_error = False
        fatal_error_msg = ""
        shared_log_list = []

        pdf_doc = fitz.open(local_path)
        executor = concurrent.futures.ThreadPoolExecutor(max_workers=max_workers)
        page_futures = {
            page_num: executor.submit(
                process_single_page,
                page_num,
                pdf_doc,
                ocr_strategy,
                checkpoint_path,
                shared_results,
                shared_log_list,
                book_title=book_title,
                chapter_title=chapter_title,
            )
            for page_num in pages_to_process
        }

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
            if retry_on_rate_limit and attempt == 0:
                container.warning(
                    f"⚠️ Fatal API/Network error detected: `{fatal_error_msg}`. Sleeping for 15 minutes before retrying once..."
                )
                retry_countdown = container.empty()
                for remaining in range(900, 0, -1):
                    mins, secs = divmod(remaining, 60)
                    retry_countdown.code(f"Retrying OCR in: {mins:02d}:{secs:02d}")
                    time.sleep(1)
                retry_countdown.empty()
                container.info("🔄 Retrying OCR page processing...")
            else:
                container.error(f"❌ FATAL: `{fatal_error_msg}`. Halting execution (checkpoint preserved).")
                st.stop()
        else:
            break

    all_extracted_text = {
        int(k): v
        for k, v in shared_results.items()
        if isinstance(v, str)
    }
    return all_extracted_text, checkpoint_path


SWEEPER_BATCH_STATE_PATH = Path(project_root) / "sweeper_batch_jobs.json"


def normalize_wiki_title_input(raw_input):
    """Accepts either a plain wiki title or a full https://bahai.works/... URL and returns a clean title."""
    val = (raw_input or "").strip()
    if not val:
        return ""
    if val.startswith(("http://", "https://")):
        parsed = urlparse(val)
        qs = parse_qs(parsed.query)
        if "title" in qs and qs["title"]:
            val = qs["title"][0]
        else:
            val = parsed.path.lstrip("/")
            if val.startswith("wiki/"):
                val = val[5:]
    val = unquote(val).split("#", 1)[0].strip()
    return val.replace("_", " ")


def _has_page_tag(wikitext, pdf_filename, pdf_page_num):
    """Returns True if wikitext already contains a {{page|...|file=...|page=X}} tag for this file & page."""
    target_base = os.path.basename(pdf_filename).lower()
    for match in re.finditer(r'\{\{page\|(.*?)\}\}', wikitext, re.IGNORECASE | re.DOTALL):
        params = match.group(1)
        f_m = re.search(r'file\s*=\s*([^|}\n]+)', params, re.IGNORECASE)
        p_m = re.search(r'page\s*=\s*(\d+)', params, re.IGNORECASE)
        if f_m and p_m and int(p_m.group(1)) == pdf_page_num and os.path.basename(f_m.group(1).strip()).lower() == target_base:
            return True
    return False


def inject_or_append_page(wikitext, pdf_filename, pdf_page_num, correct_label, final_text):
    """
    Injects proofread text into an existing {{page}} tag if present; otherwise appends a new
    {{page|label|file=...|page=N}} block (preserving any existing header and trailing footer/categories).
    Returns (updated_wikitext, err_or_none).
    """
    if final_text.strip() == "--BLANK--":
        return remove_tag_by_page_num(wikitext, pdf_filename, pdf_page_num), None

    if _has_page_tag(wikitext, pdf_filename, pdf_page_num):
        updated = find_and_fix_tag_by_page_num(wikitext, pdf_filename, pdf_page_num, correct_label)
        if not final_text:
            return updated, None
        res_wt, err = inject_text_into_page(updated, correct_label, final_text, pdf_filename)
        return (res_wt if not err else updated), err

    if not final_text:
        return wikitext, None

    block = f"{{{{page|{correct_label}|file={pdf_filename}|page={pdf_page_num}}}}}\n{final_text.strip()}"
    footer_m = re.search(r'(\n?\s*(?:__(?:NO)?TOC__|\[\[Category:[^\]]+\]\])\s*)+$', wikitext, re.IGNORECASE)
    if footer_m:
        head = wikitext[:footer_m.start()].rstrip()
        tail = wikitext[footer_m.start():].lstrip("\n")
        sep = "\n\n" if head else ""
        return f"{head}{sep}{block}\n{tail}", None

    head = wikitext.rstrip()
    sep = "\n\n" if head else ""
    return f"{head}{sep}{block}\n", None


def _resolve_manual_target(
    manual_title_raw,
    manual_range,
    manual_pdf_override,
    manual_range_mode,
    manual_start_book_page,
    input_folder,
    session,
):
    """Shared prep for Manual Target Live & Batch: normalizes URL/title, resolves PDF override, and computes pdf_targets."""
    manual_title = normalize_wiki_title_input(manual_title_raw)
    if not manual_title:
        st.error("Please enter a valid Wiki Page Title or URL.")
        st.stop()

    range_input = manual_range.strip().lower()
    is_frontmatter = range_input == "frontmatter"
    is_all = range_input == "all"
    target_labels = []
    if not is_frontmatter and not is_all:
        target_labels = parse_page_range(manual_range)
        if not target_labels:
            st.error("Invalid page range.")
            st.stop()

    log_small(f"🔍 Target Page: <b>{manual_title}</b>", color="#444")
    current_text, err = fetch_wikitext(manual_title, session=session)
    if err:
        log_small(f"&nbsp;&nbsp;&nbsp;&nbsp;ℹ️ Page does not exist yet or is empty ({err}). Will create/populate it.", color="#666")
        current_text = ""
    current_text = normalize_page_templates(current_text or "", session)
    if is_all:
        current_text = process_header(current_text, manual_title, session=session)

    local_path = None
    pdf_filename = None
    override_val = (manual_pdf_override or "").strip().strip('"').strip("'")
    if override_val:
        if os.path.isfile(override_val):
            local_path = override_val
            pdf_filename = os.path.basename(override_val)
        else:
            with st.spinner("Indexing Local PDFs..."):
                pdf_index = build_pdf_index(input_folder)
            local_path = pdf_index.get(override_val)
            if not local_path:
                lower_map = {k.lower(): (k, v) for k, v in pdf_index.items()}
                hit = lower_map.get(os.path.basename(override_val).lower())
                if hit:
                    pdf_filename, local_path = hit
            else:
                pdf_filename = override_val
            if not local_path:
                st.error(f"Override PDF '{override_val}' not found locally.")
                st.stop()
    else:
        file_match = re.search(r'file\s*=\s*([^|}\n]+)', current_text, re.IGNORECASE)
        if not file_match:
            st.error("No 'file=' parameter found on the wiki page. Enter a filename or full path in **Local PDF Override** above.")
            st.stop()
        pdf_filename = file_match.group(1).strip()
        with st.spinner("Indexing Local PDFs..."):
            pdf_index = build_pdf_index(input_folder)
        local_path = pdf_index.get(pdf_filename)
        if not local_path:
            st.error(f"PDF '{pdf_filename}' not found locally.")
            st.stop()

    try:
        with fitz.open(local_path) as doc:
            total_pdf_pages = len(doc)
    except Exception as e:
        st.error(f"Failed to open PDF: {e}")
        st.stop()

    existing_anchor = find_anchor_offset(current_text)
    use_pdf_pages = manual_range_mode.startswith("PDF Pages")
    _, scope_end = get_processing_bounds(current_text, total_pdf_pages, manual_title.endswith("/Text"))

    if is_frontmatter:
        anchor_pdf_page = existing_anchor if existing_anchor is not None else 1
        if anchor_pdf_page <= 1:
            st.error("No frontmatter detected (Anchor is PDF page 1).")
            st.stop()
        pdf_targets = list(range(1, anchor_pdf_page))
    elif is_all:
        anchor_pdf_page = existing_anchor if existing_anchor is not None else 1
        pdf_targets = list(range(1, scope_end + 1))
    elif use_pdf_pages:
        pdf_targets = [p for p in target_labels if 1 <= p <= total_pdf_pages]
        if not pdf_targets:
            st.error(f"No valid PDF pages in range (PDF has {total_pdf_pages} pages).")
            st.stop()
        if (manual_start_book_page or "").strip().isdigit():
            anchor_pdf_page = pdf_targets[0] - int(manual_start_book_page.strip()) + 1
        elif existing_anchor is not None:
            anchor_pdf_page = existing_anchor
        else:
            anchor_pdf_page = 1
        scope_end = pdf_targets[-1]
    else:
        anchor_pdf_page = existing_anchor if existing_anchor is not None else 1
        pdf_targets = [bp + anchor_pdf_page - 1 for bp in target_labels if 1 <= (bp + anchor_pdf_page - 1) <= total_pdf_pages]
        if not pdf_targets:
            st.error(f"No valid PDF pages resolved from book range (Anchor={anchor_pdf_page}, PDF pages={total_pdf_pages}).")
            st.stop()

    return manual_title, current_text, pdf_filename, local_path, pdf_targets, anchor_pdf_page, scope_end, is_all


def _apply_sweeper_batch_run(run_id, rerun_when_done=True):
    """Downloads sweeper batch outputs, runs DocAI fallback on blocked pages, injects wikitext, and uploads."""
    prog = st.progress(0)
    status_box = st.container(border=True)
    log_area = st.empty()

    def _cb(msg, pct):
        log_area.info(msg)
        prog.progress(min(1.0, max(0.0, pct)))

    updated_run, ingested_cnt, fallback_items = ingest_periodical_batch_results(
        run_id, state_path=SWEEPER_BATCH_STATE_PATH, progress_callback=_cb
    )
    items = updated_run.get("issues", [])

    if fallback_items:
        status_box.warning(f"🤖 Running DocAI fallback for **{len(fallback_items)}** blocked/missing page(s)...")
        fb_prog = st.progress(0)
        run_docai_fallback_for_items(
            items,
            fallback_items,
            max_workers=10,
            progress_callback=lambda done, total: fb_prog.progress(done / total if total else 1.0),
        )

    session = requests.Session()
    get_csrf_token(session)

    for item in items:
        if item.get("uploaded"):
            continue
        wiki_title = item["wiki_title"]
        pdf_filename = item["pdf_filename"]
        anchor_pdf_page = item.get("anchor_pdf_page")
        scope_end = item.get("scope_end")
        pages_to_process = item.get("pages_to_process", [])
        wip_file_path = item["wip_file_path"]
        temp_path = item["temp_master_path"]

        if not os.path.exists(temp_path):
            status_box.warning(f"⚠️ No checkpoint found for `{wiki_title}` — skipping.")
            continue
        try:
            with open(temp_path, "r", encoding="utf-8") as f:
                extracted = {int(k): v for k, v in json.load(f).items() if isinstance(v, str)}
        except Exception as e:
            status_box.error(f"❌ Failed reading checkpoint for `{wiki_title}`: {e}")
            continue

        if os.path.exists(wip_file_path):
            with open(wip_file_path, "r", encoding="utf-8") as f:
                current_text = f.read()
        else:
            current_text, err = fetch_wikitext(wiki_title, session=session)
            if err and "not found" not in str(err).lower() and "missing" not in str(err).lower():
                status_box.error(f"❌ Could not fetch `{wiki_title}`: {err}")
                continue
            current_text = normalize_page_templates(current_text or "", session)
            if item.get("process_header_flag"):
                current_text = process_header(current_text, wiki_title, session=session)

        for page_num in pages_to_process:
            final_text = extracted.get(page_num, "")
            correct_label = calculate_page_label(page_num, anchor_pdf_page)
            current_text, _ = inject_or_append_page(current_text, pdf_filename, page_num, correct_label, final_text)
            if scope_end is not None and page_num == scope_end and "__NOTOC__" not in current_text:
                current_text += "\n__NOTOC__"

        cleaned_text = cleanup_page_seams(current_text)
        cleaned_text = re.sub(r'https?://(?:www\.)?youtu\.be/([a-zA-Z0-9_-]+)', r'https://www.youtube.com/watch?v=\1', cleaned_text)
        summary = item.get("edit_summary") or f"Bot: Batch Proofread ({wiki_title})"
        res = upload_to_bahaiworks(wiki_title, cleaned_text, summary, session=session)
        if res.get('edit', {}).get('result') == 'Success':
            mark_batch_issue_uploaded(run_id, wiki_title, state_path=SWEEPER_BATCH_STATE_PATH)
            if item.get("member_index") is not None:
                save_state(item["member_index"] + 1, 1, wiki_title)
            for p in (wip_file_path, temp_path):
                if os.path.exists(p):
                    try:
                        os.remove(p)
                    except OSError:
                        pass
            status_box.success(f"✅ Uploaded `{wiki_title}`")
        else:
            status_box.error(f"❌ Upload failed for `{wiki_title}`: {res}")
            break

    st.success(f"🎉 Sweeper batch run `{run_id}` complete!")
    if rerun_when_done:
        st.rerun()


def _poll_sweeper_batch_until_ready(run_id, poll_interval_sec=60):
    """Polls a Sweeper Batch Run every `poll_interval_sec`s and downloads/uploads once all shards finish."""
    st.info("🔁 Auto-polling Gemini Batch API. Reload or close this tab anytime to stop polling without affecting Google Batch jobs.")
    status_holder = st.empty()
    countdown_holder = st.empty()

    while True:
        try:
            updated_run = refresh_periodical_batch_run(run_id, state_path=SWEEPER_BATCH_STATE_PATH)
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
                _apply_sweeper_batch_run(run_id)
            else:
                st.error("❌ All shards ended without succeeding. Nothing to download.")
            return

        for rem in range(poll_interval_sec, 0, -1):
            countdown_holder.caption(f"Next check in {rem}s...")
            time.sleep(1)


def _poll_all_sweeper_batches(poll_interval_sec=60):
    """Polls all unfinished Sweeper Batch Runs every `poll_interval_sec`s and downloads/uploads each one as it finishes."""
    st.info("🔁 Auto-polling ALL active Sweeper batches. Reload or close this tab anytime to stop polling without affecting Google Batch jobs.")
    status_holder = st.empty()
    countdown_holder = st.empty()

    while True:
        runs = load_periodical_batch_registry(SWEEPER_BATCH_STATE_PATH)
        active_runs = []
        for r in runs:
            shards = r.get("shards", [])
            items = r.get("issues", [])
            all_term = bool(shards) and all(s.get("state") in BATCH_TERMINAL_STATES for s in shards)
            succ = sum(1 for s in shards if s.get("state") in ("JOB_STATE_SUCCEEDED", "JOB_STATE_PARTIALLY_SUCCEEDED"))
            unup = any(not it.get("uploaded") for it in items)
            if (not all_term) or (succ > 0 and unup):
                active_runs.append(r)

        if not active_runs:
            countdown_holder.empty()
            st.success("🎉 All active sweeper batches finished and uploaded!")
            st.rerun()
            return

        lines = [f"**Last checked at `{time.strftime('%H:%M:%S')}`** — Active batches: **{len(active_runs)}**"]
        ready_to_apply = []

        for r in active_runs:
            rid = r["run_id"]
            try:
                updated = refresh_periodical_batch_run(rid, state_path=SWEEPER_BATCH_STATE_PATH)
            except Exception as e:
                lines.append(f"- `{r.get('display_name', rid)}`: ⚠️ transient poll error ({e})")
                continue

            shards = updated.get("shards", [])
            items = updated.get("issues", [])
            succ = sum(1 for s in shards if s.get("state") in ("JOB_STATE_SUCCEEDED", "JOB_STATE_PARTIALLY_SUCCEEDED"))
            all_term = bool(shards) and all(s.get("state") in BATCH_TERMINAL_STATES for s in shards)
            unup = any(not it.get("uploaded") for it in items)
            shard_str = ", ".join(
                f"S{s.get('shard_index', 0) + 1}: `{s.get('state', '?').replace('JOB_STATE_', '')}`"
                for s in shards
            )
            lines.append(f"- **`{updated.get('display_name', rid)}`** — Shards: **{succ}/{len(shards)}** ({shard_str})")
            if all_term and succ > 0 and unup:
                ready_to_apply.append(rid)

        status_holder.markdown("\n".join(lines))

        if ready_to_apply:
            countdown_holder.empty()
            for rid in ready_to_apply:
                _apply_sweeper_batch_run(rid, rerun_when_done=False)
            continue

        for rem in range(poll_interval_sec, 0, -1):
            countdown_holder.caption(f"Next check in {rem}s...")
            time.sleep(1)


def render_sweeper_batch_panel(key_prefix="sw"):
    """Renders the full-width persistent Async Gemini Batch Jobs panel for Category Sweeper."""
    runs = load_periodical_batch_registry(SWEEPER_BATCH_STATE_PATH)
    if not runs:
        return

    active_count = sum(
        1 for r in runs
        if (not all(s.get("state") in BATCH_TERMINAL_STATES for s in r.get("shards", [])))
        or (
            any(s.get("state") in ("JOB_STATE_SUCCEEDED", "JOB_STATE_PARTIALLY_SUCCEEDED") for s in r.get("shards", []))
            and any(not it.get("uploaded") for it in r.get("issues", []))
        )
    )

    with st.expander(f"📦 Async Sweeper Batch Jobs ({len(runs)} saved)", expanded=True):
        if active_count > 0:
            if st.button(
                f"🔁 Poll All Active Batches ({active_count})",
                key=f"{key_prefix}_poll_all_active",
                type="primary",
                use_container_width=True,
                help="Polls every unfinished batch every 60s and downloads, DocAI-rescues, and uploads each one sequentially as soon as it finishes.",
            ):
                _poll_all_sweeper_batches(poll_interval_sec=60)
        for run in runs:
            run_id = run["run_id"]
            shards = run.get("shards", [])
            items = run.get("issues", [])
            succ_shards = sum(1 for s in shards if s.get("state") in ("JOB_STATE_SUCCEEDED", "JOB_STATE_PARTIALLY_SUCCEEDED"))
            failed_shards = sum(1 for s in shards if s.get("state") in ("JOB_STATE_FAILED", "JOB_STATE_CANCELLED", "JOB_STATE_EXPIRED"))
            all_terminal = bool(shards) and all(s.get("state") in BATCH_TERMINAL_STATES for s in shards)
            uploaded_cnt = sum(1 for it in items if it.get("uploaded"))

            with st.container(border=True):
                st.markdown(
                    f"**`{run.get('display_name', run_id)}`** — "
                    f"**{len(items)}** page(s) (**{run.get('submitted_pages', 0)}** submitted / **{run.get('total_pages', 0)}** total PDF pages) | "
                    f"Shards: **{succ_shards}/{len(shards)}** succeeded"
                    + (f" ({failed_shards} failed/cancelled)" if failed_shards else "")
                    + f" | Uploaded: **{uploaded_cnt}/{len(items)}**"
                )
                shard_summary = ", ".join(
                    f"S{s.get('shard_index', 0) + 1}: `{s.get('state', '?').replace('JOB_STATE_', '')}` ({s.get('page_count', 0)}p)"
                    for s in shards
                )
                st.caption(f"Created: {run.get('created_at', '')[:19]} UTC | {shard_summary}")

                bc1, bc2, bc3, bc4, bc5 = st.columns([1.2, 1.3, 2.3, 1.0, 1.0])
                with bc1:
                    refresh_clicked = st.button("🔄 Refresh", key=f"{key_prefix}_bref_{run_id}", use_container_width=True)
                with bc2:
                    poll_clicked = st.button(
                        "🔁 Poll for Me",
                        key=f"{key_prefix}_bpoll_{run_id}",
                        disabled=all_terminal,
                        use_container_width=True,
                        help="Polls every 60s and automatically downloads, runs DocAI rescue, and uploads when done.",
                    )
                with bc3:
                    can_apply = all_terminal and succ_shards > 0 and uploaded_cnt < len(items)
                    apply_clicked = st.button(
                        "⬇️ Download, DocAI Rescue & Upload" if all_terminal else "⏳ Waiting for All Shards...",
                        key=f"{key_prefix}_bapply_{run_id}",
                        type="primary",
                        disabled=not can_apply,
                        use_container_width=True,
                    )
                with bc4:
                    cancel_clicked = st.button("🛑 Cancel", key=f"{key_prefix}_bcancel_{run_id}", disabled=all_terminal, use_container_width=True)
                with bc5:
                    remove_clicked = st.button("🗑️ Remove", key=f"{key_prefix}_brem_{run_id}", use_container_width=True)

                if refresh_clicked:
                    with st.spinner("Polling Gemini Batch API..."):
                        refresh_periodical_batch_run(run_id, state_path=SWEEPER_BATCH_STATE_PATH)
                    st.rerun()
                if poll_clicked:
                    _poll_sweeper_batch_until_ready(run_id, poll_interval_sec=60)
                if apply_clicked:
                    _apply_sweeper_batch_run(run_id)
                if cancel_clicked:
                    with st.spinner("Cancelling active shards..."):
                        cancel_periodical_batch_run(run_id, state_path=SWEEPER_BATCH_STATE_PATH)
                    st.rerun()
                if remove_clicked:
                    remove_periodical_batch_run(run_id, state_path=SWEEPER_BATCH_STATE_PATH)
                    st.rerun()


# ==============================================================================
# 2. STATE MANAGEMENT
# ==============================================================================

def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, 'r') as f:
            try:
                data = json.load(f)
                if "member_index" in data and "pdf_page_num" in data:
                    return data
            except json.JSONDecodeError:
                pass
    return {"member_index": 0, "pdf_page_num": 1, "last_title": None}

def save_state(member_index, pdf_page_num, title):
    state = {
        "member_index": member_index, 
        "pdf_page_num": pdf_page_num,
        "last_title": title
    }
    with open(STATE_FILE, 'w') as f:
        json.dump(state, f)

def reset_state():
    if os.path.exists(STATE_FILE):
        os.remove(STATE_FILE)
    return {"member_index": 0, "pdf_page_num": 1, "last_title": None}

# ==============================================================================
# 3. UI & LOGIC
# ==============================================================================

st.title("🧹 Category Sweeper: Full PDF Processing")
st.markdown("Autonomously iterates through the maintenance category, finds local PDFs, updates headers, fixes tags, and proofreads.")

# --- Sidebar ---
st.sidebar.header("Configuration")
input_folder = st.sidebar.text_input("Local PDF Root Folder", value="/home/sarah/Desktop/Projects/Bahai.works/English/")
ocr_strategy = st.sidebar.radio(
    "OCR Strategy", 
    ["Gemini (Default)", "DocAI Only"], 
    help="DocAI Only skips Gemini and goes straight to Google Cloud Vision OCR."
)

run_mode = st.sidebar.radio("Run Mode", ["Test (1 Book Only)", "Production (Continuous)"])

st.sidebar.divider()
state = load_state()

if st.sidebar.button("🗑️ Reset State"):
    state = reset_state()
    st.sidebar.success("State cleared. Will start from top of category.")
    st.rerun()

st.sidebar.info(f"Resuming at Index: {state['member_index']}\nPDF Page: {state['pdf_page_num']}")

# --- Main Work Area ---

if not os.path.exists(input_folder):
    st.error(f"❌ Input folder does not exist: {input_folder}")
    st.stop()

# TABS
tab_auto, tab_manual = st.tabs(["🤖 Auto Category Sweeper", "🎯 Manual Target"])

# ==============================================================================
# TAB 1: AUTO SWEEPER
# ==============================================================================
with tab_auto:
    # Layout
    col1, col_bn, col_bbtn, col2 = st.columns([1.3, 0.7, 1.8, 1.0])
    with col1:
        start_btn = st.button("🚀 Start Sweeper (Live)", type="primary", use_container_width=True)
    with col_bn:
        auto_batch_n = st.number_input("Batch Count", min_value=1, max_value=100, value=10, step=1, label_visibility="collapsed")
    with col_bbtn:
        auto_batch_btn = st.button(
            f"📦 Submit Next {int(auto_batch_n)} Book(s) to Gemini Batch API (50% Off)",
            disabled=(ocr_strategy == "DocAI Only"),
            use_container_width=True,
        )
    with col2:
        stop_btn = st.button("🛑 Stop", key="auto_stop_btn", use_container_width=True)

    render_sweeper_batch_panel(key_prefix="auto")

    status_container = st.container(border=True)
    log_area = st.empty()

    if auto_batch_btn:
        session = requests.Session()
        try:
            with st.spinner("🔐 Authenticating with MediaWiki..."):
                get_csrf_token(session)
        except Exception as e:
            st.error(f"Authentication Failed: {e}")
            st.stop()

        with st.spinner("Indexing Local PDFs & Fetching Category..."):
            pdf_index = build_pdf_index(input_folder)
            members = get_category_members("Category:Pages_needing_proofreading", session=session)

        start_idx = state['member_index']
        prepared_items = []
        prep_status = st.empty()
        prep_prog = st.progress(0)

        for i in range(start_idx, len(members)):
            if len(prepared_items) >= int(auto_batch_n):
                break
            wiki_title = members[i]['title']
            if any(wiki_title.startswith(exclude) for exclude in EXCLUDED_TITLES):
                save_state(i + 1, 1, wiki_title)
                continue

            wip_file_path = os.path.join(project_root, f"wip_{wiki_title.replace('/', '_')}.txt")
            if not os.path.exists(wip_file_path):
                current_text, err = fetch_wikitext(wiki_title, session=session)
                if err or not current_text:
                    continue
                current_text = normalize_page_templates(current_text, session)
                current_text = process_header(current_text, wiki_title, session=session)
                with open(wip_file_path, "w", encoding="utf-8") as f:
                    f.write(current_text)
            else:
                with open(wip_file_path, "r", encoding="utf-8") as f:
                    current_text = f.read()

            file_match = re.search(r'file\s*=\s*([^|}\n]+)', current_text, re.IGNORECASE)
            if not file_match:
                continue
            pdf_filename = file_match.group(1).strip()
            local_path = pdf_index.get(pdf_filename)
            if not local_path:
                continue
            try:
                with fitz.open(local_path) as doc:
                    total_pdf_pages = len(doc)
            except Exception:
                continue

            anchor_pdf_page = find_anchor_offset(current_text)
            is_text_subpage = wiki_title.endswith("/Text")
            scope_start, scope_end = get_processing_bounds(current_text, total_pdf_pages, is_text_subpage)
            start_pdf_page = max(state['pdf_page_num'], scope_start) if i == start_idx else scope_start
            pages_to_process = list(range(start_pdf_page, scope_end + 1))
            if not pages_to_process:
                continue

            safe_pdf = os.path.basename(pdf_filename)
            prepared_items.append({
                "wiki_title": wiki_title,
                "book_title": wiki_title.rsplit("/", 1)[0] if wiki_title.endswith("/Text") else wiki_title.split("/", 1)[0],
                "pdf_filename": pdf_filename,
                "pdf_path": local_path,
                "page_count": len(pages_to_process),
                "pages_to_process": pages_to_process,
                "anchor_pdf_page": anchor_pdf_page,
                "scope_end": scope_end,
                "member_index": i,
                "process_header_flag": True,
                "edit_summary": f"Bot: Auto Batch Proofread Full Range (Ended PDF {scope_end})",
                "wip_file_path": wip_file_path,
                "temp_master_path": os.path.join(project_root, f"temp_{safe_pdf}_checkpoint.json"),
                "uploaded": False,
            })

        if not prepared_items:
            st.warning("No matching local PDFs found in the upcoming category entries.")
        else:
            try:
                rec = submit_periodical_batch_run(
                    prepared_issues=prepared_items,
                    base_title=f"Sweeper_{len(prepared_items)}_books",
                    shard_size=500,
                    state_path=SWEEPER_BATCH_STATE_PATH,
                    progress_callback=lambda msg, pct: (prep_status.info(msg), prep_prog.progress(min(1.0, max(0.0, pct)))),
                )
                st.success(f"🎉 Submitted Batch Run `{rec['run_id']}`: **{len(rec['shards'])}** shard(s), **{rec['submitted_pages']}** page(s)!")
                time.sleep(1.5)
                st.rerun()
            except Exception as e:
                st.error(f"❌ Batch submission failed: {e}")

    if start_btn:
        # 1. SETUP SHARED SESSION
        session = requests.Session()
        try:
            with st.spinner("🔐 Authenticating with MediaWiki..."):
                get_csrf_token(session)
                st.success("Authenticated successfully!")
        except Exception as e:
            st.error(f"Authentication Failed: {e}")
            st.stop()

        # --- UI Setup ---
        progress_bar = st.progress(0)
        current_status_line = st.empty() 
        
        # 1. Index PDFs
        with st.spinner("Indexing Local PDFs..."):
            pdf_index = build_pdf_index(input_folder)
            st.success(f"Indexed {len(pdf_index)} PDF files.")
            
        # 2. Fetch Category
        with st.spinner("Fetching Wiki Category Members..."):
            members = get_category_members("Category:Pages_needing_proofreading", session=session)
            st.info(f"Found {len(members)} pages needing proofreading.")

        # 3. Resume Logic
        start_idx = state['member_index']
        
        # --- OUTER LOOP: Wiki Pages ---
        for i in range(start_idx, len(members)):
            
            page_obj = members[i]
            wiki_title = page_obj['title']
            
            # --- Check Exclusions ---
            if any(wiki_title.startswith(exclude) for exclude in EXCLUDED_TITLES):
                current_status_line.text(f"Scanning {i}/{len(members)}: Skipping excluded '{wiki_title}'...")
                save_state(i + 1, 1, wiki_title)
                continue
            
            log_small(f"📚 ({i+1}/{len(members)}) Processing: <b>{wiki_title}</b>", color="#444")

            # A. Fetch Wikitext
            wip_file_path = os.path.join(project_root, f"wip_{wiki_title.replace('/', '_')}.txt")
            if not os.path.exists(wip_file_path):
                current_text, err = fetch_wikitext(wiki_title, session=session)
                if err:
                    log_small(f"&nbsp;&nbsp;&nbsp;&nbsp;❌ Error fetching text: {err}", color="red")
                    continue
                
                # --- Normalize custom templates ---
                current_text = normalize_page_templates(current_text, session)
                # B. Header Processing
                current_text = process_header(current_text, wiki_title, session=session)

                with open(wip_file_path, "w", encoding="utf-8") as f:
                    f.write(current_text)
            else:
                with open(wip_file_path, "r", encoding="utf-8") as f:
                    current_text = f.read()

            # C. Identify PDF Filename
            file_match = re.search(r'file\s*=\s*([^|}\n]+)', current_text, re.IGNORECASE)
            if not file_match:
                log_small(f"&nbsp;&nbsp;&nbsp;&nbsp;⚠️ 'file=' parameter not found in wikitext. Skipping.", color="#d97706")
                save_state(i + 1, 1, wiki_title) 
                continue
                
            pdf_filename = file_match.group(1).strip()
            
            # D. Locate Local PDF
            local_path = pdf_index.get(pdf_filename)
            if not local_path:
                log_small(f"&nbsp;&nbsp;&nbsp;&nbsp;❌ PDF '{pdf_filename}' not found in local index. Skipping.", color="red")
                save_state(i + 1, 1, wiki_title)
                continue
                
            # E. Determine Offset (Anchor)
            anchor_pdf_page = find_anchor_offset(current_text)
                
            # F. Determine Start Page for PDF Loop
            try:
                doc = fitz.open(local_path)
                total_pdf_pages = len(doc)
                doc.close()
            except Exception as e:
                log_small(f"&nbsp;&nbsp;&nbsp;&nbsp;❌ Failed to open local PDF: {e}", color="red")
                continue

            # G. Processing Bounds
            is_text_subpage = wiki_title.endswith("/Text")
            scope_start, scope_end = get_processing_bounds(current_text, total_pdf_pages, is_text_subpage)

            if i == state['member_index']:
                start_pdf_page = max(state['pdf_page_num'], scope_start)
            else:
                start_pdf_page = scope_start

            pages_to_process = list(range(start_pdf_page, scope_end + 1))
            
            if not pages_to_process:
                log_area.text(f"No pages left to process for {pdf_filename}.")
                save_state(i + 1, 1, wiki_title)
                continue

            # --- PARALLEL PER-PAGE PROCESSING (ThreadPoolExecutor, matching book_reproofreader) ---
            log_area.write(f"🚀 Starting parallel proofreading: {len(pages_to_process)} pages (up to 100 concurrent workers)...")
            ocr_telemetry_box = st.container(border=True)
            all_extracted_text, checkpoint_path = run_parallel_proofreading(
                pages_to_process=pages_to_process,
                local_path=local_path,
                pdf_filename=pdf_filename,
                ocr_strategy=ocr_strategy,
                wiki_title=wiki_title,
                container=ocr_telemetry_box,
                max_workers=100,
                retry_on_rate_limit=True,
            )

            # --- SEQUENTIAL MERGE ---
            log_area.text(f"🔄 Merging proofread pages and injecting wikitext for {pdf_filename}...")

            for page_num in pages_to_process:
                if stop_btn:
                    st.warning("Stopping requested... finishing current document.")
                    break

                final_text = all_extracted_text.get(page_num, "")
                is_last_page = (page_num == scope_end)
                correct_label = calculate_page_label(page_num, anchor_pdf_page)
                
                if final_text.strip() == "--BLANK--":
                    current_text = remove_tag_by_page_num(current_text, pdf_filename, page_num)
                    log_area.text(f"🗑️ Page {page_num} returned --BLANK--. Removed tag.")
                else:
                    current_text = find_and_fix_tag_by_page_num(current_text, pdf_filename, page_num, correct_label)

                    if not final_text:
                        log_area.text(f"⚠️ Page {page_num} was empty or failed. Skipping injection.")
                    else:
                        if is_last_page:
                            if "__NOTOC__" not in current_text:
                                final_text += "\n__NOTOC__"

                        final_wikitext, inject_error = inject_text_into_page(current_text, correct_label, final_text, pdf_filename)
                        
                        if inject_error:
                            log_small(f"&nbsp;&nbsp;&nbsp;&nbsp;❌ Injection Error ({correct_label}): {inject_error}", color="red")
                        else:
                            current_text = final_wikitext
                
                with open(wip_file_path, "w", encoding="utf-8") as f:
                    f.write(current_text)

                if is_last_page:
                    # Failsafe: if the last page was skipped or blank, make sure NOTOC is still added
                    if "__NOTOC__" not in current_text:
                        current_text += "\n__NOTOC__"

                    log_area.text(f"🧹 Running final seam cleanup...")
                    cleaned_text = cleanup_page_seams(current_text)
                    cleaned_text = re.sub(r'https?://(?:www\.)?youtu\.be/([a-zA-Z0-9_-]+)', r'https://www.youtube.com/watch?v=\1', cleaned_text)
                    
                    res = upload_to_bahaiworks(wiki_title, cleaned_text, f"Bot: Auto Proofread Full Range (Ended PDF {page_num})", session=session)
                    
                    if res.get('edit', {}).get('result') == 'Success':
                        save_state(i + 1, 1, wiki_title)
                    else:
                        log_small(f"&nbsp;&nbsp;&nbsp;&nbsp;❌ Upload API Error: {res}", color="red")
                        break
                    
                    if os.path.exists(wip_file_path):
                        os.remove(wip_file_path)
                    
                    if os.path.exists(checkpoint_path):
                        os.remove(checkpoint_path)

            if stop_btn:
                break 

            progress_bar.progress((i + 1 - start_idx) / (len(members) - start_idx))
            
            if run_mode.startswith("Test"):
                st.info("Test Mode: Stopping after 1 book.")
                break
                
        st.success(f"Sweep Complete!")

# ==============================================================================
# TAB 2: MANUAL TARGET (Integrated)
# ==============================================================================
with tab_manual:
    st.markdown("**Mode:** Proofread any range from a PDF and upload it to any Bahai.works page (URL or title; existing, header-only, or empty).")

    manual_title_raw = st.text_input(
        "Wiki Page Title or Full Bahai.works URL",
        placeholder="e.g. https://bahai.works/Bahá’í_World/Volume_4/Echoes_from_the_Spheres",
    )

    c_mode, c_range, c_start = st.columns([1.2, 1.3, 0.9])
    with c_mode:
        manual_range_mode = st.radio(
            "1. Range Type",
            ["PDF Pages (1-based)", "Book Pages (via {{page}} anchor)"],
            horizontal=True,
            index=0,
        )
    is_pdf_mode = manual_range_mode.startswith("PDF Pages")
    with c_range:
        manual_range = st.text_input(
            "2. PDF Page Range (1-based)" if is_pdf_mode else "2. Book Page Range ({{page|X}})",
            placeholder="e.g. 425-432" if is_pdf_mode else "e.g. 46-63, 70, 'frontmatter', or 'all'",
        )
    with c_start:
        manual_start_book_page = st.text_input(
            "3. Starting Book Page # (optional)",
            placeholder="e.g. 411",
            disabled=not is_pdf_mode,
            help="When using PDF Pages (e.g. 425-432), enter the printed book page of the first PDF page (e.g. 411) so tags are labeled {{page|411|...|page=425}}.",
        )

    manual_pdf_override = st.text_input(
        "Local PDF Override (filename or full path — optional if wiki page already has file=)",
        placeholder="e.g. BW_Volume4.pdf or /path/to/BW_Volume4.pdf",
    )

    mc1, mc2, mc3 = st.columns([1.3, 1.8, 0.9])
    with mc1:
        start_manual_btn = st.button("🎯 Process Range (Live)", key="manual_live_btn", type="primary", use_container_width=True)
    with mc2:
        manual_batch_btn = st.button(
            "📦 Submit Range to Gemini Batch API — 50% Off",
            key="manual_batch_btn",
            disabled=(ocr_strategy == "DocAI Only"),
            use_container_width=True,
        )
    with mc3:
        manual_stop_btn = st.button("🛑 Stop", key="manual_stop_btn", use_container_width=True)

    render_sweeper_batch_panel(key_prefix="manual")

    if manual_batch_btn and manual_title_raw and manual_range:
        session = requests.Session()
        try:
            with st.spinner("🔐 Authenticating with MediaWiki..."):
                get_csrf_token(session)
        except Exception as e:
            st.error(f"Authentication Failed: {e}")
            st.stop()

        manual_title, current_text, pdf_filename, local_path, pdf_targets, anchor_pdf_page, scope_end, is_all = _resolve_manual_target(
            manual_title_raw, manual_range, manual_pdf_override, manual_range_mode, manual_start_book_page, input_folder, session
        )
        wip_file_path = os.path.join(project_root, f"wip_manual_{manual_title.replace('/', '_')}.txt")
        with open(wip_file_path, "w", encoding="utf-8") as f:
            f.write(current_text)

        safe_pdf = os.path.basename(pdf_filename)
        m_prog = st.progress(0)
        m_status = st.empty()
        try:
            rec = submit_periodical_batch_run(
                prepared_issues=[{
                    "wiki_title": manual_title,
                    "book_title": manual_title.rsplit("/", 1)[0] if manual_title.endswith("/Text") else manual_title.split("/", 1)[0],
                    "pdf_filename": pdf_filename,
                    "pdf_path": local_path,
                    "page_count": len(pdf_targets),
                    "pages_to_process": pdf_targets,
                    "anchor_pdf_page": anchor_pdf_page,
                    "scope_end": scope_end,
                    "member_index": None,
                    "process_header_flag": is_all,
                    "edit_summary": f"Bot: Manual Batch Proofread Range ({manual_range})",
                    "wip_file_path": wip_file_path,
                    "temp_master_path": os.path.join(project_root, f"temp_{safe_pdf}_checkpoint.json"),
                    "uploaded": False,
                }],
                base_title=manual_title,
                shard_size=500,
                state_path=SWEEPER_BATCH_STATE_PATH,
                progress_callback=lambda msg, pct: (m_status.info(msg), m_prog.progress(min(1.0, max(0.0, pct)))),
            )
            st.success(f"🎉 Submitted Batch Run `{rec['run_id']}`: **{len(rec['shards'])}** shard(s), **{rec['submitted_pages']}** page(s)!")
            time.sleep(1.5)
            st.rerun()
        except Exception as e:
            st.error(f"❌ Batch submission failed: {e}")

    if start_manual_btn and manual_title_raw and manual_range:
        # 1. SETUP SHARED SESSION
        session = requests.Session()
        try:
            with st.spinner("🔐 Authenticating with MediaWiki..."):
                get_csrf_token(session)
                st.success("Authenticated successfully!")
        except Exception as e:
            st.error(f"Authentication Failed: {e}")
            st.stop()

        current_status_line = st.empty()
        manual_title, current_text, pdf_filename, local_path, pdf_targets, anchor_pdf_page, scope_end, is_all = _resolve_manual_target(
            manual_title_raw, manual_range, manual_pdf_override, manual_range_mode, manual_start_book_page, input_folder, session
        )
        log_small(f"&nbsp;&nbsp;&nbsp;&nbsp;📏 Processing {len(pdf_targets)} page(s) from <b>{pdf_filename}</b> (PDF {pdf_targets[0]}–{pdf_targets[-1]})", color="#444")

        progress_bar = st.progress(0)
        
        # --- PARALLEL PER-PAGE PROCESSING (ThreadPoolExecutor, matching book_reproofreader) ---
        st.write(f"🚀 Starting parallel proofreading: {len(pdf_targets)} pages (up to 100 concurrent workers)...")
        manual_ocr_box = st.container(border=True)
        all_extracted_text, checkpoint_path = run_parallel_proofreading(
            pages_to_process=pdf_targets,
            local_path=local_path,
            pdf_filename=pdf_filename,
            ocr_strategy=ocr_strategy,
            wiki_title=manual_title,
            container=manual_ocr_box,
            max_workers=100,
            retry_on_rate_limit=False,
        )

        # --- SEQUENTIAL MERGE ---
        st.write("🔄 Merging proofread pages and injecting/appending wikitext...")

        for idx, pdf_page in enumerate(pdf_targets):
            correct_label = calculate_page_label(pdf_page, anchor_pdf_page)
            current_status_line.text(f"Merging: Page {correct_label} (PDF {pdf_page})")
            final_text = all_extracted_text.get(pdf_page, "")

            current_text, inject_err = inject_or_append_page(current_text, pdf_filename, pdf_page, correct_label, final_text)
            if inject_err:
                log_small(f"&nbsp;&nbsp;&nbsp;&nbsp;❌ Injection Failed ({correct_label}): {inject_err}", color="red")
            elif final_text.strip() == "--BLANK--":
                log_small(f"&nbsp;&nbsp;&nbsp;&nbsp;🗑️ Page {correct_label} returned --BLANK--.", color="gray")
            elif not final_text:
                log_small(f"&nbsp;&nbsp;&nbsp;&nbsp;❌ Processing failed for Page {correct_label}", color="red")

            if pdf_page == scope_end and "__NOTOC__" not in current_text:
                current_text += "\n__NOTOC__"
                log_small(f"&nbsp;&nbsp;&nbsp;&nbsp;🧹 Appended __NOTOC__ (End of Document)", color="blue")

            progress_bar.progress((idx + 1) / len(pdf_targets))
            
        # FINAL UPLOAD
        st.write("🚀 Uploading completed manual range to Bahai.works...")
        cleaned_text = cleanup_page_seams(current_text)
        cleaned_text = re.sub(r'https?://(?:www\.)?youtu\.be/([a-zA-Z0-9_-]+)', r'https://www.youtube.com/watch?v=\1', cleaned_text)
        
        res = upload_to_bahaiworks(manual_title, cleaned_text, f"Bot: Manual Proofread Range ({manual_range})", session=session)
        
        if res.get('edit', {}).get('result') == 'Success':
            log_small(f"&nbsp;&nbsp;&nbsp;&nbsp;✅ Uploaded successfully.", color="green")
            if os.path.exists(checkpoint_path):
                os.remove(checkpoint_path)
        else:
            log_small(f"&nbsp;&nbsp;&nbsp;&nbsp;❌ Upload Failed: {res}", color="red")
                
        st.success("Manual Range Complete!")
