import os
import json
import re
import time
import io
import json_repair
from google import genai
from google.genai import types
from google.cloud import documentai
from google.api_core.client_options import ClientOptions
from google.oauth2 import service_account
import fitz
from PIL import Image
from dotenv import load_dotenv

load_dotenv()

# Your specific model
MODEL_NAME = 'gemini-3.8-flash'

BLOCK_NONE_SAFETY_SETTINGS = [
    types.SafetySetting(
        category=types.HarmCategory.HARM_CATEGORY_HARASSMENT,
        threshold=types.HarmBlockThreshold.BLOCK_NONE,
    ),
    types.SafetySetting(
        category=types.HarmCategory.HARM_CATEGORY_HATE_SPEECH,
        threshold=types.HarmBlockThreshold.BLOCK_NONE,
    ),
    types.SafetySetting(
        category=types.HarmCategory.HARM_CATEGORY_SEXUALLY_EXPLICIT,
        threshold=types.HarmBlockThreshold.BLOCK_NONE,
    ),
    types.SafetySetting(
        category=types.HarmCategory.HARM_CATEGORY_DANGEROUS_CONTENT,
        threshold=types.HarmBlockThreshold.BLOCK_NONE,
    ),
]


def get_gemini_client(api_version=None, timeout_ms=None):
    """Returns a configured google.genai.Client (with optional api_version / timeout_ms)."""
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise ValueError("GEMINI_API_KEY not found in environment variables.")
    http_opts = {}
    if api_version:
        http_opts["api_version"] = api_version
    if timeout_ms:
        http_opts["timeout"] = int(timeout_ms)
    if http_opts:
        return genai.Client(api_key=api_key, http_options=http_opts)
    return genai.Client(api_key=api_key)


def _is_recitation_block(response) -> bool:
    """Checks whether Gemini blocked the response due to copyright/recitation."""
    cands = getattr(response, "candidates", None) or []
    if not cands:
        return False
    reason = getattr(cands[0], "finish_reason", None)
    return reason == types.FinishReason.RECITATION or "RECITATION" in str(reason or "").upper()

def check_fatal_rate_limit(e):
    """Helper to detect 429 Rate Limit, Resource Exhausted, or Quota errors and raise them immediately."""
    error_msg = str(e).lower()
    if any(k in error_msg for k in ["429", "quota", "rate limit", "resource_exhausted", "resource exhausted", " fatal_"]):
        raise Exception(f"FATAL_RATE_LIMIT: {str(e)}")

def is_network_error(e):
    """Detects actual connection drops or 502/503 server outages (NOT 504 page timeouts)."""
    error_msg = str(e).lower()
    net_keywords = [
        "503", "500", "502",
        "unavailable", "connection", "reset by peer", "broken pipe",
        "transport", "socket", "eof", "dns", "name resolution"
    ]
    return any(k in error_msg for k in net_keywords)

def parse_range_string(range_str):
    pages = []
    if not range_str: return pages
    parts = range_str.split(',')
    for part in parts:
        part = part.strip()
        if '-' in part:
            try:
                start, end = map(int, part.split('-'))
                pages.extend(range(start, end + 1))
            except: pass
        elif part.isdigit():
            pages.append(int(part))
    return sorted(list(set(pages)))

def json_to_wikitext(toc_list):
    """
    Converts the structured JSON list into MediaWiki format.
    """
    wikitext = ""
    for item in toc_list:
        title = item.get("title", "").strip()
        level = item.get("level", 1) # Default to 1 if missing
        
        if not title: continue
            
        if level == 1:
            line = f": [[/{title}|{title}]]"
        else:
            line = f":: {title}"
            
        wikitext += line + "\n"
    return wikitext

def extract_metadata_from_pdf(pdf_path, page_range_str):
    print(f"--- Debug: Extracting Metadata for {page_range_str} ---")
    pages_to_process = parse_range_string(page_range_str)
    images = []
    
    try:
        with fitz.open(pdf_path) as doc:
            for p_num in pages_to_process:
                print(f"Debug: Converting page {p_num}...")
                page = doc[p_num - 1] # fitz uses 0-based indexing
                pix = page.get_pixmap(dpi=150)
                img = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
                images.append(img)
    except Exception as e:
        print(f"Debug: PDF Conversion Error: {e}")
        return {"error": f"PDF Conversion Error: {e}"}

    if not images: return {"error": "No images extracted"}

    client = get_gemini_client()
    
    prompt = """
    Analyze these images of a book's copyright/title pages. 
    Output a single JSON object with exactly two keys:
    
    1. "copyright_text": A string containing the full, verbatim text from these pages (clean OCR).
    2. "data": A flat JSON object with these keys (leave blank if not found):
        - TITLE, FULL_TITLE, AUTHOR, EDITOR, TRANSLATOR, COMPILER
        - PUBLISHER, COUNTRY, PUBYEAR, PAGES, ISBN10, ISBN13
    
    Output strictly valid JSON.
    """

    try:
        print("Debug: Sending Metadata request to Gemini...")
        response = client.models.generate_content(
            model=MODEL_NAME,
            contents=[prompt, *images],
            config=types.GenerateContentConfig(safety_settings=BLOCK_NONE_SAFETY_SETTINGS),
        )
        print("Debug: Metadata response received.")
        
        resp_text = response.text or ""
        match = re.search(r'\{.*\}', resp_text, re.DOTALL)
        if match:
            return json.loads(match.group(0))
        return {"error": "No JSON found in response", "raw": resp_text}
    except Exception as e:
        check_fatal_rate_limit(e)
        print(f"Debug: Metadata Error: {e}")
        return {"error": f"API Error: {e}"}

