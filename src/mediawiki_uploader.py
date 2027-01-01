import os
import re
import time
import requests
import threading
from urllib.parse import quote
from requests.adapters import HTTPAdapter
from dotenv import load_dotenv

# Load environment variables
load_dotenv()

API_URL = 'https://bahai.works/api.php'
MEDIA_API_URL = 'https://bahai.media/api.php'
WIKI_API_URLS = {
    'bahaiworks': API_URL,
    'bahaimedia': MEDIA_API_URL,
}
WIKI_PUBLIC_BASE_URLS = {
    'bahaiworks': 'https://bahai.works',
    'bahaimedia': 'https://bahai.media',
}
WORKS_USER = os.getenv("WORKS_WIKI_USERNAME")
WORKS_PASS = os.getenv("WORKS_WIKI_PASSWORD")
MEDIA_USER = os.getenv("MEDIA_WIKI_USERNAME")
MEDIA_PASS = os.getenv("MEDIA_WIKI_PASSWORD")

_auth_lock = threading.Lock()

def get_csrf_token(session, api_url=API_URL, force_refresh=False):
    """
    Authenticates with MediaWiki and retrieves a CSRF token.
    Caches the token on the session object to avoid redundant network round-trips.
    """
    with _auth_lock:
        # Ensure the session connection pool can handle parallel threads cleanly
        if not getattr(session, "_pool_expanded", False):
            adapter = HTTPAdapter(pool_connections=20, pool_maxsize=20)
            session.mount("https://", adapter)
            session.mount("http://", adapter)
            session._pool_expanded = True

        if not hasattr(session, "_cached_csrf_tokens"):
            session._cached_csrf_tokens = {}

        if not force_refresh and api_url in session._cached_csrf_tokens:
            return session._cached_csrf_tokens[api_url]

        # Dynamically select the correct credentials based on the target API
        if "bahai.media" in api_url:
            user = MEDIA_USER
            pwd = MEDIA_PASS
        else:
            user = WORKS_USER
            pwd = WORKS_PASS

        if not user or not pwd:
            raise ValueError(f"Missing credentials for {api_url} in .env")

        # 1. Check if we already have a valid logged-in token
        csrf_token_response = session.get(api_url, params={
            'action': 'query',
            'meta': 'tokens',
            'format': 'json'
        })
        csrf_token = csrf_token_response.json()['query']['tokens']['csrftoken']
        
        # MediaWiki returns '+\\' for anonymous users. If it's anything else, we are logged in!
        if csrf_token != '+\\':
            session._cached_csrf_tokens[api_url] = csrf_token
            return csrf_token

        # 2. Not logged in. Get Login Token
        login_token_response = session.get(api_url, params={
            'action': 'query',
            'meta': 'tokens',
            'type': 'login',
            'format': 'json'
        })
        login_token = login_token_response.json()['query']['tokens']['logintoken']

        # 3. Perform Login
        login_response = session.post(api_url, data={
            'action': 'login',
            'lgname': user,
            'lgpassword': pwd,
            'lgtoken': login_token,
            'format': 'json'
        })
        
        login_data = login_response.json()
        if login_data.get('login', {}).get('result') != "Success":
            raise PermissionError(f"Login failed: {login_data}")

        # 4. Fetch the real CSRF token now that we are logged in
        csrf_token_response = session.get(api_url, params={
            'action': 'query',
            'meta': 'tokens',
            'format': 'json'
        })
        csrf_token = csrf_token_response.json()['query']['tokens']['csrftoken']
        session._cached_csrf_tokens[api_url] = csrf_token
        return csrf_token

def page_exists(session, title):
    """
    Checks if a page exists on the wiki.
    """
    params = {
        'action': 'query',
        'titles': title,
        'format': 'json'
    }
    response = session.get(API_URL, params=params)
    data = response.json()
    
    # MediaWiki returns a negative pageid (e.g., "-1") if the page is missing
    pages = data.get('query', {}).get('pages', {})
    for page_id in pages:
        if int(page_id) < 0:
            return False
    return True

def fetch_wikitext(title, session=None, api_url=API_URL):
    """
    Fetches the absolute latest revision.
    Args:
        title (str): Page title
        session (requests.Session, optional): Authenticated session. 
         If None, uses anonymous requests.
    """
    try:
        headers = {"User-Agent": "BahaiWorksBot/1.0"}
        params = {
            "action": "query",
            "prop": "revisions",
            "titles": title,
            "rvprop": "content",
            "format": "json",
            "rvslots": "main"
        }
        
        # Use provided session (authenticated) or fallback to generic requests
        requester = session if session else requests
        response = requester.get(api_url, params=params, headers=headers, timeout=10)
        data = response.json()
        
        pages = data.get('query', {}).get('pages', {})
        for pid in pages:
            if pid == "-1":
                # Special handling for restricted pages if we are anonymous
                if "badrevids" in data.get("query", {}):
                     return None, f"Page '{title}' exists but content is hidden (Auth required)."
                return None, f"Page '{title}' does not exist (ID -1)."
            
            # Check if content is actually returned (it won't be if restricted and anonymous)
            try:
                return pages[pid]['revisions'][0]['slots']['main']['*'], None
            except KeyError:
                return None, f"Content hidden or permission denied for '{title}'"
            
    except Exception as e:
        return None, str(e)
    
    return None, "Unknown Error"

