import json
import os
import re
import unicodedata
import fitz  # PyMuPDF


def normalize_filename(name):
    """Normalizes spaces/underscores, strips accents/punctuation, and lowercases for fuzzy matching."""
    base, ext = os.path.splitext(name)
    nfkd = unicodedata.normalize('NFKD', base)
    ascii_str = "".join([c for c in nfkd if not unicodedata.combining(c)])
    # Strip commas, colons, apostrophes, and other punctuation
    ascii_str = re.sub(r"[,:;.'’‘`!?\-\(\)\[\]]", "", ascii_str)
    clean_base = re.sub(r"[\s_]+", "_", ascii_str.lower()).strip("_")
    return clean_base + ext.lower()


def find_all_local_pdfs(filename, root_folder):
    """Scans root_folder and returns all matching local PDF paths in deterministic sorted order."""
    if not filename or not root_folder or not os.path.exists(root_folder):
        return []
    target_lower = filename.lower()
    target_norm = normalize_filename(filename)
    matches = []
    for dirpath, _, filenames in os.walk(root_folder):
        for f in filenames:
            if f.lower() == target_lower or normalize_filename(f) == target_norm:
                matches.append(os.path.join(dirpath, f))
    matches.sort()
    return matches


def find_local_pdf(filename, root_folder):
    """Returns the matching PDF path ONLY when there is a single unambiguous match."""
    matches = find_all_local_pdfs(filename, root_folder)
    if len(matches) == 1:
        return matches[0]
    return None


def resolve_pdf_candidates(state, root_folder):
    """
    Returns (resolved_path, candidates).
    - If state['custom_pdf_path'] is an existing file, returns it as resolved_path.
    - Otherwise, if exactly one candidate matches in root_folder, returns it as resolved_path.
    - If 0 or 2+ candidates match, resolved_path is None so the caller can prompt the user without guessing.
    """
    master_pdf = state.get("master_pdf")
    candidates = find_all_local_pdfs(master_pdf, root_folder) if master_pdf else []

    custom_path = state.get("custom_pdf_path")
    if custom_path and os.path.isfile(custom_path):
        return custom_path, candidates

    if len(candidates) == 1:
        return candidates[0], candidates

    return None, candidates


def get_pdf_page_count(pdf_path):
    """Returns the number of pages in a PDF file, or None if it cannot be opened."""
    if not pdf_path or not os.path.isfile(pdf_path):
        return None
    try:
        with fitz.open(pdf_path) as doc:
            return len(doc)
    except Exception:
        return None


def format_pdf_candidate_label(pdf_path):
    """Formats a human-readable candidate label with page count and file size."""
    parts = []
    page_count = get_pdf_page_count(pdf_path)
    if page_count is not None:
        parts.append(f"{page_count} pages")
    try:
        size_mb = os.path.getsize(pdf_path) / (1024 * 1024)
        parts.append(f"{size_mb:.1f} MB")
    except OSError:
        pass
    meta = f" ({', '.join(parts)})" if parts else ""
    return f"{pdf_path}{meta}"


def inspect_master_json(master_json_path, required_pages=None):
    """
    Inspects a Master JSON file and reports how many required pages have non-empty OCR text.
    Prevents empty `{}` or stale Master JSON files from being treated as valid.
    """
    required = [int(p) for p in (required_pages or [])]
    result = {
        "exists": False,
        "valid_json": False,
        "total_keys": 0,
        "populated_keys": 0,
        "matched_pages": 0,
        "missing_pages": list(required),
        "is_ready": False,
    }
    if not master_json_path or not os.path.isfile(master_json_path):
        return result

    result["exists"] = True
    try:
        with open(master_json_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return result

    if not isinstance(data, dict):
        return result

    result["valid_json"] = True
    result["total_keys"] = len(data)
    populated = {str(k): v for k, v in data.items() if isinstance(v, str) and v.strip()}
    result["populated_keys"] = len(populated)

    if required:
        matched = [p for p in required if str(p) in populated]
        missing = [p for p in required if str(p) not in populated]
        result["matched_pages"] = len(matched)
        result["missing_pages"] = missing
        result["is_ready"] = len(matched) > 0
    else:
        result["is_ready"] = len(populated) > 0

    return result