def extract_toc_from_pdf(pdf_path, page_range_str):
    print(f"--- Debug: Extracting TOC for {page_range_str} ---")
    pages_to_process = parse_range_string(page_range_str)
    images = []
    
    try:
        with fitz.open(pdf_path) as doc:
            for p_num in pages_to_process:
                print(f"Debug: Converting page {p_num}...")
                page = doc[p_num - 1]
                pix = page.get_pixmap(dpi=150)
                img = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
                images.append(img)
    except Exception as e:
        print(f"Debug: PDF Conversion Error: {e}")
        return {"toc_json": [], "toc_wikitext": "", "error": f"PDF Conversion Error: {e}"}

    client = get_gemini_client()
    
    prompt = """
    Analyze these images of a Table of Contents.
    Output a single JSON List of Objects (Array). 
    Do NOT output a dictionary, just the list [ ... ].
    
    Each object must have:
    - "title": The chapter title string.
    - "author": A list of strings (["Name"]) or [] if none.
    - "page_range": String (e.g., "5-10" or just "5"). Infer the end page if possible.
    - "level": Integer. 1 for main chapters, 2 for indented sub-topics/sections.
    
    IMPORTANT: Look closely at visual indentation. 
    - Bold, larger, or left-aligned text is usually Level 1.
    - Indented text or smaller text under a main header is Level 2.
    
    Output strictly valid JSON.
    """

    try:
        print("Debug: Sending TOC request to Gemini...")
        response = client.models.generate_content(
            model=MODEL_NAME,
            contents=[prompt, *images],
            config=types.GenerateContentConfig(safety_settings=BLOCK_NONE_SAFETY_SETTINGS),
        )
        print("Debug: TOC response received.")
        
        if response.prompt_feedback:
             print(f"Debug: Prompt Feedback: {response.prompt_feedback}")
        
        resp_text = response.text or ""
        match = re.search(r'\[.*\]', resp_text, re.DOTALL)
        
        if match:
            toc_list = json.loads(match.group(0))
            toc_wikitext = json_to_wikitext(toc_list)
            
            return {
                "toc_json": toc_list,
                "toc_wikitext": toc_wikitext
            }
        else:
            print(f"Debug: No JSON found. Raw text: {resp_text}")
            return {"toc_json": [], "toc_wikitext": "", "error": "No JSON List found", "raw": resp_text}
            
    except Exception as e:
        check_fatal_rate_limit(e)
        print(f"Debug: API Exception: {e}")
        return {"toc_json": [], "toc_wikitext": "", "error": str(e)}

def transcribe_with_document_ai(image):
    """
    Fallback function using Google Cloud Document AI (OCR).
    Used when Gemini refuses to process content due to copyright/recitation.
    """
    project_id = os.environ.get("GCP_PROJECT_ID")
    location = os.environ.get("GCP_LOCATION", "us")
    processor_id = os.environ.get("GCP_PROCESSOR_ID")

    if not all([project_id, location, processor_id]):
        return "DOCAI_ERROR: Missing GCP_PROJECT_ID, GCP_LOCATION, or GCP_PROCESSOR_ID in .env"

    try:
        # Load explicit credentials from service_account.json in the project root
        root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        cert_path = os.path.join(root_dir, "service_account.json")
        credentials = service_account.Credentials.from_service_account_file(cert_path)

        # You must set the api_endpoint if you use a location other than 'us'.
        opts = ClientOptions(api_endpoint=f"{location}-documentai.googleapis.com")
        
        # Pass the explicit credentials to the client
        client = documentai.DocumentProcessorServiceClient(
            client_options=opts,
            credentials=credentials
        )
        
        name = client.processor_path(project_id, location, processor_id)

        # Convert PIL Image to Bytes
        img_byte_arr = io.BytesIO()
        image.save(img_byte_arr, format='JPEG')
        content = img_byte_arr.getvalue()

        # Load Binary Data into Document AI RawDocument Object
        raw_document = documentai.RawDocument(content=content, mime_type="image/jpeg")

        # Configure the process request
        request = documentai.ProcessRequest(name=name, raw_document=raw_document)

        # Process the document with network retry
        max_net_retries = 4
        for attempt in range(max_net_retries):
            try:
                result = client.process_document(request=request, timeout=120)
                return result.document.text
            except Exception as e:
                check_fatal_rate_limit(e)
                if is_network_error(e):
                    if attempt < max_net_retries - 1:
                        time.sleep(15)
                        continue
                    raise Exception(f"FATAL_RATE_LIMIT: Network connection dead during DocAI: {e}")
                raise e

    except Exception as e:
        check_fatal_rate_limit(e)
        return f"DOCAI_ERROR: {str(e)}"