def fetch_wikitext_batch(titles, session=None, api_url=API_URL):
    """
    Fetches the latest wikitext for up to 50 titles per MediaWiki API request.
    Returns a dict: {title: wikitext}
    """
    results = {}
    if not titles:
        return results

    requester = session if session else requests
    headers = {"User-Agent": "BahaiWorksBot/1.0"}
    chunk_size = 50

    for i in range(0, len(titles), chunk_size):
        batch = titles[i:i + chunk_size]
        params = {
            "action": "query",
            "prop": "revisions",
            "titles": "|".join(batch),
            "rvprop": "content",
            "format": "json",
            "rvslots": "main"
        }
        try:
            response = requester.get(api_url, params=params, headers=headers, timeout=20)
            data = response.json()
            query_data = data.get("query", {})

            # Map any normalized titles back to requested titles
            norm_to_orig = {item["to"]: item["from"] for item in query_data.get("normalized", [])}

            pages = query_data.get("pages", {})
            for pid, pdata in pages.items():
                if int(pid) < 0:
                    continue
                api_title = pdata.get("title", "")
                orig_title = norm_to_orig.get(api_title, api_title)
                try:
                    content = pdata["revisions"][0]["slots"]["main"]["*"]
                    results[api_title] = content
                    results[orig_title] = content
                except (KeyError, IndexError):
                    pass
        except Exception as e:
            print(f"Batch fetch error: {e}")

    return results

def get_image_url(title, session=None, api_url=API_URL):
    """
    Fetches the direct URL of an image file on the wiki.
    """
    requester = session if session else requests
    if not title.lower().startswith("file:"):
        title = f"File:{title}"
        
    params = {
        "action": "query",
        "titles": title,
        "prop": "imageinfo",
        "iiprop": "url",
        "format": "json"
    }
    
    try:
        response = requester.get(api_url, params=params, timeout=10)
        data = response.json()
        pages = data.get("query", {}).get("pages", {})
        for pid, pdata in pages.items():
            if "imageinfo" in pdata:
                return pdata["imageinfo"][0]["url"]
    except Exception as e:
        print(f"Error fetching image URL: {e}")
        
    return None

def upload_to_mediawiki(title, content, summary="Bot upload", check_exists=False, session=None, api_url=API_URL, mark_bot=True):
    """
    Generic upload function supporting dynamic API URLs.
    Includes spam-filter <nowiki> recovery and token/rate-limit retries.
    """
    local_session = False
    if session is None:
        session = requests.Session()
        local_session = True
    
    try:
        attempt = 0
        spam_fixes = 0
        while attempt < 5:
            csrf_token = get_csrf_token(session, api_url=api_url, force_refresh=(attempt > 0))
            create_params = {
                'action': 'edit',
                'title': title,
                'text': content,
                'summary': summary,
                'token': csrf_token,
                'format': 'json'
            }
            if mark_bot:
                create_params['bot'] = '1'

            response = session.post(api_url, data=create_params, timeout=35)
            if response.status_code == 429:
                attempt += 1
                time.sleep(5 * attempt)
                continue
                
            data = response.json()

            # Handle spam filter blocks returned under 'edit'
            edit_spam = data.get('edit', {}).get('spamblacklist')
            if edit_spam and spam_fixes < 10:
                new_content = _wrap_spam_url_in_nowiki(content, str(edit_spam))
                if new_content != content:
                    content = new_content
                    spam_fixes += 1
                    continue
            
            # 1. Check for standard top-level errors
            if 'error' in data:
                err_code = data['error'].get('code', '')
                err_info = data['error'].get('info', '')
                spam_match = re.search(r'triggered our spam filter:\s*(.+)', err_info, re.IGNORECASE)
                if (err_code == 'spamblacklist' or spam_match) and spam_fixes < 10:
                    blocked_text = spam_match.group(1).strip() if spam_match else ''
                    if blocked_text:
                        new_content = _wrap_spam_url_in_nowiki(content, blocked_text)
                        if new_content != content:
                            content = new_content
                            spam_fixes += 1
                            continue
                if err_code == 'badtoken' and attempt < 4:
                    attempt += 1
                    continue
                if err_code in ('ratelimited', 'maxlag', 'readonly') and attempt < 4:
                    attempt += 1
                    time.sleep(5 * attempt)
                    continue
                raise Exception(err_info)
                
            # 2. Check for silent edit failures (Abuse filters, Captchas, Token mismatches)
            if 'edit' in data and data['edit'].get('result') != 'Success':
                raise Exception(f"MediaWiki API rejected the edit: {data['edit']}")
                
            return data
            
        raise Exception("Exceeded maximum retries for rate limit.")
        
    except Exception as e:
        raise e
    finally:
        if local_session:
            session.close()

def get_category_files(category_name, session=None, api_url=API_URL):
    """
    Fetches all non-PDF files in a given category.
    Handles pagination automatically.
    """
    requester = session if session else requests
    files = []
    
    # Ensure category prefix
    if not category_name.lower().startswith("category:"):
        category_name = f"Category:{category_name}"

    params = {
        "action": "query",
        "list": "categorymembers",
        "cmtitle": category_name,
        "cmnamespace": 6,  # Namespace 6 is for Files
        "cmlimit": "max",
        "format": "json"
    }

    while True:
        response = requester.get(api_url, params=params).json()
        members = response.get('query', {}).get('categorymembers', [])
        
        for member in members:
            title = member['title']
            # Exclude PDFs
            if not title.lower().endswith(".pdf"):
                files.append(title)
                
        if 'continue' in response:
            params.update(response['continue'])
        else:
            break
            
    return files