def _build_running_head_hint(book_title=None, chapter_title=None):
    examples = []
    if book_title:
        clean_book = re.sub(r'\s*\([^)]*\)\s*$', '', book_title).strip()
        examples.append(f'"{clean_book}"')
    if chapter_title:
        examples.append(f'"{chapter_title}"')
    if examples:
        joined = " or ".join(examples)
        return (
            f" (for example, {joined}, or unaccented/abbreviated variations of them, "
            f"as well as any other running headers/footers)"
        )
    return ""

def reformat_raw_text(raw_text, book_title=None, chapter_title=None):
    """
    Step 2 of Fallback: Use Gemini to format the raw OCR text.
    This bypasses the image-based copyright filter by processing text-to-text.
    """
    # Fast-fail: If DocAI returned nothing, it's a blank page. Save the API call.
    if not raw_text or not raw_text.strip():
        return "--BLANK--"

    client = get_gemini_client(timeout_ms=120_000)
    running_head_hint = _build_running_head_hint(book_title, chapter_title)
    
    prompt = f"""
    You are a strict MediaWiki formatting engine. 
    I will provide raw OCR text. Your job is to format it into valid MediaWiki wikitext for a Baha'i archive.
    
    RULES:
    1.  **Do NOT rewrite content.** Only format it.
    2.  **Remove** page headers, running heads{running_head_hint}, and page numbers. (However, if a chapter title appears as the actual main heading starting a new chapter/section rather than a top/bottom running head, keep it as a MediaWiki header.)
    3.  **ORTHOGRAPHY:** You MUST match the curly apostrophe (’) for Baha'i terms:
        - "Bahá’í", "Bahá’u’lláh", "‘Abdu’l-Bahá" (match case of original document)
    4.  **STRICT MEDIAWIKI FORMATTING (NO MARKDOWN):**
        - Format strictly for MediaWiki. HTML tags supported by MediaWiki (such as `<div>`, `<center>`, `<blockquote>`, `<br>`) are allowed when appropriate.
        - DARK MODE COMPATIBILITY: NEVER hardcode `background-color`, `background`, or `color` (such as `#f9f9f9`, `#fff`, `black`, etc.) in inline `style="..."` attributes on tables or divs, as this breaks dark mode. Only use layout/border styles (e.g. `border`, `padding`, `margin`, `text-align`), or `class="wikitable"`.
        - Use `== Header ==` for section headers (NEVER use Markdown `#` headers).
        - Use `'''bold'''` for bold and `''italic''` for italics (NEVER use Markdown asterisks `*` or `**`, or underscores `_`).
        - Do NOT wrap your output in Markdown code blocks (no ```mediawiki or ```).
    5.  Preserve paragraph breaks.
    6.  **BLANK PAGES:** If the text provided contains no meaningful content, or if after removing headers/page numbers there is no main content left, return ONLY the string: --BLANK--
    7.  **NO CONVERSATION:** Output ONLY the formatted wikitext or --BLANK--. Do not include any conversational filler like "Here is the text" or "I am ready".
    
    RAW TEXT START:
    """
    
    full_prompt = prompt + f"\n{raw_text}\nRAW TEXT END"
    max_net_retries = 4
    
    for attempt in range(max_net_retries):
        try:
            response = client.models.generate_content(
                model=MODEL_NAME,
                contents=full_prompt,
            )
            
            # Throw the clean error flag so batch_worker can trigger the DocAI fallback
            if response.prompt_feedback and response.prompt_feedback.block_reason:
                 return "FORMATTING_ERROR" 
                 
            text = (response.text or "").strip()
            text = re.sub(r'^[ \t]+', '', text, flags=re.MULTILINE)
            return text
            
        except Exception as e:
            check_fatal_rate_limit(e)
            if is_network_error(e):
                if attempt < max_net_retries - 1:
                    time.sleep(15)
                    continue
                raise Exception(f"FATAL_RATE_LIMIT: Network connection dead during reformat: {e}")
            return "FORMATTING_ERROR"

def proofread_page(image):
    """
    Strict archival transcription (Original Logic).
    """
    client = get_gemini_client(timeout_ms=120_000)
    prompt = """
    You are a strict archival transcription engine. 
    1. Transcribe the text from this page image character-for-character.
    2. Do NOT correct grammar or modernization spelling.
    3. If the text has an OBVIOUS typo (e.g. "sentance"), transcribe it as: {{sic|sentance|sentence}}
    4. Preserve paragraph breaks.
    5. Return ONLY the text. No markdown formatting blocks (```), no conversational filler.
    """
    try:
        response = client.models.generate_content(
            model=MODEL_NAME,
            contents=[prompt, image],
        )
        text = (response.text or "").strip()
        text = re.sub(r'^[ \t]+', '', text, flags=re.MULTILINE)
        return text
    except Exception as e:
        check_fatal_rate_limit(e)
        return f"Error: {e}"

def build_proofread_formatting_prompt(book_title=None, chapter_title=None):
    """Builds the exact prompt used for MediaWiki-formatted page transcription (shared by live & Batch API)."""
    running_head_hint = _build_running_head_hint(book_title, chapter_title)
    return f"""
    You are an expert transcriber and editor for a MediaWiki archive.
    
    Your task:
    1.  **CHECK FOR CONTENT:** If the page is blank, illegible, contains only faint bleed-through, or is just a blank lined page, return ONLY the string: --BLANK--
    2.  Extract the **MAIN CONTENT** of this page.
    3.  From the second page on, **EXCLUDE** all page headers, running heads{running_head_hint}, and page numbers. (Do not remove an actual chapter/section heading if a new chapter is beginning on this page.)
    4.  **ORTHOGRAPHY:** You MUST match the curly apostrophe (’) if used in the document, eg:
        -   Write "Bahá’í" (Not Bahá'í)
        -   Write "Bahá’u’lláh" (Not Bahá'u'lláh)
        -   Write "‘Abdu’l-Bahá" (Not 'Abdu'l-Bahá)
    5.  **STRICT MEDIAWIKI FORMATTING (NO MARKDOWN):**
        -   Output MUST be valid MediaWiki syntax, NOT Markdown.
        -   NEVER use Markdown syntax: do NOT use `**bold**` or `*italic*`, do NOT use `#` for headers, and do NOT wrap the output in ``` code fences.
        -   If you see a **Header** (that is part of the text, not a running head), use `== Header ==`.
        -   If you see a **Table**, use `{{| class="wikitable" ... |}}`.
        -   DARK MODE COMPATIBILITY: NEVER hardcode `background-color`, `background`, or `color` (such as `#f9f9f9`, `#fff`, `black`, etc.) in inline `style="..."` attributes on tables or divs, as this breaks dark mode. Only use layout/border styles (e.g. `border`, `padding`, `margin`, `text-align`).
        -   If you see **Bold** or *Italic*, use MediaWiki apostrophes: `'''bold'''` and `''italic''`.
        -   Standard HTML tags supported by MediaWiki (such as `<div>`, `<center>`, `<blockquote>`, `<br>`) are allowed where appropriate for layout/alignment, but `<poem>` tags are not supported.
        -   If the text has an OBVIOUS typo (e.g. "sentance"), transcribe it as: {{{{sic|sentance|sentence}}}}
    6.  Paragraph breaks require an extra return.
    7.  Output ONLY the clean wikitext with no conversational filler.
    """


def proofread_with_formatting(image, book_title=None, chapter_title=None):
    """
    Transcription WITH MediaWiki formatting.
    - Enforces specific Baha'i orthography (curly apostrophes).
    - Removes page headers/footers/page numbers.
    - Includes RETRY logic for Copyright/Recitation errors.
    """
    client = get_gemini_client(timeout_ms=120_000)
    # Prompt updated to emphasize "Text Extraction" to potentially bypass recitation triggers
    prompt = build_proofread_formatting_prompt(book_title=book_title, chapter_title=chapter_title)
    
    max_retries = 4
    
    for attempt in range(max_retries):
        try:
            # Generate content
            response = client.models.generate_content(
                model=MODEL_NAME,
                contents=[prompt, image],
            )
            
            # Check for Recitation/Copyright block (finish_reason RECITATION)
            # We check this BEFORE accessing .text to avoid the crash
            if _is_recitation_block(response):
                print(f"Blocked by Copyright/Recitation filters.")
                return "GEMINI_ERROR: Recitation/Copyright Block"

            # If we get here, it should be safe to access .text
            text = (response.text or "").strip()
            
            # Remove leading whitespace from every line.
            text = re.sub(r'^[ \t]+', '', text, flags=re.MULTILINE)
            
            return text

        except Exception as e:
            check_fatal_rate_limit(e)
            print(f"Attempt {attempt + 1} Error: {str(e)}")
            if is_network_error(e):
                if attempt < max_retries - 1:
                    time.sleep(15)
                    continue
                raise Exception(f"FATAL_RATE_LIMIT: Network connection dead during Gemini OCR: {e}")
            return f"GEMINI_ERROR: {str(e)}"