def inject_text_into_page(wikitext, page_num, new_content, pdf_filename="File.pdf"):
    """
    Surgically replaces content FOLLOWING {{page|X...}} tag.
    Auto-removes any {{ocr}} tags found in the text.
    Preserves {{BN_header...}} templates if found immediately after the page tag.
    """
    # 0. Global Cleanup: Remove {{ocr}} tags anywhere they exist
    wikitext = re.sub(r'\{\{ocr.*?\}\}\n?', '', wikitext, flags=re.IGNORECASE)

    # 1. Try to find the existing tag
    pattern_tag_start = re.compile(r'\{\{page\s*\|\s*' + re.escape(str(page_num)) + r'(?:\||\}\})', re.IGNORECASE)
    match = pattern_tag_start.search(wikitext)
    
    if match:
        # --- EXISTING PAGE LOGIC ---
        tag_start_index = match.start()
        tag_end_index = wikitext.find("}}", tag_start_index)
        
        if tag_end_index == -1:
             return None, f"Malformed tag: {{page|{page_num}}} has no closing '}}'."
             
        # Content normally starts after closing }}
        content_start_pos = tag_end_index + 2
        
        # --- PRESERVATION LOGIC ---
        # Check if a header template (like {{BN_header_...}}) follows immediately
        remaining_text = wikitext[content_start_pos:]
        header_match = re.match(r'^\s*\{\{BN_header_.*?\}\}', remaining_text, re.DOTALL | re.IGNORECASE)
        
        if header_match:
            content_start_pos += header_match.end()

        # Find start of NEXT tag to define end of content
        pattern_next = re.compile(r'\{\{page\s*\|')
        match_next = pattern_next.search(wikitext, content_start_pos)
        
        content_end_pos = match_next.start() if match_next else len(wikitext)
        
        # Splice
        new_wikitext = wikitext[:content_start_pos] + "\n" + new_content.strip() + "\n" + wikitext[content_end_pos:]
        return new_wikitext, None

    else:
        # --- NEW PAGE APPEND LOGIC ---
        # The tag doesn't exist. Append to end.
        new_tag = f"{{{{page|{page_num}|file={pdf_filename}|page={page_num}}}}}"
        
        if not wikitext.endswith("\n"):
            wikitext += "\n"
            
        new_wikitext = wikitext + "\n" + new_tag + "\n" + new_content.strip()
        
        return new_wikitext, None

def generate_header(current_issue_num, year=None, volume=None):
    """
    Generates the MediaWiki {{header}} template.
    Handles both Standard Issues (Issue 01) and Volume/Issue structures.
    """
    try:
        # --- 1. Calculate Prev/Next Math ---
        # (This preserves your original logic for ranges like "04-01")
        if '-' in str(current_issue_num):
            parts = str(current_issue_num).split('-')
            start_num = int(parts[0])
            end_num = int(parts[-1])
            curr_display = current_issue_num
            prev_num = start_num - 1
            next_num = end_num + 1
        else:
            curr = int(current_issue_num)
            curr_display = str(curr)
            prev_num = curr - 1
            next_num = curr + 1
        
        # --- 2. Determine Depth & Section Title ---
        if volume:
            # VOLUME MODE: Deep linking
            title_link = "[[../../../]]"  # Go up 3 levels (Text -> Issue -> Vol -> Base)
            section_display = f"Volume {volume}, Issue {curr_display}"
            
            # For Volume/Issue, siblings are still usually ../../Issue_X if inside the Volume folder
            # Adjust this prefix if your folders are named "No 1" instead of "Issue 1"
            link_prefix = "../../Issue_" 
        else:
            # STANDARD MODE
            title_link = "[[../../]]"     # Go up 2 levels (Text -> Issue -> Base)
            section_display = f"Issue {curr_display}"
            link_prefix = "../../Issue "

        # --- 3. Construct Links ---
        # Note: We use the calculated numbers. 
        # For Volumes, this works for issues within the same volume (1 -> 2).
        # It does NOT automatically handle Volume rollover (Vol 1 Issue 12 -> Vol 2 Issue 1).
        prev_link = f"[[{link_prefix}{prev_num}/Text|Previous]]" if prev_num > 0 else ""
        next_link = f"[[{link_prefix}{next_num}/Text|Next]]"
        
        cat_str = str(year) if year else ""

        # --- 4. Build Template ---
        header = f"""{{{{header
 | title      = {title_link}
 | author     = 
 | translator = 
 | section    = {section_display}
 | previous   = {prev_link}
 | next       = {next_link}
 | notes      = {{{{bnreturn}}}}{{{{ps|1}}}}
 | categories = {cat_str}
}}}}"""
        return header

    except ValueError:
        return ""