def get_chapter_split_indices(page_text, target_chapter, unmapped_chapters, custom_instruction):
    """
    Chunks page text into paragraphs and asks Gemini to identify the starting index for specific chapters.
    """
    client = get_gemini_client()
    
    # Chunk the page text by natural paragraph breaks
    blocks = [b.strip() for b in re.split(r'\n{2,}', page_text) if b.strip()]
    blocks_dict = {str(i): block for i, block in enumerate(blocks)}
    blocks_json = json.dumps(blocks_dict, indent=2)
    
    chapters_to_find = [target_chapter] + unmapped_chapters
    
    prompt = f"""
    You are a text processing assistant. I have a single page of text that has been chunked into numbered blocks.
    
    Context: {custom_instruction}
    
    Your task is to identify which block index marks the START of the following chapters/sections:
    {json.dumps(chapters_to_find)}
    
    Here are the text blocks:
    {blocks_json}
    
    Return ONLY a valid JSON object where the keys are the chapter names found, and the values are the integer block index where that chapter starts. 
    If a chapter is not found on this page, do not include it in the JSON.
    Do not output any markdown formatting or backticks, just the raw JSON.
    Example: {{"{target_chapter}": 4, "Another Chapter": 7}}
    """
    
    try:
        response = client.models.generate_content(model=MODEL_NAME, contents=prompt)
        result = json_repair.loads(response.text or "")
        return result, blocks
    except Exception as e:
        check_fatal_rate_limit(e)
        print(f"LLM split identification failed: {e}")
        return {}, blocks

def apply_chunked_split(page_text, target_chapter, unmapped_chapters, custom_instruction):
    """
    Divides a single page of text into multiple chapter chunks based on LLM-identified indices.
    Tolerates lazy LLM responses that drop prefixes.
    """
    indices, blocks = get_chapter_split_indices(page_text, target_chapter, unmapped_chapters, custom_instruction)
    
    if not indices:
        return {"_previous_": page_text} # Fallback if LLM fails
        
    requested_chapters = [target_chapter] + unmapped_chapters
    valid_splits = {}
    
    # Fuzzy match LLM output back to the full requested chapter name
    for k, v in indices.items():
        if not str(v).isdigit(): continue
        
        if k in requested_chapters:
            valid_splits[k] = int(v)
            continue
            
        for req in requested_chapters:
            if k in req or req.endswith(k):
                valid_splits[req] = int(v)
                break
                
    if not valid_splits:
        return {"_previous_": page_text}
        
    sorted_splits = sorted(valid_splits.items(), key=lambda x: x[1])
    results = {}
    
    first_split_idx = sorted_splits[0][1]
    results["_previous_"] = "\n\n".join(blocks[:first_split_idx])
    
    for i, (chap_name, start_idx) in enumerate(sorted_splits):
        end_idx = sorted_splits[i+1][1] if i + 1 < len(sorted_splits) else len(blocks)
        results[chap_name] = "\n\n".join(blocks[start_idx:end_idx])
        
    return results

def extract_image_caption_and_filename(image, default_name="fallback_image.png", is_full_page_doc=False):
    """
    Sends a page image to Gemini to extract captions and propose filenames for all images on the page.
    """
    client = get_gemini_client()
    
    if is_full_page_doc:
        prompt = """
        Analyze this scanned document page. 
        1. Treat the ENTIRE PAGE as a single image/document (e.g., an article of incorporation, certificate, or letter). Do not look for a separate illustration.
        2. Extract any descriptive caption, heading, or label that identifies this document (often found at the very bottom). Preserve the exact original casing. If there is no clear caption, return an empty string.
        3. Propose a short, descriptive filename for this document based on its text/type (must end in .png). Omit apostrophes entirely and use underscores instead of spaces.
        
        Return ONLY a valid JSON array of objects, containing exactly ONE object in this format:
        [
            {
                "caption": "Extracted caption text here",
                "filename": "Proposed_filename.png"
            }
        ]
        """
        prompt_retry = """
        Analyze this scanned document page. Treat the ENTIRE PAGE as a single image/document.
        For the caption field, output EXACTLY this string: "[CAPTION TOO LONG - INSERT MANUALLY]"
        Propose a short, descriptive filename for this document based on its text/type (must end in .png). Omit apostrophes entirely and use underscores instead of spaces.
        
        Return ONLY a valid JSON array of objects, containing exactly ONE object in this format:
        [
            {
                "caption": "[CAPTION TOO LONG - INSERT MANUALLY]",
                "filename": "Proposed_filename.png"
            }
        ]
        """
        # For document mode, retry and fallback are the same (no text extraction)
        prompt_fallback = prompt_retry 
    else:
        prompt = """
        Analyze this book page. 
        1. Identify all distinct images/illustrations on the page.
        2. Extract the text of the image caption for each image. Preserve the exact original casing, including capitalized proper nouns (people, places, etc.). If there is no caption, return an empty string.
        3. Propose a short, descriptive filename for each image based on its contents or caption (must end in .png). Omit apostrophes entirely (e.g., "Baha'i" should become "Bahai"). Use underscores instead of spaces. If the caption includes a year include it in the filename.
        
        Return ONLY a valid JSON array of objects, one for each image, in this format:
        [
            {
                "caption": "Extracted caption text here",
                "filename": "Proposed_filename.png"
            }
        ]
        If there are no images, return an empty array [].
        """
        prompt_retry = """
        Analyze this book page. 
        1. Identify all distinct images/illustrations on the page.
        2. Extract the text of the image caption for each image.
           ⚠️ CRITICAL RULE: If a caption is unusually long (e.g., over 40 words) or looks like a large block of text, DO NOT transcribe it. Instead, for THAT specific image, output EXACTLY: "[CAPTION TOO LONG - INSERT MANUALLY]". 
           For all other images with normal, short captions, extract them normally.
        3. Propose a short, descriptive filename for each image (must end in .png). Omit apostrophes entirely and use underscores instead of spaces. Include a year if visible.
        
        Return ONLY a valid JSON array of objects, one for each image, in this format:
        [
            {
                "caption": "Extracted text OR [CAPTION TOO LONG - INSERT MANUALLY]",
                "filename": "Proposed_filename.png"
            }
        ]
        If there are no images, return an empty array [].
        """
        prompt_fallback = """
        Analyze this book page. 
        1. Identify all distinct images/illustrations on the page.
        2. DO NOT EXTRACT ANY CAPTIONS. For the caption field of EVERY image, output EXACTLY this string: "[CAPTION TOO LONG - INSERT MANUALLY]"
        3. Propose a short, descriptive filename for each image based on its visual contents (must end in .png). Omit apostrophes entirely and use underscores instead of spaces. Include a year if visible.
        
        Return ONLY a valid JSON array of objects, one for each image, in this format:
        [
            {
                "caption": "[CAPTION TOO LONG - INSERT MANUALLY]",
                "filename": "Proposed_filename.png"
            }
        ]
        If there are no images, return an empty array [].
        """
    
    safety_cfg = types.GenerateContentConfig(safety_settings=BLOCK_NONE_SAFETY_SETTINGS)

    def clean_filename(fname, default_idx):
        if not fname: 
            fname = f"image_{default_idx}"
            
        # Strip apostrophes and replace spaces
        fname = fname.replace("'", "").replace("’", "").replace(" ", "_")
        
        # Clean up Gemini's "Bahai_i" or "Baha_i" habit if it still slipped through
        fname = re.sub(r'(?i)baha_i|bahai_i', 'Bahai', fname)
        
        # Fix overlapping "i" typo (e.g., Bahainternational -> Bahai_international)
        # Ignores "Bahais" using the negative lookahead
        fname = re.sub(r'(?i)(bahai)(?!s(?:[^a-z]|$))([a-z]+)', r'\1_i\2', fname)
        
        if not fname.endswith(".png"): 
            fname += ".png"
            
        return fname

    try:
        response = client.models.generate_content(model=MODEL_NAME, contents=[prompt, image], config=safety_cfg)
        
        # 1st Check for Recitation/Copyright block (finish_reason RECITATION)
        if _is_recitation_block(response):
            print("Debug: Caught recitation block. Retrying with selective short caption prompt...")
            response = client.models.generate_content(model=MODEL_NAME, contents=[prompt_retry, image], config=safety_cfg)
            
            # 2nd Check for Recitation/Copyright block
            if _is_recitation_block(response):
                print("Debug: Caught recitation block AGAIN. Retrying with strict no-caption fallback...")
                response = client.models.generate_content(model=MODEL_NAME, contents=[prompt_fallback, image], config=safety_cfg)
        
        resp_text = response.text or ""
        # Try to match an array first
        match_array = re.search(r'\[.*\]', resp_text, re.DOTALL)
        if match_array:
            data = json.loads(match_array.group(0))
            for i, item in enumerate(data):
                item["filename"] = clean_filename(item.get("filename", ""), i)
            return data
            
        # Fallback if it returns a single object by mistake
        match_obj = re.search(r'\{.*\}', resp_text, re.DOTALL)
        if match_obj:
            data = json.loads(match_obj.group(0))
            data["filename"] = clean_filename(data.get("filename", ""), 0)
            return [data]
            
        return [{"caption": "", "filename": default_name}]
    except Exception as e:
        check_fatal_rate_limit(e)
        print(f"Debug: Caption extraction error: {e}")
        return [{"caption": "", "filename": default_name}]