def cleanup_page_seams(wikitext):
    """
    Fixes text artifacts at page boundaries safely, including mid-paragraph
    `</blockquote>`, blank-line (`\\n\\n`), and colon-indented `{{page|...}}` splits.
    """
    # 1. Fix Hyphenated Words (word- \n {{page}} \n suffix)
    wikitext = re.sub(
        r'([a-zA-Z]+)-\s*\n\s*(\{\{page\|[^}]+\}\})\s*\n\s*([a-z]+)',
        r'\2\1\3',
        wikitext
    )

    # 2. Fix Sentence Flow ({{page}} \n Word)
    wikitext = re.sub(
        r'(\{\{page\|[^}]+\}\})\n(?![{|!=*#])',
        r'\1',
        wikitext
    )

    # 3. Rejoin premature </blockquote>, mid-sentence blank lines, and lost : indents across {{page|...}}
    from src.page_seam_rejoiner import rejoin_mid_paragraph_page_seams
    wikitext, _, _, _ = rejoin_mid_paragraph_page_seams(wikitext)

    return wikitext

def _wrap_spam_url_in_nowiki(content, blocked_text):
    """Wraps URLs matching a MediaWiki spam-filter trigger in <nowiki> tags."""
    tokens = [t.strip() for t in re.split(r'[\s,]+', blocked_text.strip()) if t.strip()]
    updated = content

    for token in tokens:
        url_pattern = re.compile(
            r'(<nowiki>.*?</nowiki>)|(https?://[^\s\[\]<>"\'{}|]*' + re.escape(token) + r'[^\s\[\]<>"\'{}|]*)',
            re.IGNORECASE | re.DOTALL
        )
        candidate = url_pattern.sub(
            lambda m: m.group(1) if m.group(1) else f"<nowiki>{m.group(2)}</nowiki>",
            updated
        )
        if candidate == updated:
            # Fallback for protocol-relative or bare domains
            bare_pattern = re.compile(
                r'(<nowiki>.*?</nowiki>)|([^\s\[\]<>"\'{}|]*' + re.escape(token) + r'[^\s\[\]<>"\'{}|]*)',
                re.IGNORECASE | re.DOTALL
            )
            candidate = bare_pattern.sub(
                lambda m: m.group(1) if m.group(1) else f"<nowiki>{m.group(2)}</nowiki>",
                updated
            )
        updated = candidate

    return updated

def upload_to_bahaiworks(title, content, summary="Bot upload", check_exists=False, session=None):
    """
    Uploads text to a specific page on bahai.works.
    Returns the API response.

    Args:
        title (str): Page title
        content (str): Wiki text
        summary (str): Edit summary
        check_exists (bool): If True, raises FileExistsError if page already exists.
    """
    local_session = False
    if session is None:
        session = requests.Session()
        local_session = True
    
    try:
        # Safety Check: Page Existence
        if check_exists:
            if page_exists(session, title):
                raise FileExistsError(f"Page '{title}' already exists on bahai.works. Operation aborted.")
        
        attempt = 0
        spam_fixes = 0
        while attempt < 4:
            csrf_token = get_csrf_token(session, force_refresh=(attempt > 0))
            create_params = {
                'action': 'edit',
                'title': title,
                'text': content,
                'summary': summary,
                'token': csrf_token,
                'bot': '1',
                'format': 'json'
            }
            try:
                response = session.post(API_URL, data=create_params, timeout=120)
                if response.status_code in (429, 500, 502, 503, 504):
                    attempt += 1
                    if attempt >= 4:
                        response.raise_for_status()
                    time.sleep(5 * attempt)
                    continue
                data = response.json()
            except (requests.exceptions.Timeout, requests.exceptions.ConnectionError, ValueError) as net_err:
                attempt += 1
                if attempt >= 4:
                    raise net_err
                time.sleep(5 * attempt)
                continue

            # Handle spam filter blocks returned under 'edit'
            edit_spam = data.get('edit', {}).get('spamblacklist')
            if edit_spam and spam_fixes < 15:
                new_content = _wrap_spam_url_in_nowiki(content, str(edit_spam))
                if new_content != content:
                    content = new_content
                    spam_fixes += 1
                    continue

            if 'error' in data:
                err_code = data['error'].get('code', '')
                err_info = data['error'].get('info', '')

                # Handle spam filter blocks returned under 'error'
                spam_match = re.search(r'triggered our spam filter:\s*(.+)', err_info, re.IGNORECASE)
                if (err_code == 'spamblacklist' or spam_match) and spam_fixes < 15:
                    blocked_text = spam_match.group(1).strip() if spam_match else ''
                    if blocked_text:
                        new_content = _wrap_spam_url_in_nowiki(content, blocked_text)
                        if new_content != content:
                            content = new_content
                            spam_fixes += 1
                            continue

                if err_code == 'badtoken' and attempt < 3:
                    attempt += 1
                    continue
                if (
                    err_code in ('ratelimited', 'maxlag', 'readonly')
                    or 'DBQueryError' in err_code
                    or 'DBQueryError' in err_info
                ) and attempt < 3:
                    attempt += 1
                    time.sleep(2 * attempt)
                    continue
                raise Exception(err_info)
                
            return data

        raise Exception("Exceeded maximum retries for upload.")
        
    except Exception as e:
        raise e
    finally:
        # Only close if we created it here
        if local_session:
            session.close()