def format_file_description(wikitext, target_category):
    """
    Splits the wikitext into unstructured (caption/source) and structured (metadata/categories).
    Uses Gemini for the unstructured part, and Python regex for the structured part.
    """
    is_bwns = "BWNS" in target_category.upper()
    
    # 1. Split the wikitext
    # We look for the start of the metadata block: Bn-excerpt, Baha'i World News Service, Categories, or ImageNotes
    match = re.search(r'\{\{Bn-excerpt\}\}|\{\{Baha\'i World News Service\}\}|\[\[Category:|\{\{ImageNote\|', wikitext, re.IGNORECASE)
    
    if match:
        split_idx = match.start()
        top_part = wikitext[:split_idx].strip()
        bottom_part = wikitext[split_idx:].strip()
    else:
        # If none of the metadata triggers exist, the whole thing goes to Gemini 
        # (e.g. just a caption and {{bns|...}})
        top_part = wikitext.strip()
        bottom_part = ""

    # 1.5 Pre-process top_part with Python to remove headers and bold titles
    if top_part:
        # Split into lines safely handling Windows (\r\n) or Linux (\n) line endings
        lines = [line.strip() for line in top_part.splitlines() if line.strip()]
        
        # Remove standard MediaWiki headers
        lines = [line for line in lines if not re.match(r"^==\s*(Summary|File info)\s*==$", line, re.IGNORECASE)]
        
        # If we have multiple lines left, and the first one is entirely wrapped in bold quotes, remove it.
        # (Matches '''Title''' and handles typos like '''Title'''')
        if len(lines) > 1 and re.match(r"^'''[^'].*?'''+$", lines[0]):
            lines.pop(0)
            
        top_part = "\n\n".join(lines)

    # 2. Python Cleanup for Bottom Part
    if bottom_part:
        # Clean target category (handle potential spacing variations)
        target_cat_name = target_category.replace("Category:", "").strip()
        target_cat_pattern = r'\[\[Category:\s*' + re.escape(target_cat_name) + r'\s*\]\]\r?\n?'
        bottom_part = re.sub(target_cat_pattern, '', bottom_part, flags=re.IGNORECASE)
        
        # If this is a BWNS file, remove ALL BWNS categories from the bottom part
        if is_bwns:
            bottom_part = re.sub(r'\[\[Category:\s*BWNS\s*\d+\s*\]\]\r?\n?', '', bottom_part, flags=re.IGNORECASE)
        
        # Clean image file type categories
        image_cats_pattern = r'\[\[Category:\s*(PNG|JPG|JPEG|GIF|TIF|TIFF|WEBP)\s*files\s*\]\]\r?\n?'
        bottom_part = re.sub(image_cats_pattern, '', bottom_part, flags=re.IGNORECASE)
        
        # Remove existing license templates (we will explicitly add it back in the reassembly)
        bottom_part = re.sub(r'\{\{Bn-excerpt\}\}\r?\n?', '', bottom_part, flags=re.IGNORECASE)
        bottom_part = re.sub(r'\{\{Baha\'i World News Service\}\}\r?\n?', '', bottom_part, flags=re.IGNORECASE)

        # Remove any errant headers (e.g., == Licensing ==, == License ==)
        bottom_part = re.sub(r'^==\s*.*?\s*==[ \t]*\r?\n?', '', bottom_part, flags=re.MULTILINE)
        
        # Clean up multiple blank lines left behind by the removals
        bottom_part = re.sub(r'\n{3,}', '\n\n', bottom_part).strip()

    # 3. Gemini Processing for Top Part
    client = get_gemini_client()
    prompt = f"""
    You are an assistant helping format MediaWiki image description pages.
    
    I will provide the top half of a file page (containing the caption and source).
    You must output ONLY the new, corrected wikitext for the File info block. Do not include markdown formatting blocks (```).
    
    INSTRUCTIONS:
    1. Output exactly this structure:
    == File info ==
    {{{{cs
    | caption = 
    | source = 
    }}}}
    
    2. Extract the caption and put it in the `caption =` field.
       - Remove any surrounding quotation marks.
       - Remove "== Summary ==" if it exists in the original text.
       - DO NOT include "See also:" texts or URLs in the caption.
       
    3. Extract the source and put it in the `source =` field.
       - If the source is in a format like "From BN [number] p [number]", wrap it in the template: {{{{bns|[number]|[number]}}}}.
       - If it already uses a template like {{{{bns|...}}}}, preserve it inside the source field.
       - If it already uses a template like {{{{bwns|...}}}}, change it to {{{{bwn|...}}}} and preserve it inside the source field.
       - If you see a URL like "https://news.bahai.org/story/[number]/...", convert it to {{{{bwn|[number]}}}} and place it in the source field.
       - If there are multiple sources (e.g., multiple {{{{bwn|...}}}} templates), separate them with <br>.

    ORIGINAL TEXT:
    {top_part}
    """

    try:
        # Failsafe if top part is somehow totally empty
        if not top_part:
            gemini_text = "== File info ==\n{{cs\n| caption = \n| source = \n}}"
        else:
            response = client.models.generate_content(
                model=MODEL_NAME,
                contents=prompt,
                config=types.GenerateContentConfig(safety_settings=BLOCK_NONE_SAFETY_SETTINGS),
            )
            gemini_text = (response.text or "").strip()
            # Strip markdown blocks if Gemini disobeys
            gemini_text = re.sub(r'^```(?:mediawiki|wikitext)?\n|\n```$', '', gemini_text, flags=re.MULTILINE).strip()

        # Enforce bwn template instead of bwns if applicable (safety net)
        if is_bwns:
            gemini_text = re.sub(r'\{\{bwns\|', '{{bwn|', gemini_text, flags=re.IGNORECASE)

        # 4. Reassembly
        license_template = "{{Baha'i World News Service}}" if is_bwns else "{{Bn-excerpt}}"
        final_text = f"{gemini_text}\n\n== File license ==\n{license_template}"
        
        if bottom_part:
            final_text += f"\n\n{bottom_part}"
            
        return final_text
        
    except Exception as e:
        check_fatal_rate_limit(e)
        return f"GEMINI_ERROR: {str(e)}"