def update_header_ps_tag(wikitext):
    """
    Updates the {{header}} template to ensure {{ps|1}} is present in the notes parameter.
    - If {{ps|x}} exists (e.g. 0), updates to {{ps|1}}.
    - If {{ps|x}} is missing, appends {{ps|1}} to notes.
    - If | notes = is missing, adds it.
    """
    # 1. Find the header block: {{header ... }}
    # Captures: 1=StartTag, 2=Body, 3=EndTag
    header_pattern = re.compile(r'(\{\{header\s*\n)(.*?)(\n\}\})', re.DOTALL | re.IGNORECASE)
    match = header_pattern.search(wikitext)
    
    if not match:
        return wikitext # No header to update

    start_tag, body, end_tag = match.groups()

    def _process_notes(m):
        prefix = m.group(1) # "| notes = "
        value = m.group(2)  # Current value
        
        # Check for existing ps tag (handles {{ps|0}}, {{ps|1}}, {{ps| 0 }}, etc)
        if re.search(r'\{\{ps\|\s*\d+\s*\}\}', value, re.IGNORECASE):
            # Update existing to 1
            new_value = re.sub(r'\{\{ps\|\s*\d+\s*\}\}', '{{ps|1}}', value, flags=re.IGNORECASE)
        else:
            # Append ps|1 (safe append)
            new_value = value.rstrip() + "{{ps|1}}"
        
        return f"{prefix}{new_value}"

    # 2. Find/Update the notes parameter
    # Matches "| notes =" followed by content until the next pipe or end of string
    notes_pattern = re.compile(r'(\|\s*notes\s*=\s*)(.*?)(?=\n\s*\||$)', re.DOTALL | re.IGNORECASE)
    
    if notes_pattern.search(body):
        # Modify existing notes param
        new_body = notes_pattern.sub(_process_notes, body)
    else:
        # Notes param missing. Insert it.
        # Try to insert before | categories for cleanliness
        if re.search(r'\|\s*categories', body, re.IGNORECASE):
             new_body = re.sub(
                 r'(\|\s*categories)', 
                 r'| notes      = {{ps|1}}\n\1', 
                 body, 
                 flags=re.IGNORECASE
             )
        else:
             # Fallback: Append to the end of the body
             new_body = body.rstrip() + "\n | notes      = {{ps|1}}"

    # 3. Reconstruct
    new_wikitext = wikitext.replace(match.group(0), f"{start_tag}{new_body}{end_tag}")
    return new_wikitext

def check_category_exists_on_media(category_name):
    """
    Checks if a category exists specifically on bahai.media.
    Returns the resolved category name (handling redirects) if it exists, or False.
    """
    api_url = 'https://bahai.media/api.php'
    if not category_name.lower().startswith("category:"):
        query_title = f"Category:{category_name}"
    else:
        query_title = category_name
        
    params = {
        'action': 'query',
        'titles': query_title,
        'redirects': 1,
        'format': 'json'
    }
    try:
        response = requests.get(api_url, params=params, timeout=10)
        data = response.json()
        pages = data.get('query', {}).get('pages', {})
        
        for page_id, page_info in pages.items():
            if int(page_id) > 0:
                # Page exists. Return the resolved title without the "Category:" prefix
                title = page_info.get('title', '')
                if title.startswith("Category:"):
                    return title.replace("Category:", "", 1)
                return title
        return False
    except Exception:
        return False # Default to False (editable) if network error

def check_categories_batch(category_names):
    """
    Checks if multiple categories exist on bahai.media in a single API request.
    Returns a dictionary mapping the original requested name to its resolved name (if exists) or False.
    """
    if not category_names:
        return {}
        
    api_url = 'https://bahai.media/api.php'
    
    # Ensure Category: prefix for the API
    formatted_names = [f"Category:{name}" if not name.lower().startswith("category:") else name for name in category_names]
    
    # MediaWiki allows checking up to 50 titles at once separated by a pipe
    titles_str = "|".join(formatted_names)
    
    params = {
        'action': 'query',
        'titles': titles_str,
        'redirects': 1,
        'format': 'json'
    }
    
    results = {name: False for name in category_names} 
    
    try:
        response = requests.get(api_url, params=params, timeout=10)
        query_data = response.json().get('query', {})
        
        # 1. Map input name to formatted API name
        input_to_formatted = {name: (f"Category:{name}" if not name.lower().startswith("category:") else name) for name in category_names}
        
        # 2. Map formatted API name to normalized name
        formatted_to_normalized = {item['from']: item['to'] for item in query_data.get('normalized', [])}
        
        # 3. Map normalized name to redirected name
        redirects = {item['from']: item['to'] for item in query_data.get('redirects', [])}
        
        # 4. Find which final pages actually exist
        existing_pages = set()
        for page_id, page_info in query_data.get('pages', {}).items():
            if int(page_id) > 0:
                existing_pages.add(page_info.get('title'))
                
        # Resolve each original name mapping
        for orig_name, formatted in input_to_formatted.items():
            current_name = formatted
            if current_name in formatted_to_normalized:
                current_name = formatted_to_normalized[current_name]
            if current_name in redirects:
                current_name = redirects[current_name]
                
            if current_name in existing_pages:
                clean_name = current_name.replace("Category:", "", 1) if current_name.startswith("Category:") else current_name
                results[orig_name] = clean_name
            else:
                results[orig_name] = False
                
        return results
    except Exception:
        # If the network fails, default to False so the user can manually edit
        return {name: False for name in category_names}

def upload_file_binary(filename, file_path, summary="Bot upload", session=None, api_url=API_URL):
    """
    Uploads a binary file to MediaWiki, overwriting if it already exists.
    """
    local_session = False
    if session is None:
        session = requests.Session()
        local_session = True
        
    try:
        csrf_token = get_csrf_token(session, api_url=api_url)
        
        # MediaWiki API expects the filename without the 'File:' prefix
        clean_filename = filename.replace("File:", "")
        
        for attempt in range(5):
            # Open file inside the loop so the pointer resets on retries
            with open(file_path, 'rb') as f:
                files = {'file': (clean_filename, f, 'multipart/form-data')}
                data = {
                    'action': 'upload',
                    'filename': clean_filename,
                    'token': csrf_token,
                    'ignorewarnings': '1',  # String '1' ensures multipart serialization works correctly
                    'comment': summary,
                    'format': 'json'
                }
                response = session.post(api_url, data=data, files=files)
                
                if response.status_code == 429:
                    time.sleep(5 * (attempt + 1))
                    continue
                    
                resp_json = response.json()
                
                if 'error' in resp_json:
                    if resp_json['error'].get('code') == 'ratelimited':
                        time.sleep(5 * (attempt + 1))
                        continue
                    raise Exception(resp_json['error']['info'])
                    
                return resp_json
                
        raise Exception("Exceeded maximum retries for rate limit.")
    finally:
        if local_session:
            session.close()

def move_page(from_title, to_title, reason="Bot move", session=None, api_url=API_URL):
    """
    Moves a page in MediaWiki, leaving a redirect behind.
    """
    local_session = False
    if session is None:
        session = requests.Session()
        local_session = True
        
    try:
        csrf_token = get_csrf_token(session, api_url=api_url)
        
        data = {
            'action': 'move',
            'from': from_title,
            'to': to_title,
            'reason': reason,
            'movetalk': '1',
            'ignorewarnings': '1',
            'token': csrf_token,
            'format': 'json'
        }
        
        for attempt in range(5):
            response = session.post(api_url, data=data)
            if response.status_code == 429:
                time.sleep(5 * (attempt + 1))
                continue
                
            resp_json = response.json()
            
            if 'error' in resp_json:
                if resp_json['error'].get('code') == 'ratelimited':
                    time.sleep(5 * (attempt + 1))
                    continue
                raise Exception(resp_json['error']['info'])
                
            return resp_json
            
        raise Exception("Exceeded maximum retries for rate limit.")
    finally:
        if local_session:
            session.close()

def delete_page(title, reason="Bot delete", session=None, api_url=API_URL):
    """
    Deletes a page (and its associated file, if in the File namespace) in MediaWiki.
    """
    local_session = False
    if session is None:
        session = requests.Session()
        local_session = True
        
    try:
        csrf_token = get_csrf_token(session, api_url=api_url)
        
        data = {
            'action': 'delete',
            'title': title,
            'reason': reason,
            'token': csrf_token,
            'format': 'json'
        }
        
        for attempt in range(5):
            response = session.post(api_url, data=data)
            if response.status_code == 429:
                time.sleep(5 * (attempt + 1))
                continue
                
            resp_json = response.json()
            
            if 'error' in resp_json:
                if resp_json['error'].get('code') == 'ratelimited':
                    time.sleep(5 * (attempt + 1))
                    continue
                raise Exception(resp_json['error']['info'])
                
            return resp_json
            
        raise Exception("Exceeded maximum retries for rate limit.")
    finally:
        if local_session:
            session.close()


# ==============================================================================
# EXTENDED DUAL-WIKI QUERY & TRANSCRIPTION HELPERS
# ==============================================================================

def _wiki_site_from_api_url(api_url):
    return "bahaimedia" if "bahai.media" in str(api_url or "") else "bahaiworks"


def build_wiki_page_url(wiki_site, title):
    base = WIKI_PUBLIC_BASE_URLS[wiki_site]
    clean_title = str(title or "").strip().replace(" ", "_")
    encoded = quote(clean_title, safe=":/(),-._~'")
    return f"{base}/{encoded}"


def build_wiki_diff_url(wiki_site, title, rev_id, old_rev_id=None):
    if not rev_id:
        return None
    base = WIKI_PUBLIC_BASE_URLS[wiki_site]
    clean_title = quote(str(title or "").strip().replace(" ", "_"), safe=":/(),-._~'")
    prev_part = str(old_rev_id) if old_rev_id else "prev"
    return f"{base}/index.php?title={clean_title}&diff={int(rev_id)}&oldid={prev_part}"