def suggest_blind_categories(caption, context=""):
    """
    Step 1: Asks Gemini to extract specific entities from the caption + context.
    """
    client = get_gemini_client()
    prompt = f"""
    Context (Source Publication/Category): {context}
    Image Caption: "{caption}"
    
    Based on the caption and the context, extract the most important specific entities that would make good Wikipedia-style categories.
    
    RULES:
    1. Extract specific people, specific organizations (e.g., "National Spiritual Assembly of the United States" instead of just "National Spiritual Assembly" if context implies it), specific locations, and specific events.
    2. DO NOT extract generic nouns (e.g., "Teachers", "Swimming", "California", "Men", "Meetings").
    3. Do not use the "Category:" prefix.
    
    Return ONLY a valid JSON array of strings. 
    Example: ["Bosch Bahá'í School", "Five Year Plan (1974–1979)", "Kazem Kazemzadeh"]
    """
    try:
        response = client.models.generate_content(model=MODEL_NAME, contents=prompt)
        match = re.search(r'\[.*\]', response.text or "", re.DOTALL)
        if match:
            return json.loads(match.group(0))
        return []
    except Exception as e:
        check_fatal_rate_limit(e)
        return []

def filter_fuzzy_categories(caption, candidates, context=""):
    """
    Step 3: Asks Gemini to pick the valid categories from the fuzzy matches.
    """
    client = get_gemini_client()
    candidates_json = json.dumps(candidates, indent=2)
    
    prompt = f"""
    Context (Source Publication/Category): {context}
    Image Caption: "{caption}"
    
    Candidate Categories:
    {candidates_json}
    
    Which of these candidate categories accurately and specifically describe the image? 
    
    RULES:
    1. EXACT MATCHES ONLY: Do not select a specific entity (like a school, person, or city) from the candidates unless that specific entity is explicitly named in the caption or strongly implied by the context. 
    2. NO REDUNDANCY: Do not select parent categories if a more specific child category is selected. (e.g., If you select 'Austin, Texas', do NOT also select 'Texas'. Pick ONLY the single most specific category for a given concept).
    3. NO BROAD CATEGORIES: Reject overly broad categories (e.g., "Teachers", "Swimming", "California", "National Spiritual Assembly" without a country) unless the image is exclusively about that broad concept.
    4. STRICT PERSON MATCHING: If a candidate category is a specific person's name, you MUST NOT select it unless both their first and last name match the person described in the caption. (e.g., Do not select "Susan Maneck" if the caption mentions "Susan Bailey").
    
    Return ONLY a valid JSON array of strings containing your selections. If none apply, return [].
    """
    try:
        response = client.models.generate_content(model=MODEL_NAME, contents=prompt)
        match = re.search(r'\[.*\]', response.text or "", re.DOTALL)
        if match:
            return json.loads(match.group(0))
        return []
    except Exception as e:
        check_fatal_rate_limit(e)
        return []

def map_faces_to_caption(image_with_boxes, caption_text):
    """
    Takes an image with numbered bounding boxes drawn on it, and the caption text.
    Asks Gemini to extract names and map them to the box IDs.
    """
    client = get_gemini_client()
    
    prompt = f"""
    Analyze this image which has numbered bounding boxes drawn on it, and the following caption:
    "{caption_text}"
    
    1. Extract the names of the individuals mentioned in the caption.
    2. Match each name to the corresponding numbered box in the image.
    
    Return ONLY a valid JSON array of objects in this exact format:
    [
        {{"name": "Person Name", "box_id": 1}},
        {{"name": "Another Person", "box_id": 2}}
    ]
    If a name is mentioned but you cannot confidently find their face/box, set "box_id" to null.
    If no names are found, return an empty array [].
    """

    try:
        response = client.models.generate_content(
            model=MODEL_NAME,
            contents=[prompt, image_with_boxes],
            config=types.GenerateContentConfig(safety_settings=BLOCK_NONE_SAFETY_SETTINGS),
        )
        match = re.search(r'\[.*\]', response.text or "", re.DOTALL)
        if match:
            return json.loads(match.group(0))
        return []
    except Exception as e:
        check_fatal_rate_limit(e)
        print(f"Debug: Face mapping error: {e}")
        return []