def verify_bot_login(wiki_site):
    """Tests .env bot login & edit permissions for 'bahaiworks' or 'bahaimedia'."""
    api_url = WIKI_API_URLS[wiki_site]
    sess = requests.Session()
    sess.headers.update({"User-Agent": "BahaiWorksBot/1.0"})
    try:
        get_csrf_token(sess, api_url=api_url, force_refresh=True)
        resp = sess.get(
            api_url,
            params={"action": "query", "meta": "userinfo", "uiprop": "groups|rights", "format": "json"},
            timeout=15,
        )
        resp.raise_for_status()
        uinfo = resp.json().get("query", {}).get("userinfo", {}) or {}
        if "anon" in uinfo:
            raise PermissionError(f"Session on {WIKI_PUBLIC_BASE_URLS[wiki_site]} remained anonymous.")
        rights = [str(r) for r in (uinfo.get("rights") or [])]
        groups = [str(g) for g in (uinfo.get("groups") or [])]
        return {
            "ok": "edit" in rights,
            "wiki_site": wiki_site,
            "verified_username": str(uinfo.get("name") or ""),
            "is_bot_group": "bot" in groups,
            "can_create_page": "createpage" in rights,
        }
    finally:
        sess.close()


def _extract_imageinfo_dict(pdata):
    ii_list = pdata.get("imageinfo") or []
    if not ii_list:
        return None
    ii = ii_list[0]
    duration = ii.get("duration")
    if duration is None:
        for m_entry in (ii.get("metadata") or []):
            if isinstance(m_entry, dict) and m_entry.get("name") == "playtime_seconds":
                try:
                    duration = float(m_entry.get("value"))
                except (TypeError, ValueError):
                    pass
                break
    return {
        "url": ii.get("url"),
        "description_url": ii.get("descriptionurl"),
        "size_bytes": int(ii["size"]) if ii.get("size") is not None else None,
        "mime": str(ii.get("mime") or ""),
        "duration_sec": float(duration) if duration is not None else None,
        "repository": pdata.get("imagerepository"),
    }


def fetch_page_info(title, api_url=API_URL, include_imageinfo=False, session=None):
    """Fetches a page's latest revision (rev_id, timestamp, wikitext) and optional imageinfo."""
    wiki_site = _wiki_site_from_api_url(api_url)
    params = {
        "action": "query",
        "titles": str(title or "").strip(),
        "prop": "revisions|imageinfo" if include_imageinfo else "revisions",
        "rvprop": "ids|timestamp|content",
        "rvslots": "main",
        "redirects": "1",
        "format": "json",
    }
    if include_imageinfo:
        params["iiprop"] = "url|size|mime|metadata"

    local_sess = session is None
    sess = session or requests.Session()
    try:
        resp = sess.get(api_url, params=params, headers={"User-Agent": "BahaiWorksBot/1.0"}, timeout=20)
        resp.raise_for_status()
        pages = (resp.json().get("query") or {}).get("pages") or {}
        for pid, pdata in pages.items():
            canonical_title = str(pdata.get("title") or title).replace("_", " ").strip()
            exists = int(pid) > 0 and "missing" not in pdata
            revs = pdata.get("revisions") or []
            rev_id = revs[0].get("revid") if revs else None
            rev_ts = revs[0].get("timestamp") if revs else None
            wikitext = ((revs[0].get("slots") or {}).get("main") or {}).get("*") if revs else None
            return {
                "wiki_site": wiki_site,
                "exists": exists,
                "page_id": int(pid) if int(pid) > 0 else None,
                "title": canonical_title,
                "page_url": build_wiki_page_url(wiki_site, canonical_title),
                "rev_id": int(rev_id) if rev_id is not None else None,
                "rev_timestamp": rev_ts,
                "wikitext": wikitext,
                "imageinfo": _extract_imageinfo_dict(pdata),
            }
        raise LookupError(f"Empty MediaWiki API response for '{title}' on {wiki_site}.")
    finally:
        if local_sess:
            sess.close()



def fetch_pages_info_batch(
    titles,
    api_url=API_URL,
    include_imageinfo=False,
    include_categories=False,
    include_content=True,
    session=None,
):
    """Fetches up to 50 titles per MediaWiki API call, keyed by normalized & original title."""
    out = {}
    unique = [str(t).strip() for t in dict.fromkeys(titles) if str(t).strip()]
    if not unique:
        return out

    props = ["revisions"]
    if include_imageinfo:
        props.append("imageinfo")
    if include_categories:
        props.append("categories")

    local_sess = session is None
    sess = session or requests.Session()
    try:
        for i in range(0, len(unique), 50):
            chunk = unique[i : i + 50]
            params = {
                "action": "query",
                "titles": "|".join(chunk),
                "prop": "|".join(props),
                "rvprop": "ids|content" if include_content else "ids",
                "rvslots": "main",
                "redirects": "1",
                "format": "json",
            }
            if include_imageinfo:
                params["iiprop"] = "url|size|mime|metadata"
            if include_categories:
                params["cllimit"] = "max"

            resp = sess.get(api_url, params=params, headers={"User-Agent": "BahaiWorksBot/1.0"}, timeout=25)
            resp.raise_for_status()
            qdata = resp.json().get("query") or {}

            norm_to_orig = {}
            for nm in (qdata.get("normalized") or []):
                norm_to_orig.setdefault(nm["to"], []).append(nm["from"])
            redir_to_from = {}
            for rd in (qdata.get("redirects") or []):
                redir_to_from.setdefault(rd["to"], []).append(rd["from"])

            for pid, pdata in (qdata.get("pages") or {}).items():
                canon_t = str(pdata.get("title") or "").replace("_", " ").strip()
                exists = int(pid) > 0 and "missing" not in pdata
                revs = pdata.get("revisions") or []
                rev_id = int(revs[0]["revid"]) if (revs and revs[0].get("revid")) else None
                wikitext = ((revs[0].get("slots") or {}).get("main") or {}).get("*") if (revs and include_content) else None
                cats = [str(c.get("title") or "") for c in (pdata.get("categories") or []) if c.get("title")]

                rec = {
                    "exists": exists,
                    "title": canon_t,
                    "rev_id": rev_id,
                    "wikitext": wikitext,
                    "categories": cats,
                    "imageinfo": _extract_imageinfo_dict(pdata) or {},
                }
                keys_to_bind = {canon_t}
                for r_from in redir_to_from.get(canon_t, []):
                    keys_to_bind.add(r_from)
                    for n_from in norm_to_orig.get(r_from, []):
                        keys_to_bind.add(n_from)
                for n_from in norm_to_orig.get(canon_t, []):
                    keys_to_bind.add(n_from)
                for k in keys_to_bind:
                    out[k] = rec
                    out[k.replace("_", " ")] = rec
        return out
    finally:
        if local_sess:
            sess.close()


def list_category_members(cat_title, api_url=API_URL, cmtype="file", cmnamespace=None, cap=300, session=None):
    """Paginates categorymembers up to `cap` items."""
    items = []
    params = {
        "action": "query",
        "list": "categorymembers",
        "cmtitle": cat_title,
        "cmtype": cmtype,
        "cmlimit": "max",
        "format": "json",
    }
    if cmnamespace is not None:
        params["cmnamespace"] = cmnamespace

    local_sess = session is None
    sess = session or requests.Session()
    try:
        while len(items) < cap:
            resp = sess.get(api_url, params=params, headers={"User-Agent": "BahaiWorksBot/1.0"}, timeout=20)
            resp.raise_for_status()
            data = resp.json()
            items.extend((data.get("query") or {}).get("categorymembers") or [])
            if "continue" in data and len(items) < cap:
                params.update(data["continue"])
            else:
                break
        return items[:cap]
    finally:
        if local_sess:
            sess.close()


def find_bahaiworks_transcript_usages(canonical_media_filename, media_direct_url=None, session=None):
    """Auto-discovers any existing Transcript: page (ns 4030) on bahai.works referencing this file."""
    clean_fn = re.sub(r"^\s*File\s*:\s*", "", str(canonical_media_filename or "").strip(), flags=re.IGNORECASE)
    if not clean_fn:
        return None

    params = {
        "action": "query",
        "list": "imageusage",
        "iutitle": f"File:{clean_fn}",
        "iunamespace": "4030",
        "iulimit": "5",
        "format": "json",
    }
    if media_direct_url and "://" in str(media_direct_url):
        proto, rest = str(media_direct_url).strip().split("://", 1)
        if rest:
            params["list"] = "imageusage|exturlusage"
            params["euprotocol"] = proto.lower()
            params["euquery"] = rest
            params["eunamespace"] = "4030"
            params["eulimit"] = "5"

    local_sess = session is None
    sess = session or requests.Session()
    try:
        resp = sess.get(API_URL, params=params, headers={"User-Agent": "BahaiWorksBot/1.0"}, timeout=15)
        resp.raise_for_status()
        qdata = resp.json().get("query", {}) or {}
        for iu in (qdata.get("imageusage") or []):
            t = str(iu.get("title") or "").replace("_", " ").strip()
            if t.lower().startswith("transcript:"):
                return t
        for eu in (qdata.get("exturlusage") or []):
            t = str(eu.get("title") or "").replace("_", " ").strip()
            if t.lower().startswith("transcript:"):
                return t
    except Exception:
        return None
    finally:
        if local_sess:
            sess.close()
    return None


def ensure_works_backlink_on_media_file(media_filename, transcript_title, session=None):
    """Ensures File:<media_filename> on bahai.media contains {{works|<transcript_title>}}."""
    clean_fn = re.sub(r"^\s*File\s*:\s*", "", str(media_filename or "").strip(), flags=re.IGNORECASE)
    file_title = f"File:{clean_fn}"
    clean_tr = str(transcript_title or "").replace("_", " ").strip()
    if not clean_tr.lower().startswith("transcript:"):
        clean_tr = f"Transcript:{clean_tr}"

    info = fetch_page_info(file_title, api_url=MEDIA_API_URL, include_imageinfo=False, session=session)
    existing = str(info.get("wikitext") or "")
    if re.search(r"\{\{\s*works\s*\|", existing, flags=re.IGNORECASE):
        return False

    tag = f"{{{{works|{clean_tr}}}}}"
    sec_m = re.search(r"(==\s*File\s+info\s*==\s*\n?)", existing, flags=re.IGNORECASE)
    if sec_m:
        new_wt = existing[: sec_m.end()] + tag + "\n" + existing[sec_m.end() :]
    elif existing.strip():
        new_wt = f"== File info ==\n{tag}\n\n{existing.lstrip()}"
    else:
        new_wt = f"== File info ==\n{tag}\n"

    upload_to_mediawiki(
        title=file_title,
        content=new_wt,
        summary=f"Link transcript [[works:{clean_tr}]] via Dashboard",
        session=session,
        api_url=MEDIA_API_URL,
    )
    return True

