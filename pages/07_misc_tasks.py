import streamlit as st
import re
import os
import requests
import glob
import urllib.parse
import pandas as pd
import concurrent.futures
from src.mediawiki_uploader import upload_to_bahaiworks, fetch_wikitext, fetch_wikitext_batch, upload_to_mediawiki, get_csrf_token, upload_file_binary, move_page, delete_page, get_image_url
from src.sitelink_manager import set_sitelink
from src.wikibase_importer import get_or_create_author

st.set_page_config(
    page_title="Bahai.works Utilities",
    layout="wide"
)

st.title("🛠️ Miscellaneous Utilities")

# --- HELP SECTION ---
with st.expander("ℹ️ Help / Instructions"):
    st.markdown("""
    **1. Create Author Pages**
    * **Batch Creation:** Paste a list of author names (comma-separated) to create their pages in bulk.
    * **Modes:**
        * *Dynamic:* Uses a Lua module to automatically list all chapters by this author in the works of others.
        * *Static:* Hard-codes a link to a specific book. Use this for authors with a single major work.
    * **Bahaidata:** This tool automatically creates the Bahaidata item for the author (if missing) and links it to the new Bahai.works page.

    **2. AC Messages**
    * **Copyright AC-Message:** Generates the special `/AC-Message` subpage required for copyright-protected books.
    * **Usage:** Enter the exact Book Title (Page Name) and the cover image filename.

    **3. Update Author list**
    * **Update Authors Index:** Scans all `Category:Authors-A` through `Z` and rebuilds the main [[Authors]] index page. Run this periodically if the main index feels out of date.
    """)

st.markdown("---")

# --- TABS ---
tab_create_author, tab_ac, tab_update_author, tab_maintenance, tab_media, tab_fix_pages, tab_periodicals, tab_wanted_cats, tab_5yp, tab_dups, tab_double_redirects, tab_module_dates = st.tabs([
    "👤 Create Author Pages", 
    "📖 AC Messages", 
    "📝 Update Author list",
    "🔧 Maintenance",
    "🖼️ Bahai.media Images",
    "📄 Fix Page Numbering",
    "📰 Periodical Categories",
    "📅 Wanted Categories",
    "🔄 5YP Image Migration",
    "🗂️ Duplicate Files",
    "🔀 Double Redirects",
    "📆 Module Dates"
])

# --- Author page maintenance and exclusions ---
AUTHORS_PAGE_HEADER = """{{header
 | title      = Authors
 | author     =
 | translator =
 | section    = 
 | previous   = 
 | next       = 
 | notes      = Provided below is an incomplete, but growing list of Bahá’í authors and their works. Also included are authors who have published articles in books or periodicals such as [[World Order]]. 
}}
{| class="wikitable" style="float:right; margin-left: 10px;"
! Number of listed authors
|-
| style="text-align:center;" | {{#expr: {{PAGESINCATEGORY:Authors-A}} + {{PAGESINCATEGORY:Authors-B}} + {{PAGESINCATEGORY:Authors-C}} + {{PAGESINCATEGORY:Authors-D}} + {{PAGESINCATEGORY:Authors-E}} + {{PAGESINCATEGORY:Authors-F}} + {{PAGESINCATEGORY:Authors-G}} + {{PAGESINCATEGORY:Authors-H}} + {{PAGESINCATEGORY:Authors-I}} + {{PAGESINCATEGORY:Authors-J}} + {{PAGESINCATEGORY:Authors-K}} + {{PAGESINCATEGORY:Authors-L}} + {{PAGESINCATEGORY:Authors-M}} + {{PAGESINCATEGORY:Authors-N}} + {{PAGESINCATEGORY:Authors-O}} + {{PAGESINCATEGORY:Authors-P}} + {{PAGESINCATEGORY:Authors-Q}} + {{PAGESINCATEGORY:Authors-R}} + {{PAGESINCATEGORY:Authors-S}} + {{PAGESINCATEGORY:Authors-T}} + {{PAGESINCATEGORY:Authors-U}} + {{PAGESINCATEGORY:Authors-V}} + {{PAGESINCATEGORY:Authors-W}} + {{PAGESINCATEGORY:Authors-X}} + {{PAGESINCATEGORY:Authors-Y}} + {{PAGESINCATEGORY:Authors-Z}} }}
|}
* [[Author:Bahá’u’lláh|Bahá’u’lláh]]
* [[Author:The Báb|The Báb]]
* [[Author:‘Abdu’l-Bahá|‘Abdu’l-Bahá]]
* [[Author:Shoghi Effendi|Shoghi Effendi]]
* [[Author:Universal House of Justice|Universal House of Justice]]
* [[Author:Institutional authors|Other institutional authors]]


{{CompactTOC}}
"""

EXCLUSION_LIST = [
    "Author:‘Abdu’l-Bahá", "Author:Association for Bahá’í Studies North America", "Author:The Báb",
    "Author:Bahá’u’lláh", "Author:Bahá’í Canada Publications", "Author:Bahá’í International Community",
    "Author:Bahá’í Publishing Trust, United States", "Author:Bahá’í World Centre",
    "Author:Canadian Bahá’í Community National Office", "Author:Child Education Committee",
    "Author:Shoghi Effendi", "Author:Steve Gregg", "Author:Marriage and Family Development Committee",
    "Author:National Bahá’í Women’s group", "Author:National Bahá’í Youth Committee, United States",
    "Author:National Community Development Committee", "Author:National Education Committee, United States",
    "Author:National Programming Committee", "Author:National Reference Library Committee",
    "Author:NSA, United Kingdom", "Author:National Spiritual Assembly of the United States",
    "Author:National Spiritual Assembly of the British Isles", "Author:National Teaching Committee, United States",
    "Author:Office of Public Information", "Author:Office of Social and Economic Development",
    "Author:Office of the Treasurer, United States", "Author:Charles Mason Remey", "Author:Research Department",
    "Author:Study Aids Committee, United States", "Author:Study Outline Committee, United States",
    "Author:NSA, Australia", "Author:NSA, British Isles", "Author:NSA, United States",
    "Author:NSA, United States and Canada", "Author:NSA, Iran", "Author:NSA, South Africa", "Author:NSA:Canada",
    "Author:Universal House of Justice"
]

# --- HELPER FUNCTIONS ---

def get_lastname_firstname(full_name):
    """
    Parses names into 'Lastname, Firstname' format.
    
    1. Handles suffixes (Jr., Sr., III) -> 'Trafton, Jr., Burton'
    2. Handles particles (de, van, von) -> 'de Araujo, Victor'
    """
    # 1. Clean and Split
    name = full_name.strip()
    parts = name.split()
    
    if len(parts) <= 1:
        return name

    # 2. Extract Suffixes (Case-insensitive check)
    suffixes = ['jr', 'jr.', 'sr', 'sr.', 'ii', 'iii', 'iv', 'v', 'vi']
    suffix = ""
    
    # Check the last word to see if it's a suffix
    last_word_norm = parts[-1].lower().replace(',', '').replace('.', '')
    
    # We strip '.' from the check list above to match "Jr." or "Jr"
    if last_word_norm in [s.replace('.', '') for s in suffixes]:
        suffix = parts[-1].replace(',', '') # Store the suffix (e.g. "Jr.")
        parts = parts[:-1] # Remove suffix from the working list
        # Clean any trailing comma from the new last word (e.g., "Gulick," -> "Gulick")
        parts[-1] = parts[-1].rstrip(',')

    # 3. Handle Connectors/Particles
    # These are words that signal the start of a Last Name
    connectors = {"de", "dos", "da", "do", "von", "van", "den", "der"}
    
    split_index = -1
    
    # Find the *first* occurrence of a connector to start the Last Name there
    for i, part in enumerate(parts):
        # We generally assume a connector won't be the very first name (Index 0)
        # unless it's a mononym, but for safety we check i > 0 usually.
        # However, "De Man" is a valid name. Let's stick to your logic:
        if part.lower() in connectors:
            split_index = i
            break
    
    if split_index > 0: 
        # Case: "Victor [de] Araujo"
        firstname_part = " ".join(parts[:split_index])
        lastname_part = " ".join(parts[split_index:])
    else:
        # Standard Case: Split at the very last word
        firstname_part = " ".join(parts[:-1])
        lastname_part = parts[-1]

    # 4. Final formatting
    if suffix:
        # Format: Lastname, Suffix, Firstname
        return f"{lastname_part}, {suffix}, {firstname_part}"
    else:
        # Format: Lastname, Firstname
        return f"{lastname_part}, {firstname_part}"

def format_author_page(name, book_title=None, book_year=None, use_dynamic=True):
    """
    Generates the content for the Author:Name page.
    If use_dynamic is True, it uses the Lua module.
    Otherwise, it links the specific book provided.
    """
    content = "{{author2}}\n\n===Publications===\n"
    
    if use_dynamic:
        content += "==== Contributing author====\n{{#invoke:Chapters|getChaptersByAuthor}}\n"
    else:
        if book_title and book_year:
            content += f"[[{book_title}]] ({book_year})\n"
        elif book_title:
             content += f"[[{book_title}]]\n"
             
    content += "\n__NOTOC__"
    return content

def format_author_cat_page(name):
    """Generates content for Category:Name"""
    
    # Keywords that indicate an institution or entity that shouldn't be inverted
    institutional_keywords = [
        "Assembly", "Committee", "Office", "Department", "Trust", 
        "Community", "Association", "Centre", "Center", "House of Justice",
        "Group", "Board", "Institution", "Publications", "NSA"
    ]
    
    # Central figures or specific exceptions that shouldn't be inverted
    exceptions = ["The Báb", "Bahá’u’lláh", "‘Abdu’l-Bahá", "Shoghi Effendi"]
    
    # Check if the name matches our institutional heuristics or exceptions
    is_institution = any(kw in name for kw in institutional_keywords)
    is_exception = name in exceptions
    
    if is_institution or is_exception:
        sort_key = name  # Keep the natural order (e.g., "Universal House of Justice")
    else:
        sort_key = get_lastname_firstname(name)
        
    return f"{{{{authorcat_desc}}}}\n[[Category:Authors|{sort_key}]]"

def format_works_cat_page(name):
    """Generates content for Category:Text_of_works_by_Name"""
    return f"{{{{Textof_desc}}}}\n[[Category:{name}]]"

def format_ac_message(title, cover_file):
    return f"""{{{{AC-Template
| title    = {title}
| cover    = {cover_file}
}}}}"""

def ensure_wikibase_author(author_name):
    """
    1. Gets/Creates Wikibase Item (using clean src logic).
    2. Links it to 'Author:Name'.
    """
    # 1. Get QID (Creates if missing)
    qid = get_or_create_author(author_name)
    
    if not qid:
        return None, False, "Failed to retrieve QID"

    # 2. Link to Bahai.works
    # Ensure target page format is "Author:Name"
    if author_name.startswith("Author:"):
        target_page = author_name
    else:
        target_page = f"Author:{author_name}"
        
    success, msg = set_sitelink(qid, target_page)
    
    return qid, success, msg

# --- TAB: CREATE AUTHOR PAGES ---
with tab_create_author:
    st.header("Create Author Pages")
    st.info("This tool creates the three required pages (Author, Category, Works Category) for each author.")

    # Define a specific key for the text area so we can manipulate it
    text_area_key = "author_input_area"

    # 1. Handle Incoming Data from Chapter Items
    if "batch_author_list" in st.session_state:
        # Convert list to comma-separated string
        imported_authors = ", ".join(st.session_state["batch_author_list"])
        
        # FORCE update the widget's state directly
        st.session_state[text_area_key] = imported_authors
        
        st.success(f"📥 Received {len(st.session_state['batch_author_list'])} missing authors from Chapter Manager.")
        
        # Cleanup the transfer variable
        del st.session_state["batch_author_list"]

    # Ensure the key exists in session state to avoid KeyErrors
    if text_area_key not in st.session_state:
        st.session_state[text_area_key] = ""

    c1, c2 = st.columns(2)
    
    with c1:
        # Because 'key' is set, it will automatically read from st.session_state[text_area_key]
        raw_authors = st.text_area(
            "Author Names (comma separated)", 
            key=text_area_key,
            placeholder="e.g. Aaron Emmel, John Doe, Jane Smith",
            height=150
        )
        
        # Options for the Author Page content
        st.subheader("Configuration")
        content_mode = st.radio("Publications List Style", ["Dynamic (Lua Module)", "Static (Specific Book)"])
        
        book_title = ""
        book_year = ""
        
        if content_mode == "Static (Specific Book)":
            book_title = st.text_input("Book Title", placeholder="e.g. The Bahá'í Faith")
            book_year = st.text_input("Year", placeholder="e.g. 1919")

    with c2:
        st.subheader("Preview & Execute")
        
        # Parse Input
        if raw_authors:
            # Split by comma, strip whitespace, remove empty strings
            author_list = [name.strip() for name in raw_authors.split(",") if name.strip()]
            
            if not author_list:
                st.warning("Please enter valid author names.")
            else:
                st.write(f"**Found {len(author_list)} author(s):**")
                
                # Show a collapsed preview list
                with st.expander("Show List"):
                    for a in author_list:
                        st.text(f"- {a}")

                # Preview the content for the FIRST author just as a sample
                sample_author = author_list[0]
                st.caption(f"Previewing generated code for sample: **{sample_author}**")
                
                use_dyn = (content_mode == "Dynamic (Lua Module)")
                
                # 1. Author Page Preview
                st.markdown(f"**1. Author:{sample_author}**")
                txt_author = format_author_page(sample_author, book_title, book_year, use_dyn)
                st.code(txt_author, language="mediawiki")

                # 2. Main Category Preview
                st.markdown(f"**2. Category:{sample_author}**")
                txt_cat_main = format_author_cat_page(sample_author)
                st.code(txt_cat_main, language="mediawiki")

                # 3. Works Category Preview
                cat_works_title = f"Category:Text_of_works_by_{sample_author.replace(' ', '_')}"
                st.markdown(f"**3. {cat_works_title}**")
                txt_cat_works = format_works_cat_page(sample_author)
                st.code(txt_cat_works, language="mediawiki")

                st.divider()

                # Calculate totals for clarity
                num_authors = len(author_list)
                total_wikipages = num_authors * 3
                
                if st.button(f"🚀 Process {num_authors} Author(s) (Creates {total_wikipages} Wiki Pages)", type="primary"):
                    progress_bar = st.progress(0)
                    status_box = st.empty()
                    
                    total_ops = len(author_list)
                    success_count = 0
                    
                    for i, author_name in enumerate(author_list):
                        status_box.write(f"Processing **{author_name}** ({i+1}/{total_ops})...")
                        
                        # Prepare Content
                        p_author = f"Author:{author_name}"
                        p_cat_main = f"Category:{author_name}"
                        p_cat_works = f"Category:Text_of_works_by_{author_name.replace(' ', '_')}"
                        
                        txt_author = format_author_page(author_name, book_title, book_year, use_dyn)
                        txt_cat_main = format_author_cat_page(author_name)
                        txt_cat_works = format_works_cat_page(author_name)

                        try:
                            # --- A. Bahai.works Uploads ---
                            # 1. Author Page
                            upload_to_bahaiworks(p_author, txt_author, "Created Author page (Misc Tool)", check_exists=True)
                            
                            # 2. Main Category
                            upload_to_bahaiworks(p_cat_main, txt_cat_main, "Created Author Category", check_exists=True)
                            
                            # 3. Works Category
                            upload_to_bahaiworks(p_cat_works, txt_cat_works, "Created Works Category", check_exists=True)
                            
                            # --- B. Bahaidata Sync (NEW) ---
                            status_box.write(f"Syncing Bahaidata for **{author_name}**...")
                            qid, linked, link_msg = ensure_wikibase_author(author_name)
                            
                            if linked:
                                st.toast(f"✅ {author_name}: Pages created & Linked to {qid}")
                            else:
                                st.warning(f"Pages created, but Link failed for {qid}: {link_msg}")
                            
                            success_count += 1

                        except FileExistsError:
                            # Even if pages exist, we should still try to ensure the Link exists!
                            try:
                                qid, linked, link_msg = ensure_wikibase_author(author_name)
                                if linked:
                                    st.toast(f"Updated Link for existing author: {qid}")
                            except Exception as e_link:
                                st.error(f"Link Error on {author_name}: {e_link}")
                                
                        except Exception as e:
                            st.error(f"❌ Error on {author_name}: {e}")
                        
                        progress_bar.progress((i + 1) / total_ops)

                    status_box.success(f"✅ Process Complete! Processed {success_count} authors.")
                    st.balloons()

# --- TAB: AC MESSAGE ---
with tab_ac:
    st.header("AC Message")
    
    st.subheader("Copyright AC-Message Creator")
    st.info("Creates the /AC-Message subpage required for copyright-protected works.")
    
    col_b1, col_b2 = st.columns(2)
    
    with col_b1:
        bk_title = st.text_input("Book Title (Page Name)", placeholder="e.g. My_Book_Title")
        # Helper to suggest cover name if title is entered
        suggested_cover = f"{bk_title}.png" if bk_title else ""
        bk_cover = st.text_input("Cover Image Filename", value=suggested_cover, placeholder="e.g. My_Book_Title.png")
    
    with col_b2:
        if bk_title and bk_cover:
            target_page = f"{bk_title.strip()}/AC-Message"
            ac_content = format_ac_message(bk_title.strip(), bk_cover.strip())
            
            st.markdown(f"**Target:** `{target_page}`")
            st.code(ac_content, language="mediawiki")
            
            if st.button("🚀 Create AC-Message Page", type="primary"):
                try:
                    upload_to_bahaiworks(
                        target_page, 
                        ac_content, 
                        "Created AC-Message (Misc Tool)", 
                        check_exists=True
                    )
                    st.success(f"✅ Created {target_page}")
                except FileExistsError:
                    st.error(f"⚠️ Page '{target_page}' already exists.")
                except Exception as e:
                    st.error(f"Error: {e}")

# --- TAB: UPDATE AUTHOR PAGE ---
with tab_update_author:
    st.header("🔧 Update Author list")
    
    st.subheader("Update 'Authors' Index Page")
    st.info("Scans categories Authors-A through Authors-Z, formats the list, and updates the [[Authors]] page.")
    
    if st.button("🔄 Scan & Update [[Authors]]", type="primary"):
        status_box = st.empty()
        prog_bar = st.progress(0)
        
        full_wikitext = AUTHORS_PAGE_HEADER
        
        try:
            # Iterate A-Z
            letters = [chr(i) for i in range(ord('A'), ord('Z') + 1)]
            
            for i, letter in enumerate(letters):
                status_box.write(f"Scanning Category:Authors-{letter}...")
                
                # Fetch members via public API (faster, no auth needed for read)
                cat_url = "https://bahai.works/api.php"
                params = {
                    'action': 'query',
                    'list': 'categorymembers',
                    'cmtitle': f'Category:Authors-{letter}',
                    'format': 'json',
                    'cmlimit': 'max'
                }
                
                # Retrieve all pages in category
                members = []
                while True:
                    resp = requests.get(cat_url, params=params).json()
                    members.extend([p['title'] for p in resp.get('query', {}).get('categorymembers', [])])
                    if 'continue' not in resp:
                        break
                    params['cmcontinue'] = resp['continue']['cmcontinue']
                
                # Filter exclusions
                valid_members = [m for m in members if m not in EXCLUSION_LIST]
                
                # Only write header if we have content
                if valid_members:
                    full_wikitext += f"==== {letter} ====\n"
                    
                    for page_title in valid_members:
                        # Strip "Author:" prefix for the display name logic
                        clean_name = page_title.replace("Author:", "")
                        
                        # Use our robust parser
                        display_name = get_lastname_firstname(clean_name)
                        
                        full_wikitext += f"* [[{page_title}|{display_name}]]\n"
                    
                    full_wikitext += "\n\n"
                
                prog_bar.progress((i + 1) / 26)

            # Upload
            status_box.write("Uploading result...")
            
            # Using your existing uploader with overwrite protection DISABLED 
            # (because we WANT to update this specific index page)
            upload_to_bahaiworks(
                "Authors", 
                full_wikitext, 
                "Automated update of Authors index (Maintenance Tool)", 
                check_exists=False 
            )
            
            status_box.success("✅ [[Authors]] page has been updated!")
            st.balloons()
            
            with st.expander("View Generated Source"):
                st.code(full_wikitext, language="mediawiki")

        except Exception as e:
            status_box.error(f"Error: {e}")

# ==============================================================================
# TAB 4: MAINTENANCE (AUDIT)
# ==============================================================================
with tab_maintenance:
    st.header("🔧 Maintenance Audit")
    
    # ==========================================
    # 1. AUDIT LOGIC
    # ==========================================
    st.markdown("""
    **Goal:** Identify authors who have publications in Bahaidata but are missing the 
    corresponding dynamic code on their Bahai.works author page.
    """)

    def query_bahaidata_authors():
        endpoint = "https://query.bahaidata.org/sparql"
        
        # HEADERS: Critical for JSON response
        headers = {
            "User-Agent": "Bot BahaiWorks-Pipeline/1.0",
            "Accept": "application/sparql-results+json"
        }
        
        author_map = {}

        def run_query(sparql_query, is_chapter_query):
            try:
                r = requests.get(endpoint, params={'format': 'json', 'query': sparql_query}, headers=headers)
                r.raise_for_status()
                data = r.json()
                
                for row in data['results']['bindings']:
                    label = row['itemLabel']['value']
                    item_url = row['item']['value']
                    qid = item_url.split("/")[-1] 
                    
                    if label not in author_map:
                        page_title = None
                        url = row.get('sitelink', {}).get('value')
                        if url:
                            page_title = urllib.parse.unquote(url.split("bahai.works/")[-1]).replace("_", " ")

                        author_map[label] = {
                            "Author": label,
                            "QID": qid,  # Store it here
                            "Page Title": page_title,
                            "Has Chapters": False,
                            "Has Articles": False
                        }
                    
                    if is_chapter_query:
                        author_map[label]["Has Chapters"] = True
                    else:
                        author_map[label]["Has Articles"] = True
                        
            except Exception as e:
                st.error(f"Error running {'Chapter' if is_chapter_query else 'Article'} query: {e}")

        # Query 1: Chapters (P11 -> P9)
        q_chapters = """
        SELECT DISTINCT ?item ?itemLabel ?sitelink WHERE {
          ?item wdt:P11 ?target .
          ?target wdt:P9 ?anyBook .
          OPTIONAL {
            ?sitelink schema:about ?item .
            FILTER(CONTAINS(STR(?sitelink), "bahai.works"))
          }
          SERVICE wikibase:label { bd:serviceParam wikibase:language "[AUTO_LANGUAGE],en". }
        }
        """
        run_query(q_chapters, True)

        # Query 2: Articles (P11 -> P7)
        q_articles = """
        SELECT DISTINCT ?item ?itemLabel ?sitelink WHERE {
          ?item wdt:P11 ?target .
          ?target wdt:P7 ?anyIssue .
          OPTIONAL {
            ?sitelink schema:about ?item .
            FILTER(CONTAINS(STR(?sitelink), "bahai.works"))
          }
          SERVICE wikibase:label { bd:serviceParam wikibase:language "[AUTO_LANGUAGE],en". }
        }
        """
        run_query(q_articles, False)

        return pd.DataFrame(list(author_map.values()))

    # ==========================================
    # 2. INTERFACE & EXECUTION
    # ==========================================
    
    # --- A. Run Audit Button (Updates Session State) ---
    if st.button("🔎 Run Audit (SPARQL + Content Check)", type="primary"):
        with st.spinner("1/2 Querying Bahaidata..."):
            df_audit = query_bahaidata_authors()
            
        if df_audit.empty:
            st.success("No active authors found matching criteria.")
            # Clear previous results if any
            if "audit_missing" in st.session_state:
                del st.session_state["audit_missing"]
            if "audit_update" in st.session_state:
                del st.session_state["audit_update"]
        else:
            # --- B. Check Content ---
            with st.spinner("2/2 Verifying Page Content on Bahai.works..."):
                pages_to_check = df_audit[df_audit["Page Title"].notna()]["Page Title"].unique().tolist()
                
                content_map = {}
                chunk_size = 50
                api_url = "https://bahai.works/api.php"
                
                for i in range(0, len(pages_to_check), chunk_size):
                    chunk = pages_to_check[i:i+chunk_size]
                    params = {
                        "action": "query",
                        "titles": "|".join(chunk),
                        "prop": "revisions",
                        "rvprop": "content",
                        "format": "json"
                    }
                    try:
                        r = requests.get(api_url, params=params).json()
                        pages = r.get("query", {}).get("pages", {})
                        for pid, pdata in pages.items():
                            title = pdata['title']
                            if "revisions" in pdata:
                                content_map[title] = pdata["revisions"][0]["*"]
                            else:
                                content_map[title] = "" 
                    except:
                        pass
            
            # --- C. Categorize ---
            missing_pages = []
            needs_update = []

            for idx, row in df_audit.iterrows():
                p_title = row["Page Title"]
                
                if not p_title:
                    missing_pages.append({
                        "Author": row["Author"],
                        "QID": row["QID"],
                        "Has Chapters": row["Has Chapters"],
                        "Has Articles": row["Has Articles"]
                    })
                else:
                    txt = content_map.get(p_title, "")
                    issue_details = []
                    
                    # 1. Check Chapters
                    if row["Has Chapters"] and "getChaptersByAuthor" not in txt:
                        issue_details.append("Missing 'getChaptersByAuthor'")
                    
                    # 2. Check Articles (Lenient)
                    # Pass if AT LEAST ONE of the article modules exists
                    if row["Has Articles"]:
                        has_wo1 = "invoke:WorldOrder|" in txt
                        has_wo2 = "invoke:WorldOrder2|" in txt
                        if not (has_wo1 or has_wo2):
                             issue_details.append("Missing Article Templates")

                    if issue_details:
                        needs_update.append({
                            "Author": row["Author"],
                            "Page Title": p_title,
                            "Issues": ", ".join(issue_details),
                            "Has Chapters": row["Has Chapters"],
                            "Has Articles": row["Has Articles"]
                        })

            # Save to Session State (Persist across reruns)
            st.session_state["audit_missing"] = missing_pages
            st.session_state["audit_update"] = needs_update

    # --- D. Persistent Display Logic ---
    # This runs regardless of whether the "Run Audit" button was just clicked
    if "audit_missing" in st.session_state and "audit_update" in st.session_state:
        
        missing_pages = st.session_state["audit_missing"]
        needs_update = st.session_state["audit_update"]

        if not missing_pages and not needs_update:
            st.success("✅ Amazing! All authors are perfectly synced.")
        else:
            tab_missing, tab_fix = st.tabs([
                f"🚨 Missing Pages ({len(missing_pages)})", 
                f"🛠️ Needs Code Update ({len(needs_update)})"
            ])

            # TAB 1: MISSING PAGES
            with tab_missing:
                if not missing_pages:
                    st.success("No missing pages found!")
                else:
                    df_missing = pd.DataFrame(missing_pages)
                    st.dataframe(
                        df_missing,
                        hide_index=True,
                        width='stretch'
                    )

            # TAB 2: NEEDS UPDATE
            with tab_fix:
                if not needs_update:
                    st.success("All existing pages have correct code!")
                else:
                    df_upd = pd.DataFrame(needs_update)
                    
                    st.data_editor(
                        df_upd,
                        column_config={
                            "Page Title": st.column_config.LinkColumn("Page Link"),
                        },
                        disabled=["Author", "Issues", "Page Title", "Has Chapters", "Has Articles"],
                        hide_index=True,
                        width='stretch',
                        key="editor_update"
                    )

# ==============================================================================
# TAB 5: BAHAI.MEDIA IMAGES
# ==============================================================================
with tab_media:
    st.header("🖼️ American Baha'i Image Sync (Bahai.media)")
    st.info("Updates the Category indicator to 25 and creates the Category Talk page to mark images as completed.")
    
    MEDIA_API = "https://bahai.media/api.php"
    
    col_img1, col_img2 = st.columns(2)
    with col_img1:
        vol_num = st.text_input("Volume Number", value="6", placeholder="e.g. 6")
    with col_img2:
        issue_num = st.text_input("Issue Number (No)", placeholder="e.g. 7")
    
    if st.button("🚀 Process American Baha'i Issue", type="primary") and vol_num and issue_num:
        vol_num = vol_num.strip()
        issue_num = issue_num.strip()
        issue_padded = str(issue_num).zfill(2)
        
        cat_title = f"Category:AB Volume {vol_num} No {issue_num}"
        talk_title = f"Category talk:AB Volume {vol_num} No {issue_num}"
        
        status_box = st.empty()
        
        try:
            # --- 1. Update Category Page ---
            status_box.info(f"Fetching {cat_title} from bahai.media...")
            
            cat_text, err = fetch_wikitext(cat_title, api_url=MEDIA_API)
            
            if err and "does not exist" not in err:
                st.error(f"Error fetching Category: {err}")
            else:
                if not cat_text:
                    # If page doesn't exist at all, we can create it with defaults
                    cat_text = f"{{{{PublicationNav/AmericanBahaiIssue|{vol_num}|{issue_num}}}}}{{{{CatIndicator|0}}}}\n{{{{DEFAULTSORT:{issue_padded}}}}}\n[[Category:AB Volume {vol_num}|{issue_padded}]]"
                
                # Replace {{CatIndicator|X}} with {{CatIndicator|25}}
                new_cat_text = re.sub(r'\{\{CatIndicator\|\d+\}\}', '{{CatIndicator|25}}', cat_text, flags=re.IGNORECASE)
                
                if new_cat_text == cat_text and "{{CatIndicator|25}}" not in new_cat_text:
                    # Fallback if the tag was missing entirely
                    new_cat_text = cat_text + "\n{{CatIndicator|25}}"
                
                status_box.info(f"Updating {cat_title}...")
                upload_to_mediawiki(
                    title=cat_title,
                    content=new_cat_text,
                    summary="Updated CatIndicator to 25 (Images completed)",
                    api_url=MEDIA_API
                )
                st.success(f"✅ Updated `{cat_title}`")

            # --- 2. Create Talk Page ---
            status_box.info(f"Creating {talk_title}...")
            
            talk_text = """{{Catstatus
| all_images_present = Yes
| verify_image_info  = 
| verify_categories  = 
}}"""
            
            upload_to_mediawiki(
                title=talk_title,
                content=talk_text,
                summary="Marked all images present",
                api_url=MEDIA_API
            )
            st.success(f"✅ Created `{talk_title}`")
            
            status_box.success("🎉 All tasks completed successfully on bahai.media!")
            st.balloons()
            
        except Exception as e:
            st.error(f"❌ An error occurred: {e}")

# ==============================================================================
# TAB 6: FIX PAGE NUMBERING
# ==============================================================================
with tab_fix_pages:
    st.header("📄 Fix Page Numbering")
    st.info("Adjusts the displayed page number in {{page|...}} templates across all subpages of a given work. Roman numerals are ignored.")
    
    col_p1, col_p2 = st.columns(2)
    with col_p1:
        parent_title = st.text_input("Parent Page Title", placeholder="e.g. Foundations of World Unity")
    with col_p2:
        offset = st.number_input("Page Number Offset", value=0, step=1, help="Positive or negative integer to adjust the page numbers by.")
        
    if st.button("🚀 Process Pages", type="primary"):
        if not parent_title.strip():
            st.warning("Please enter a Parent Page Title.")
        elif offset == 0:
            st.warning("Offset is 0. No changes will be made.")
        else:
            # 1. Authenticate Session for Access-Controlled Pages
            session = requests.Session()
            try:
                get_csrf_token(session)
            except Exception as e:
                st.error(f"Authentication Failed: {e}")
                st.stop()

            api_url = "https://bahai.works/api.php"
            params = {
                "action": "query",
                "list": "allpages",
                "apprefix": f"{parent_title.strip()}/",
                "aplimit": "max",
                "format": "json"
            }
            
            with st.spinner("Fetching subpages..."):
                pages_to_process = []
                while True:
                    # Use the authenticated session here
                    resp = session.get(api_url, params=params).json()
                    pages_to_process.extend([p['title'] for p in resp.get('query', {}).get('allpages', [])])
                    if 'continue' not in resp:
                        break
                    params['apcontinue'] = resp['continue']['apcontinue']
                    
            if not pages_to_process:
                st.warning("No subpages found for that title.")
            else:
                progress_bar = st.progress(0)
                status_box = st.empty()
                
                success_count = 0
                for i, page_title in enumerate(pages_to_process):
                    status_box.write(f"Processing **{page_title}**...")
                    
                    # Pass the authenticated session to read access-controlled pages
                    text, err = fetch_wikitext(page_title, session=session)
                    if err:
                        st.error(f"Error fetching {page_title}: {err}")
                        continue
                        
                    if text and re.search(r'\{\{[pP]age\|', text):
                        
                        # Regex captures 3 groups: 1) {{page| 2) The number 3) The closing | or }
                        def replacer(match):
                            prefix = match.group(1)
                            current_num = int(match.group(2))
                            suffix = match.group(3)
                            new_num = current_num + offset
                            return f"{prefix}{new_num}{suffix}"
                            
                        # \d+ ensures we only match Arabic numerals, naturally ignoring Roman numerals
                        new_text = re.sub(r'(\{\{[pP]age\|)(\d+)(\||\})', replacer, text)
                        
                        if new_text != text:
                            try:
                                # Pass the authenticated session to upload
                                upload_to_bahaiworks(
                                    page_title, 
                                    new_text, 
                                    f"Adjusted {{page|...}} numbering by {offset} (Misc Tool)", 
                                    check_exists=False,
                                    session=session
                                )
                                success_count += 1
                            except Exception as e:
                                st.error(f"Error saving {page_title}: {e}")
                                
                    progress_bar.progress((i + 1) / len(pages_to_process))
                    
                status_box.success(f"✅ Complete! Updated templates on {success_count} pages.")
                if success_count > 0:
                    st.balloons()

# ==============================================================================
# TAB 7: PERIODICAL CATEGORIES
# ==============================================================================
with tab_periodicals:
    st.header("📰 Create Periodical Issue Categories")
    st.info("Batch create category pages for periodical issues on bahai.media (e.g., AB Volume X No Y).")
    
    MEDIA_API = "https://bahai.media/api.php"
    
    default_data = """AB Volume 1 (1 C, 7 F)
AB Volume 2 (1 C, 12 F)
AB Volume 3 (1 C, 12 F)
AB Volume 4 (1 C, 11 F)
AB Volume 5 (1 C, 12 F)
AB Volume 6 (1 C, 12 F)
AB Volume 7 (1 C, 12 F)
AB Volume 8 (1 C, 12 F)
AB Volume 9 (1 C, 19 F)
AB Volume 10 (1 C, 14 F)
AB Volume 11 (1 C, 12 F)
AB Volume 12 (1 C, 12 F)
AB Volume 13 (1 C, 12 F)
AB Volume 14 (1 C, 12 F)
AB Volume 15 (1 C, 12 F)
AB Volume 16 (1 C, 13 F)
AB Volume 17 (12 F)
AB Volume 18 (13 F)
AB Volume 19 (11 F)
AB Volume 20 (12 F)
AB Volume 21 (12 F)
AB Volume 22 (13 F)
AB Volume 23 (20 F)
AB Volume 24 (18 F)
AB Volume 25 (15 F)
AB Volume 26 (10 F)
AB Volume 27 (10 F)
AB Volume 28 (10 F)
AB Volume 29 (10 F)
AB Volume 30 (10 F)
AB Volume 31 (9 F)
AB Volume 32 (1 C, 10 F)"""
    
    col_per1, col_per2 = st.columns(2)
    with col_per1:
        raw_data = st.text_area("Volume Data List", value=default_data, height=300)
        pub_nav_template = st.text_input("PublicationNav Template", value="PublicationNav/AmericanBahaiIssue")
        cat_prefix = st.text_input("Category Prefix (e.g., 'AB Volume')", value="AB Volume")
        parent_cat_prefix = st.text_input("Parent Category Prefix", value="AB Volume")
        
    with col_per2:
        if st.button("🚀 Generate Categories on bahai.media", type="primary"):
            # Regex to extract Volume number and max 'F' issues
            volumes = []
            for line in raw_data.split('\n'):
                match = re.search(r'Volume\s+(\d+).*?(\d+)\s*F', line)
                if match:
                    volumes.append((int(match.group(1)), int(match.group(2))))
            
            if not volumes:
                st.error("Could not parse any volume data from the list.")
            else:
                total_issues = sum(v[1] for v in volumes)
                st.write(f"Found {len(volumes)} volumes containing {total_issues} total issues.")
                
                progress_bar = st.progress(0)
                status_box = st.empty()
                
                current_issue = 0
                success_count = 0
                
                for vol, max_issue in volumes:
                    for issue in range(1, max_issue + 1):
                        current_issue += 1
                        issue_padded = str(issue).zfill(2)
                        
                        cat_title = f"Category:{cat_prefix} {vol} No {issue}"
                        
                        # Build the exact Wikitext required
                        content = f"{{{{{pub_nav_template}|{vol}|{issue}}}}}{{{{CatIndicator|0}}}}\n"
                        content += f"{{{{DEFAULTSORT:{issue_padded}}}}}\n"
                        content += f"[[Category:{parent_cat_prefix} {vol}|{issue_padded}]]"
                        
                        status_box.write(f"Creating `{cat_title}`...")
                        
                        try:
                            # Correctly targeting bahai.media
                            upload_to_mediawiki(
                                title=cat_title,
                                content=content,
                                summary="Batch created periodical issue category (Misc Tool)",
                                api_url=MEDIA_API
                            )
                            success_count += 1
                        except Exception as e:
                            # Catching general exceptions since upload_to_mediawiki might not raise FileExistsError exactly like upload_to_bahaiworks
                            if "already exists" not in str(e).lower():
                                st.error(f"Error on {cat_title}: {e}")
                            
                        progress_bar.progress(current_issue / total_issues)
                        
                status_box.success(f"✅ Finished! Created/Verified {success_count} categories on bahai.media.")
                st.balloons()

# ==============================================================================
# TAB 8: WANTED CATEGORIES
# ==============================================================================
with tab_wanted_cats:
    st.header("📅 Auto-Create Missing Categories")
    st.info("Scans Special:WantedCategories to automatically create missing chronological and author categories.")
    
    target_wiki = st.radio("Target Wiki", ["bahai.media", "bahai.works"], index=0)
    TARGET_API = "https://bahai.media/api.php" if target_wiki == "bahai.media" else "https://bahai.works/api.php"
    
    if st.button("🔍 Scan Wanted Categories", type="primary"):
        with st.spinner(f"Scanning {target_wiki}..."):
            params = {
                "action": "query",
                "list": "querypage",
                "qppage": "Wantedcategories",
                "qplimit": "max",
                "format": "json"
            }
            
            PREFIX_MAP = {
                "Images from publications": "Pub-image-year",
                "Bahá’í World News Service": "Bwn-year",
                "The Bahá’í World": "Bw-year",
                "Star of the West": "Sw-year",
                "The American Bahá’í": "Ab-year",
                "Bahá'í News": "Bn-year",
                "Establishments of Local Spiritual Assemblies": "EstLSA",
                "Establishments of National Spiritual Assemblies": "EstNSA",
                "Summer schools": "SSch",
                "Winter schools": "WSch",
                "Teaching conferences": "Tc",
                "Establishments": "Est",
                "Houses of Worship": "How",
                "Wilmette Temple events": "WTEv",
                "Bahá’í holy places": "Bhp",
                "Births": "Brt",
                "Bahá’í World Center": "Bwc",
                "Conferences": "Cf",
                "Conventions": "Cv",
                "Deaths": "Dth",
                "Holy day celebrations": "Hdc",
                "Local Spiritual Assemblies": "LSAyear",
                "National Conventions": "Nc",
                "Publications": "Pb",
                "National Spiritual Assemblies": "NSAyear",
                "Teaching institutes": "Ti",
                "Wilmette Temple construction": "WTConst",
                "Audio talks": "AudT"
            }
            
            try:
                resp = requests.get(TARGET_API, params=params).json()
                wanted = resp.get("query", {}).get("querypage", {}).get("results", [])
                
                to_create = []
                unmatched_base_cats = []
                
                for item in wanted:
                    title = item["title"]
                    
                    # 1. Match Year Categories
                    year_match = re.match(r'^Category:(.*?) in (\d{4})$', title)
                    if year_match:
                        prefix, year = year_match.groups()
                        if prefix in PREFIX_MAP:
                            to_create.append({
                                "Title": title,
                                "Type": "Chronological (Year)",
                                "Content": f"{{{{{PREFIX_MAP[prefix]}|{year}}}}}"
                            })
                        continue
                        
                    # 2. Match Decade Categories
                    decade_match = re.match(r'^Category:(.*?) in the (\d{4})s$', title)
                    if decade_match:
                        prefix, decade = decade_match.groups()
                        if prefix in PREFIX_MAP:
                            to_create.append({
                                "Title": title,
                                "Type": "Chronological (Decade)",
                                "Content": f"{{{{{PREFIX_MAP[prefix]}|decade=yes|{decade}}}}}"
                            })
                        continue
                        
                    # 3. Match Author "Text of works by" Categories
                    works_match = re.match(r'^Category:Text of works by (.*)$', title)
                    if works_match:
                        author_name = works_match.group(1)
                        to_create.append({
                            "Title": title,
                            "Type": "Author Works",
                            "Content": format_works_cat_page(author_name)
                        })
                        continue
                        
                    # 4. Collect other categories to cross-reference with Author namespace
                    if title.startswith("Category:"):
                        base_name = title.replace("Category:", "")
                        unmatched_base_cats.append(base_name)
                
                # 5. Cross-reference unmatched categories to see if they are Authors
                if target_wiki == "bahai.works" and unmatched_base_cats:
                    # Check in chunks of 50 to respect API limits
                    for i in range(0, len(unmatched_base_cats), 50):
                        chunk = unmatched_base_cats[i:i+50]
                        author_titles = [f"Author:{name}" for name in chunk]
                        
                        check_params = {
                            "action": "query",
                            "titles": "|".join(author_titles),
                            "format": "json"
                        }
                        
                        try:
                            check_resp = requests.get(TARGET_API, params=check_params).json()
                            pages = check_resp.get("query", {}).get("pages", {})
                            
                            for page_id, page_info in pages.items():
                                if int(page_id) > 0:  # Page ID > 0 means the page exists!
                                    author_name = page_info["title"].replace("Author:", "")
                                    to_create.append({
                                        "Title": f"Category:{author_name}",
                                        "Type": "Author Base",
                                        "Content": format_author_cat_page(author_name)
                                    })
                        except Exception as e:
                            st.warning(f"Failed to cross-reference author pages: {e}")

                st.session_state["wanted_cats_to_create"] = to_create
                
            except Exception as e:
                st.error(f"Error fetching wanted categories: {e}")
                
    # Display results and execute
    if "wanted_cats_to_create" in st.session_state:
        to_create = st.session_state["wanted_cats_to_create"]
        
        if not to_create:
            st.success("No known missing categories found in Special:WantedCategories!")
        else:
            st.write(f"Found **{len(to_create)}** categories to create:")
            
            # Display nicely in a dataframe
            df = pd.DataFrame(to_create)
            st.dataframe(df, width='stretch', hide_index=True)
            
            if st.button("🚀 Batch Create Categories (Multi-threaded)", type="primary"):
                progress_bar = st.progress(0)
                status_box = st.empty()
                
                success_count = 0
                errors = []
                
                # 1. Create a single, shared session
                shared_session = requests.Session()
                
                try:
                    status_box.info("🔐 Authenticating session...")
                    # 2. Authenticate ONCE on the main thread
                    get_csrf_token(shared_session, api_url=TARGET_API)
                    
                    # Define the worker function for the thread pool
                    def process_category(cat):
                        try:
                            if target_wiki == "bahai.works":
                                upload_to_bahaiworks(
                                    title=cat["Title"],
                                    content=cat["Content"],
                                    summary="Auto-created category (Misc Tool)",
                                    check_exists=False,
                                    session=shared_session  # Pass the shared session!
                                )
                            else:
                                upload_to_mediawiki(
                                    title=cat["Title"],
                                    content=cat["Content"],
                                    summary="Auto-created category (Misc Tool)",
                                    api_url=TARGET_API,
                                    session=shared_session  # Pass the shared session!
                                )
                            return True, cat["Title"], None
                        except Exception as e:
                            return False, cat["Title"], str(e)

                    status_box.info(f"🚀 Launching threads... processing {len(to_create)} categories.")
                    
                    # 3. Execute concurrently
                    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as executor:
                        futures = {executor.submit(process_category, cat): cat for cat in to_create}
                        completed = 0
                        
                        for future in concurrent.futures.as_completed(futures):
                            success, title, err = future.result()
                            completed += 1
                            
                            if success:
                                success_count += 1
                            else:
                                errors.append(f"Error on {title}: {err}")
                                
                            progress_bar.progress(completed / len(to_create))
                            status_box.write(f"Processed {completed}/{len(to_create)}... (Latest: `{title}`)")
                            
                finally:
                    # Ensure the session is closed when done
                    shared_session.close()
                        
                # Display any errors that occurred in the threads
                if errors:
                    with st.expander("⚠️ View Errors"):
                        for err in errors:
                            st.error(err)
                            
                status_box.success(f"✅ Finished! Created {success_count} categories in record time.")
                if success_count > 0:
                    st.balloons()
                
                del st.session_state["wanted_cats_to_create"]

# ==============================================================================
# TAB 9: IMAGE MIGRATION (OVERWRITE, MOVE & NEW UPLOADS)
# ==============================================================================
with tab_5yp:
    st.header("🔄 Image Migration (Overwrite, Move & New Uploads)")
    st.info("Replaces generic page images with cropped versions, preserving manual categories. Handles multi-image pages by treating extras as new uploads.")
    
    MEDIA_API = "https://bahai.media/api.php"
    
    st.subheader("1. Configuration")
    col_cfg1, col_cfg2 = st.columns(2)
    with col_cfg1:
        local_folder = st.text_input("Local Folder Path (containing new .png and .txt files)", 
                                     value="/media/sarah/4TB/Projects/Bahai.works/English/3.Miscbahai/2.Institutions/BWC/images/")
        file_prefix = st.text_input("Old File Prefix", value="Five_Year_Plan_2001-2006_Page_")
    with col_cfg2:
        padding = st.number_input("Page Number Padding (e.g. 3 for '075')", value=3, min_value=1)
        exclude_cat = st.text_input("Category to Exclude (e.g. book name)", value="Five Year Plan 2001–2006 (book)")
    
    if st.button("🔍 Analyze Folder"):
        if not os.path.exists(local_folder):
            st.error("Directory does not exist.")
        else:
            with st.spinner("Analyzing folder and checking wiki for conflicts..."):
                txt_files = glob.glob(os.path.join(local_folder, "*.txt"))
                
                grouped_by_page = {}
                
                for txt_path in txt_files:
                    with open(txt_path, 'r', encoding='utf-8') as f:
                        content = f.read()
                        
                    match = re.search(r'pdfpage=(\d+)', content)
                    if match:
                        page_num = int(match.group(1))
                        
                        new_basename = os.path.basename(txt_path).replace('.txt', '.png')
                        new_filename = f"File:{new_basename}"
                        img_path = txt_path.replace('.txt', '.png')
                        
                        if page_num not in grouped_by_page:
                            grouped_by_page[page_num] = []
                            
                        grouped_by_page[page_num].append({
                            "new_filename": new_filename,
                            "content": content,
                            "img_path": img_path
                        })
                
                valid_mappings = {}
                conflicts = {}
                
                for page_num, items in grouped_by_page.items():
                    if len(items) == 1:
                        old_filename = f"File:{file_prefix}{str(page_num).zfill(padding)}.png"
                        valid_mappings[old_filename] = items[0]
                    else:
                        # For conflicts, dynamically check the API to see if -2.png, -3.png exist
                        for idx, item in enumerate(items):
                            suffix = "" if idx == 0 else f"-{idx+1}"
                            guess = f"File:{file_prefix}{str(page_num).zfill(padding)}{suffix}.png"
                            
                            try:
                                resp = requests.get(MEDIA_API, params={'action': 'query', 'titles': guess, 'format': 'json'}, timeout=10).json()
                                pages = resp.get('query', {}).get('pages', {})
                                # MediaWiki returns a negative pageid if the file does not exist
                                exists = not any(int(pid) < 0 for pid in pages)
                                item['guessed_old_name'] = guess if exists else ""
                            except Exception:
                                item['guessed_old_name'] = "" # Fallback to blank on network error
                                
                        conflicts[page_num] = items
                
                st.session_state["5yp_valid"] = valid_mappings
                st.session_state["5yp_conflicts"] = conflicts
                st.session_state["5yp_new_uploads"] = [] # Initialize new uploads queue
                
                st.success(f"Found {len(valid_mappings)} images ready to migrate. Found {len(conflicts)} pages with multiple images requiring manual mapping.")
            
    # --- CONFLICT RESOLUTION UI ---
    if st.session_state.get("5yp_conflicts"):
        st.warning("⚠️ Multiple images found for the same page. We checked the wiki for existing files. Blank fields will be treated as brand new uploads.")
        
        with st.form("conflict_resolution_form"):
            temp_resolutions = []
            
            for page_num, items in st.session_state["5yp_conflicts"].items():
                st.markdown(f"**Page {page_num}** ({len(items)} images)")
                
                for idx, item in enumerate(items):
                    user_old_name = st.text_input(
                        f"Old wiki filename for `{item['new_filename']}` (Blank = New Upload)", 
                        value=item.get('guessed_old_name', ''), 
                        key=f"conflict_{page_num}_{idx}"
                    )
                    temp_resolutions.append((user_old_name, item))
                    
            if st.form_submit_button("💾 Save Resolutions", type="primary"):
                for old_name, item in temp_resolutions:
                    if old_name.strip() == "":
                        st.session_state["5yp_new_uploads"].append(item)
                    else:
                        st.session_state["5yp_valid"][old_name.strip()] = item
                st.session_state["5yp_conflicts"] = {} 
                st.rerun()

    # --- EXECUTION UI ---
    if st.session_state.get("5yp_valid") is not None and not st.session_state.get("5yp_conflicts"):
        valid_mappings = st.session_state["5yp_valid"]
        new_uploads = st.session_state.get("5yp_new_uploads", [])
        
        st.subheader("2. Execute")
        st.info(f"✅ {len(valid_mappings)} images queued for Overwrite/Move. {len(new_uploads)} images queued as New Uploads.")
        
        with st.expander("View Queues"):
            if valid_mappings:
                st.markdown("**🔄 Overwrite & Move:**")
                for old, new_data in valid_mappings.items():
                    st.write(f"- `{old}` ➔ `{new_data['new_filename']}`")
            if new_uploads:
                st.markdown("**🆕 Brand New Uploads:**")
                for item in new_uploads:
                    st.write(f"- `{item['new_filename']}`")
                
        col_exec1, col_exec2 = st.columns(2)
        
        # --- DRY RUN BUTTON ---
        with col_exec1:
            if st.button("🧪 Run Test (Dry Run first few images)"):
                st.write("### Dry Run Results")
                shared_session = requests.Session()
                
                try:
                    # Test up to 2 overwrites and 1 new upload
                    test_moves = list(valid_mappings.items())[:2]
                    test_news = new_uploads[:1]
                    
                    for old_name, data in test_moves:
                        st.markdown(f"#### 🔄 Testing Overwrite/Move: `{old_name}`")
                        old_text, err = fetch_wikitext(old_name, session=shared_session, api_url=MEDIA_API)
                        
                        kept_cats = []
                        if old_text:
                            all_cats = re.findall(r'\[\[Category:.*?\]\]', old_text, re.IGNORECASE)
                            for cat in all_cats:
                                clean_cat = cat.replace("[[Category:", "").replace("]]", "").strip()
                                if clean_cat != "PNG files" and clean_cat != exclude_cat:
                                    kept_cats.append(cat)
                                    
                        new_wikitext = data['content'].strip()
                        if kept_cats:
                            new_wikitext += "\n\n" + "\n".join(kept_cats)
                            
                        st.write("**Categories Found & Kept:**", kept_cats if kept_cats else "*None*")
                        st.code(f"1. Upload binary to {old_name}\n2. Move {old_name} to {data['new_filename']}\n3. Save wikitext to {data['new_filename']}", language="text")
                        st.code(new_wikitext, language="mediawiki")
                        st.divider()

                    for data in test_news:
                        st.markdown(f"#### 🆕 Testing New Upload: `{data['new_filename']}`")
                        st.code(f"1. Upload binary to {data['new_filename']}\n2. Save wikitext to {data['new_filename']}", language="text")
                        st.code(data['content'].strip(), language="mediawiki")
                        st.divider()
                finally:
                    shared_session.close()

        # --- ACTUAL EXECUTION BUTTON ---
        with col_exec2:
            if st.button("🚀 Execute Migration (LIVE)", type="primary"):
                total = len(valid_mappings) + len(new_uploads)
                progress_bar = st.progress(0)
                status_box = st.empty()
                
                shared_session = requests.Session()
                try:
                    status_box.info("🔐 Authenticating session...")
                    get_csrf_token(shared_session, api_url=MEDIA_API)
                    
                    success_count = 0
                    current_idx = 0
                    
                    # 1. Process Overwrite/Moves
                    for old_name, data in valid_mappings.items():
                        current_idx += 1
                        status_box.write(f"Processing ({current_idx}/{total}): Overwriting `{old_name}`...")
                        
                        try:
                            old_text, err = fetch_wikitext(old_name, session=shared_session, api_url=MEDIA_API)
                            
                            kept_cats = []
                            if old_text:
                                all_cats = re.findall(r'\[\[Category:.*?\]\]', old_text, re.IGNORECASE)
                                for cat in all_cats:
                                    clean_cat = cat.replace("[[Category:", "").replace("]]", "").strip()
                                    if clean_cat != "PNG files" and clean_cat != exclude_cat:
                                        kept_cats.append(cat)
                            
                            new_wikitext = data['content'].strip()
                            if kept_cats:
                                new_wikitext += "\n\n" + "\n".join(kept_cats)
                                
                            upload_file_binary(
                                filename=old_name,
                                file_path=data['img_path'],
                                summary="Overwriting with cropped image prior to rename",
                                session=shared_session,
                                api_url=MEDIA_API
                            )
                            
                            base_new_filename = data['new_filename']
                            current_new_filename = base_new_filename
                            
                            moved = False
                            increment = 2
                            while not moved:
                                try:
                                    status_box.write(f"Moving to `{current_new_filename}`...")
                                    move_page(
                                        from_title=old_name,
                                        to_title=current_new_filename,
                                        reason="Renaming generic file to descriptive name",
                                        session=shared_session,
                                        api_url=MEDIA_API
                                    )
                                    moved = True
                                except Exception as e:
                                    err_str = str(e).lower()
                                    if "already exists" in err_str or "not valid" in err_str:
                                        name_part, ext = os.path.splitext(base_new_filename)
                                        current_new_filename = f"{name_part}-{increment}{ext}"
                                        increment += 1
                                        if increment > 20:
                                            raise Exception(f"Failed to find a unique filename after 20 tries for {base_new_filename}")
                                    else:
                                        raise e
                            
                            upload_to_mediawiki(
                                title=current_new_filename,
                                content=new_wikitext,
                                summary="Adding new file info and restoring manual categories",
                                session=shared_session,
                                api_url=MEDIA_API
                            )
                            success_count += 1
                        except Exception as e:
                            st.error(f"Error on {old_name}: {e}")
                            
                        progress_bar.progress(current_idx / total)

                    # 2. Process New Uploads
                    for data in new_uploads:
                        current_idx += 1
                        
                        base_new_filename = data['new_filename']
                        current_new_filename = base_new_filename
                        
                        # Check existence and auto-increment before uploading
                        increment = 2
                        while True:
                            exists = False
                            try:
                                resp = requests.get(MEDIA_API, params={'action': 'query', 'titles': current_new_filename, 'format': 'json'}, timeout=10).json()
                                pages = resp.get('query', {}).get('pages', {})
                                exists = not any(int(pid) < 0 for pid in pages)
                            except Exception:
                                pass # Fallback to trying upload if network fails
                                
                            if exists:
                                name_part, ext = os.path.splitext(base_new_filename)
                                current_new_filename = f"{name_part}-{increment}{ext}"
                                increment += 1
                                if increment > 20:
                                    raise Exception(f"Failed to find a unique filename after 20 tries for {base_new_filename}")
                            else:
                                break
                                
                        status_box.write(f"Processing ({current_idx}/{total}): New Upload `{current_new_filename}`...")
                        
                        try:
                            upload_file_binary(
                                filename=current_new_filename,
                                file_path=data['img_path'],
                                summary="Uploading new cropped image",
                                session=shared_session,
                                api_url=MEDIA_API
                            )
                            
                            upload_to_mediawiki(
                                title=current_new_filename,
                                content=data['content'].strip(),
                                summary="Adding file info",
                                session=shared_session,
                                api_url=MEDIA_API
                            )
                            success_count += 1
                        except Exception as e:
                            st.error(f"Error on {current_new_filename}: {e}")
                            
                        progress_bar.progress(current_idx / total)

                    # 2. Process New Uploads
                    for data in new_uploads:
                        current_idx += 1
                        status_box.write(f"Processing ({current_idx}/{total}): New Upload `{data['new_filename']}`...")
                        
                        try:
                            upload_file_binary(
                                filename=data['new_filename'],
                                file_path=data['img_path'],
                                summary="Uploading new cropped image",
                                session=shared_session,
                                api_url=MEDIA_API
                            )
                            
                            upload_to_mediawiki(
                                title=data['new_filename'],
                                content=data['content'].strip(),
                                summary="Adding file info",
                                session=shared_session,
                                api_url=MEDIA_API
                            )
                            success_count += 1
                        except Exception as e:
                            st.error(f"Error on {data['new_filename']}: {e}")
                            
                        progress_bar.progress(current_idx / total)
                        
                    status_box.success(f"✅ Migration complete! Successfully processed {success_count} images.")
                    st.balloons()
                    
                finally:
                    shared_session.close()

# ==============================================================================
# TAB 10: DUPLICATE FILES
# ==============================================================================
with tab_dups:
    st.header("🗂️ Resolve Duplicate Files (bahai.media)")
    st.info("Processes Special:ListDuplicatedFiles one group at a time. Deletes duplicate files and replaces them with redirects to the winning file.")
    
    MEDIA_API = "https://bahai.media/api.php"
    
    if st.button("🔍 Fetch / Refresh Duplicate Files List (Top 50)", type="primary"):
        with st.spinner("Fetching Special:ListDuplicatedFiles from bahai.media..."):
            url = "https://bahai.media/index.php?title=Special:ListDuplicatedFiles&limit=50&offset=0"
            headers = {"User-Agent": "BahaiWorksBot/1.0"}
            try:
                resp = requests.get(url, headers=headers, timeout=15)
                resp.raise_for_status()
                
                # Extract the first link in each <li> inside <ol class="special">
                matches = re.findall(r'<li><a href="/(File:[^"]+)"', resp.text)
                dup_titles = [urllib.parse.unquote(m).replace("_", " ") for m in matches]
                
                st.session_state["dup_queue"] = dup_titles
                st.session_state["dup_processed"] = set()
                st.session_state["dup_current_group"] = None
                st.session_state["dup_prev_winner"] = None
                st.session_state.pop("dup_selected_winner", None)
                st.session_state.pop("dup_group_initialized", None)
            except Exception as e:
                st.error(f"Error fetching duplicate list: {e}")

    if "dup_queue" in st.session_state:
        # Filter out any files we have already resolved or skipped in this session
        remaining_queue = [t for t in st.session_state["dup_queue"] if t not in st.session_state["dup_processed"]]
        
        if not remaining_queue:
            st.success("🎉 All duplicate files in the current batch have been processed!")
        else:
            st.caption(f"Remaining items in batch: **{len(remaining_queue)}**")
            seed_title = remaining_queue[0]
            
            # Prompt user to Process or Skip BEFORE loading the group via API (unless auto-loading after a resolve)
            if st.session_state.get("dup_current_group") is None:
                auto_load = st.session_state.pop("dup_auto_load", False)
                load_clicked = False
                
                if not auto_load:
                    st.markdown(f"### Next File: `{seed_title.replace('File:', '', 1)}`")
                    col_p1, col_p2, _ = st.columns([1, 1, 2])
                    
                    with col_p1:
                        load_clicked = st.button("📥 Load & Process", type="primary", width='stretch')
                    with col_p2:
                        if st.button("⏭️ Skip", width='stretch'):
                            st.session_state["dup_processed"].add(seed_title)
                            st.rerun()
                            
                if load_clicked or auto_load:
                    with st.spinner(f"Loading duplicate group for `{seed_title}`..."):
                        params = {
                            "action": "query",
                            "titles": seed_title,
                            "prop": "duplicatefiles|imageinfo",
                            "iiprop": "url",
                            "dflimit": "max",
                            "dflocalonly": 1,
                            "format": "json"
                        }
                        try:
                            resp = requests.get(MEDIA_API, params=params, timeout=10).json()
                            pages = resp.get("query", {}).get("pages", {})
                            
                            group_titles = [seed_title]
                            img_url = None
                            
                            for pid, pdata in pages.items():
                                if "imageinfo" in pdata:
                                    img_url = pdata["imageinfo"][0]["url"]
                                for df in pdata.get("duplicatefiles", []):
                                    dup_title = f"File:{df['name'].replace('_', ' ')}"
                                    if dup_title not in group_titles:
                                        group_titles.append(dup_title)
                            
                            # If only 1 file is found, it was already resolved or isn't a local duplicate
                            if len(group_titles) < 2:
                                st.session_state["dup_processed"].add(seed_title)
                                if auto_load:
                                    st.session_state["dup_auto_load"] = True
                                st.rerun()
                                
                            # Fetch Wikitext and Incoming Redirects for every file in the group
                            group_details = {}
                            for t in group_titles:
                                wt, _ = fetch_wikitext(t, api_url=MEDIA_API)
                                
                                r_params = {
                                    "action": "query",
                                    "titles": t,
                                    "prop": "redirects",
                                    "rdlimit": "max",
                                    "format": "json"
                                }
                                r_resp = requests.get(MEDIA_API, params=r_params, timeout=10).json()
                                r_pages = r_resp.get("query", {}).get("pages", {})
                                rds = []
                                for rpid, rpdata in r_pages.items():
                                    for rd in rpdata.get("redirects", []):
                                        rds.append(rd["title"])
                                        
                                group_details[t] = {
                                    "wikitext": wt or "",
                                    "redirects": rds
                                }
                                
                            # Fallback if seed title didn't return an image URL
                            if not img_url:
                                img_url = get_image_url(group_titles[0], api_url=MEDIA_API)
                                
                            st.session_state["dup_current_group"] = {
                                "titles": group_titles,
                                "img_url": img_url,
                                "details": group_details
                            }
                            st.session_state["dup_prev_winner"] = None
                            st.session_state.pop("dup_selected_winner", None)
                            st.session_state.pop("dup_group_initialized", None)
                            st.rerun()
                        except Exception as e:
                            st.error(f"Error loading group details: {e}")
                            st.stop()
                        
            group = st.session_state.get("dup_current_group")
            if group:
                col_top1, col_top2 = st.columns([3, 1])
                with col_top1:
                    if group["img_url"]:
                        st.image(group["img_url"], width=350)
                    else:
                        st.warning("Could not load image preview.")
                with col_top2:
                    if st.button("⏭️ Skip Group", width='stretch'):
                        for t in group["titles"]:
                            st.session_state["dup_processed"].add(t)
                        st.session_state["dup_current_group"] = None
                        st.session_state.pop("dup_selected_winner", None)
                        st.session_state.pop("dup_group_initialized", None)
                        st.rerun()
                        
                st.divider()
                st.subheader("1. File Pages Comparison")
                
                if "dup_group_initialized" not in st.session_state:
                    st.session_state["dup_group_initialized"] = True
                    st.session_state["dup_selected_winner"] = None
                    for idx, t in enumerate(group["titles"]):
                        st.session_state[f"dup_chk_{idx}"] = False
                        st.session_state[f"dup_wt_{idx}"] = group["details"][t]["wikitext"]
                    st.session_state["dup_new_name_input"] = ""

                def merge_winner_wikitext(winner_idx, group_data):
                    titles = group_data["titles"]
                    winner_title = titles[winner_idx]
                    winner_wt = group_data["details"][winner_title]["wikitext"]
                    
                    # 1. Collect and sort all {{bwn|X}} numbers across all files in the group
                    bwn_nums = set()
                    for t in titles:
                        wt = group_data["details"][t]["wikitext"]
                        for m in re.findall(r'\{\{bwn\|(\d+)\}\}', wt, flags=re.IGNORECASE):
                            bwn_nums.add(int(m))
                            
                    if len(bwn_nums) > 1:
                        sorted_bwn = "<br>".join([f"{{{{bwn|{n}}}}}" for n in sorted(bwn_nums)])
                        winner_wt = re.sub(
                            r'(\|\s*source\s*=\s*)\{\{bwn\|.*?\}\}(?:<br>\{\{bwn\|.*?\}\})*',
                            lambda m: f"{m.group(1)}{sorted_bwn}",
                            winner_wt,
                            flags=re.IGNORECASE
                        )
                        
                    # 2. Remove file-extension categories (JPG files, PNG files, etc.) and merge unique categories from losers
                    filetype_cat_pattern = re.compile(
                        r'^\[\[Category:\s*(?:JPG|JPEG|PNG|GIF|PDF|SVG|TIFF|WEBP)\s+files\s*(?:\|.*?)?\]\]\s*\n?',
                        flags=re.IGNORECASE | re.MULTILINE
                    )
                    winner_wt = filetype_cat_pattern.sub('', winner_wt).rstrip()
                    
                    existing_cats_lower = {
                        c.lower() for c in re.findall(r'\[\[Category:.*?\]\]', winner_wt, flags=re.IGNORECASE)
                    }
                    
                    extra_cats = []
                    for idx, t in enumerate(titles):
                        if idx == winner_idx:
                            continue
                        loser_wt = filetype_cat_pattern.sub('', group_data["details"][t]["wikitext"])
                        for cat in re.findall(r'\[\[Category:.*?\]\]', loser_wt, flags=re.IGNORECASE):
                            if cat.lower() not in existing_cats_lower:
                                existing_cats_lower.add(cat.lower())
                                extra_cats.append(cat)
                                
                    if extra_cats:
                        winner_wt += "\n" + "\n".join(extra_cats)
                        
                    return winner_wt

                def select_winner(selected_idx, group_data):
                    titles = group_data["titles"]
                    # Reset all text areas to original first
                    for idx, t in enumerate(titles):
                        st.session_state[f"dup_wt_{idx}"] = group_data["details"][t]["wikitext"]
                        
                    if st.session_state[f"dup_chk_{selected_idx}"]:
                        st.session_state["dup_selected_winner"] = titles[selected_idx]
                        for idx in range(len(titles)):
                            if idx != selected_idx:
                                st.session_state[f"dup_chk_{idx}"] = False
                        st.session_state[f"dup_wt_{selected_idx}"] = merge_winner_wikitext(selected_idx, group_data)
                    else:
                        st.session_state["dup_selected_winner"] = None

                for idx, t in enumerate(group["titles"]):
                    col_hdr, col_chk = st.columns([4, 1])
                    with col_hdr:
                        st.markdown(f"#### `{t.replace('File:', '', 1)}`")
                    with col_chk:
                        st.checkbox(
                            "Mark as winner",
                            key=f"dup_chk_{idx}",
                            on_change=select_winner,
                            args=(idx, group)
                        )
                    rds = group["details"][t]["redirects"]
                    if rds:
                        st.caption(f"**Incoming Redirects:** {', '.join([f'`{r.replace('File:', '', 1)}`' for r in rds])}")
                    
                    current_wt = st.session_state.get(f"dup_wt_{idx}", "")
                    line_count = max(current_wt.count("\n") + 1, 3)
                    dynamic_height = max(100, (line_count + 2) * 24)
                    
                    st.text_area(
                        f"Page Content for {t}",
                        key=f"dup_wt_{idx}",
                        height=dynamic_height,
                        label_visibility="collapsed"
                    )
                    
                st.divider()
                st.subheader("2. Resolution")
                
                winner = st.session_state.get("dup_selected_winner")
                
                # Separate base filename and extension (use first file's extension as placeholder until winner is chosen)
                ref_title = winner if winner else group["titles"][0]
                _, ext = os.path.splitext(ref_title.replace("File:", "", 1))
                
                col_fn1, col_fn2 = st.columns([4, 1])
                with col_fn1:
                    new_base_name = st.text_input("Final Filename (edit only if renaming)", key="dup_new_name_input")
                with col_fn2:
                    st.text_input("Extension", value=ext, disabled=True)
                    
                if not winner:
                    st.warning("Please mark one of the files above as the winner before resolving.")
                    
                if st.button("🚀 Resolve Duplicates", type="primary", disabled=(winner is None)):
                    winner_idx = group["titles"].index(winner)
                    final_wikitext = st.session_state[f"dup_wt_{winner_idx}"]
                    
                    new_base_clean = re.sub(r'^File:\s*', '', new_base_name.strip(), flags=re.IGNORECASE)
                    if new_base_clean:
                        final_title = f"File:{new_base_clean}{ext}"
                    else:
                        final_title = winner
                        
                    losers = [t for t in group["titles"] if t != winner]
                    
                    status_box = st.empty()
                    
                    # Pre-flight check if renaming
                    if final_title != winner:
                        status_box.info(f"Checking if `{final_title}` already exists...")
                        check_params = {
                            "action": "query",
                            "titles": final_title,
                            "format": "json"
                        }
                        try:
                            check_resp = requests.get(MEDIA_API, params=check_params, timeout=10).json()
                            pages = check_resp.get("query", {}).get("pages", {})
                            if any(int(pid) > 0 for pid in pages):
                                status_box.error(f"⚠️ A page or file named `{final_title.replace('File:', '', 1)}` already exists on bahai.media! Please choose a different name.")
                                st.stop()
                        except Exception as e:
                            status_box.error(f"❌ Error checking filename availability: {e}")
                            st.stop()
                            
                    shared_session = requests.Session()
                    
                    try:
                        status_box.info("🔐 Authenticating session...")
                        get_csrf_token(shared_session, api_url=MEDIA_API)
                        
                        # Step A: Move winning file if the name was changed
                        if final_title != winner:
                            status_box.info(f"Moving `{winner}` to `{final_title}`...")
                            move_page(
                                from_title=winner,
                                to_title=final_title,
                                reason="Renaming file during duplicate resolution",
                                session=shared_session,
                                api_url=MEDIA_API
                            )
                            
                        # Step B: Update Winner Content (ONLY if modified)
                        original_wt = group["details"][winner]["wikitext"]
                        if final_wikitext.strip() != original_wt.strip():
                            status_box.info(f"Updating content on `{final_title}`...")
                            upload_to_mediawiki(
                                title=final_title,
                                content=final_wikitext,
                                summary="Updated file information during duplicate resolution",
                                session=shared_session,
                                api_url=MEDIA_API
                            )
                            
                        # Step C: Delete losing files and recreate as redirects
                        redirect_text = f"#REDIRECT [[{final_title}]]"
                        for loser in losers:
                            status_box.info(f"Deleting duplicate `{loser}`...")
                            delete_page(
                                title=loser,
                                reason=f"Duplicate of [[{final_title}]]",
                                session=shared_session,
                                api_url=MEDIA_API
                            )
                            
                            status_box.info(f"Creating redirect on `{loser}`...")
                            upload_to_mediawiki(
                                title=loser,
                                content=redirect_text,
                                summary=f"Redirecting duplicate file to [[{final_title}]]",
                                session=shared_session,
                                api_url=MEDIA_API
                            )
                            
                        # Step D: Fix any incoming redirects to avoid double redirects
                        redirects_to_fix = []
                        for loser in losers:
                            redirects_to_fix.extend(group["details"][loser]["redirects"])
                        if final_title != winner:
                            redirects_to_fix.extend(group["details"][winner]["redirects"])
                            
                        for rd_title in set(redirects_to_fix):
                            if rd_title != final_title:
                                status_box.info(f"Updating incoming redirect `{rd_title}`...")
                                upload_to_mediawiki(
                                    title=rd_title,
                                    content=redirect_text,
                                    summary=f"Fixing double redirect to point to [[{final_title}]]",
                                    session=shared_session,
                                    api_url=MEDIA_API
                                )
                                
                        status_box.success(f"✅ Resolved! All duplicates now point to `{final_title}`.")
                        
                        # Mark all titles in this group as processed and auto-load the next group
                        for t in group["titles"]:
                            st.session_state["dup_processed"].add(t)
                        st.session_state["dup_current_group"] = None
                        st.session_state.pop("dup_selected_winner", None)
                        st.session_state.pop("dup_group_initialized", None)
                        st.session_state["dup_auto_load"] = True
                        st.rerun()
                        
                    except Exception as e:
                        st.error(f"❌ Error during resolution: {e}")
                    finally:
                        shared_session.close()

# ==============================================================================
# TAB 11: DOUBLE REDIRECTS
# ==============================================================================
with tab_double_redirects:
    st.header("🔀 Fix Double Redirects")
    st.info("Scans Special:DoubleRedirects on the selected wiki and updates them to point directly to the final target page.")

    dr_wiki = st.radio("Target Wiki", ["bahai.media", "bahai.works"], index=0, key="dr_wiki_radio")
    DR_API = "https://bahai.media/api.php" if dr_wiki == "bahai.media" else "https://bahai.works/api.php"

    if st.button("🔍 Scan Double Redirects", type="primary"):
        with st.spinner(f"Scanning {dr_wiki} for double redirects..."):
            params = {
                "action": "query",
                "list": "querypage",
                "qppage": "DoubleRedirects",
                "qplimit": "max",
                "format": "json"
            }
            try:
                resp = requests.get(DR_API, params=params, timeout=15).json()
                results = resp.get("query", {}).get("querypage", {}).get("results", [])
                
                if not results:
                    st.session_state["dr_list"] = []
                else:
                    titles = [item["title"] for item in results]
                    resolved_list = []
                    
                    # Resolve redirect chains in batches of 50 using the API's redirects=1 parameter
                    for i in range(0, len(titles), 50):
                        chunk = titles[i:i+50]
                        r_params = {
                            "action": "query",
                            "titles": "|".join(chunk),
                            "redirects": 1,
                            "format": "json"
                        }
                        r_resp = requests.get(DR_API, params=r_params, timeout=15).json()
                        redirects_data = r_resp.get("query", {}).get("redirects", [])
                        
                        # Build a map of step-by-step redirects: {from_title: (to_title, fragment)}
                        step_map = {}
                        for r in redirects_data:
                            step_map[r["from"]] = (r["to"], r.get("tofragment", ""))
                            
                        # Trace each starting title to its final destination
                        for start_title in chunk:
                            if start_title not in step_map:
                                continue
                                
                            first_target = step_map[start_title][0]
                            curr = start_title
                            frag = ""
                            visited = {curr}
                            
                            while curr in step_map:
                                next_node, next_frag = step_map[curr]
                                if next_frag:
                                    frag = next_frag
                                if next_node in visited:
                                    break  # Prevent infinite loops on circular redirects
                                visited.add(next_node)
                                curr = next_node
                                
                            final_target = f"{curr}#{frag}" if frag else curr
                            
                            if final_target != start_title and final_target != first_target:
                                resolved_list.append({
                                    "Redirect Page": start_title,
                                    "Current Target": first_target,
                                    "Final Target": final_target
                                })
                                
                    st.session_state["dr_list"] = resolved_list
                    st.session_state["dr_target_wiki"] = dr_wiki
                    st.session_state["dr_target_api"] = DR_API
            except Exception as e:
                st.error(f"Error scanning double redirects: {e}")

    if "dr_list" in st.session_state:
        dr_list = st.session_state["dr_list"]
        if not dr_list:
            st.success("🎉 No double redirects found!")
        else:
            st.write(f"Found **{len(dr_list)}** double redirect(s) on **{st.session_state.get('dr_target_wiki')}**:")
            st.dataframe(pd.DataFrame(dr_list), width='stretch', hide_index=True)

            if st.button("🚀 Fix All Double Redirects", type="primary"):
                active_wiki = st.session_state["dr_target_wiki"]
                active_api = st.session_state["dr_target_api"]
                
                progress_bar = st.progress(0)
                status_box = st.empty()
                shared_session = requests.Session()
                
                try:
                    status_box.info("🔐 Authenticating session...")
                    get_csrf_token(shared_session, api_url=active_api)
                    
                    success_count = 0
                    for i, item in enumerate(dr_list):
                        page_title = item["Redirect Page"]
                        final_target = item["Final Target"]
                        
                        status_box.write(f"Fixing ({i+1}/{len(dr_list)}): `{page_title}` ➔ `{final_target}`...")
                        
                        try:
                            old_text, _ = fetch_wikitext(page_title, session=shared_session, api_url=active_api)
                            
                            # Replace target inside existing #REDIRECT [[...]] to preserve any categories/templates
                            if old_text and re.search(r'#REDIRECT\s*\[\[.*?\]\]', old_text, flags=re.IGNORECASE):
                                new_text = re.sub(
                                    r'(#REDIRECT\s*\[\[).*?(\]\])',
                                    lambda m: f"{m.group(1)}{final_target}{m.group(2)}",
                                    old_text,
                                    count=1,
                                    flags=re.IGNORECASE
                                )
                            else:
                                new_text = f"#REDIRECT [[{final_target}]]"
                                
                            summary = f"Bot: Fixing double redirect to [[{final_target}]]"
                            
                            if active_wiki == "bahai.works":
                                upload_to_bahaiworks(
                                    title=page_title,
                                    content=new_text,
                                    summary=summary,
                                    check_exists=False,
                                    session=shared_session
                                )
                            else:
                                upload_to_mediawiki(
                                    title=page_title,
                                    content=new_text,
                                    summary=summary,
                                    api_url=active_api,
                                    session=shared_session
                                )
                            success_count += 1
                        except Exception as e:
                            st.error(f"Error fixing {page_title}: {e}")
                            
                        progress_bar.progress((i + 1) / len(dr_list))
                        
                    status_box.success(f"✅ Fixed {success_count}/{len(dr_list)} double redirects!")
                    if success_count > 0:
                        st.balloons()
                    del st.session_state["dr_list"]
                except Exception as e:
                    st.error(f"Authentication or execution failed: {e}")
                finally:
                    shared_session.close()

# ==============================================================================
# TAB 12: MODULE PUBLICATION DATES
# ==============================================================================
with tab_module_dates:
    st.header("📆 Populate Module Publication Dates")
    st.info("Scans periodical issue pages, extracts publication dates from the `{{header}}` template, and formats them for Lua modules (e.g., `Module:BahaiNews`).")

    col_md1, col_md2 = st.columns(2)
    with col_md1:
        page_pattern = st.text_input(
            "Page Title Pattern (use `{i}` for issue number)", 
            value="Bahá’í News/Issue {i}"
        )
        section_regex = st.text_input(
            "Extraction Regex (Group 1 = Date)", 
            value=r"\|\s*section\s*=\s*(?:Issue\s+\d+\s*[-–—]\s*)?([^\n|{}]+)",
            help="Extracts the date from the header's section parameter. By default, strips 'Issue X - ' if present."
        )
        target_module = st.text_input("Target Module Page", value="Module:BahaiNews")

    with col_md2:
        start_issue = st.number_input("Start Issue", min_value=1, value=1, step=1)
        end_issue = st.number_input("End Issue", min_value=1, value=714, step=1)
        lua_table_name = st.text_input("Lua Table Variable Name", value="publicationDate_map")

    if st.button("🔍 Scan Issues (Batch Fetch)", type="primary"):
        titles_map = {i: page_pattern.format(i=i) for i in range(start_issue, end_issue + 1)}
        all_titles = list(titles_map.values())
        
        progress_bar = st.progress(0)
        status_box = st.empty()
        
        extracted_data = []
        chunk_size = 50
        
        for idx in range(0, len(all_titles), chunk_size):
            chunk_titles = all_titles[idx:idx + chunk_size]
            status_box.write(f"Fetching pages {idx + 1} to {min(idx + chunk_size, len(all_titles))} of {len(all_titles)}...")
            
            batch_results = fetch_wikitext_batch(chunk_titles)
            
            for issue_num in range(start_issue + idx, min(start_issue + idx + chunk_size, end_issue + 1)):
                t = titles_map[issue_num]
                wt = batch_results.get(t) or batch_results.get(t.replace("_", " "))
                
                date_val = ""
                status = "Missing Page"
                if wt:
                    match = re.search(section_regex, wt, flags=re.IGNORECASE)
                    if match:
                        date_val = match.group(1).strip()
                        status = "OK"
                    else:
                        status = "Regex No Match"
                        
                extracted_data.append({
                    "Issue": issue_num,
                    "Page": t,
                    "Date": date_val,
                    "Status": status
                })
                
            progress_bar.progress(min((idx + chunk_size) / len(all_titles), 1.0))
            
        status_box.success(f"✅ Scanned {len(all_titles)} issues!")
        st.session_state["module_dates_data"] = extracted_data

    if "module_dates_data" in st.session_state:
        df_dates = pd.DataFrame(st.session_state["module_dates_data"])
        
        ok_count = len(df_dates[df_dates["Status"] == "OK"])
        missing_count = len(df_dates) - ok_count
        st.write(f"**Extracted:** {ok_count} | **Missing / Unmatched:** {missing_count}")
        
        edited_df = st.data_editor(
            df_dates,
            disabled=["Issue", "Page", "Status"],
            hide_index=True,
            width='stretch',
            key="module_dates_editor"
        )
        
        # Build preview of just the newly scanned/edited entries
        new_entries = {}
        for _, row in edited_df.iterrows():
            if str(row["Date"]).strip():
                new_entries[int(row["Issue"])] = str(row["Date"]).strip()

        preview_lines = [f"-- Preview of {len(new_entries)} scanned entries to merge into {lua_table_name}:"]
        for k in sorted(new_entries.keys()):
            safe_val = new_entries[k].replace('"', '\\"')
            preview_lines.append(f'\t[{k}]="{safe_val}",')
        
        with st.expander("📄 View Scanned Lua Entries (Preview)", expanded=True):
            st.code("\n".join(preview_lines), language="lua")
            
        if st.button(f"🚀 Merge & Update `{target_module}` on bahai.works", type="primary"):
            with st.spinner(f"Fetching `{target_module}` and merging entries..."):
                mod_text, err = fetch_wikitext(target_module)
                if err or not mod_text:
                    st.error(f"Could not fetch `{target_module}`: {err}")
                else:
                    # Find existing table definition in the Lua module
                    pattern = re.compile(
                        rf"(local\s+{re.escape(lua_table_name)}\s*=\s*\{{)(.*?)(\n\}})",
                        re.DOTALL
                    )
                    match = pattern.search(mod_text)
                    if not match:
                        st.error(f"Could not find `local {lua_table_name} = {{ ... }}` in `{target_module}`.")
                    else:
                        existing_body = match.group(2)
                        
                        # 1. Parse existing [num]="val" entries from the module
                        merged_map = {}
                        for m in re.finditer(r'\[(\d+)\]\s*=\s*"([^"]*)"', existing_body):
                            merged_map[int(m.group(1))] = m.group(2)
                            
                        # 2. Merge new entries on top of existing ones
                        merged_map.update(new_entries)
                        
                        # 3. Rebuild full sorted Lua table
                        full_lua_lines = [f"local {lua_table_name} = {{"]
                        for k in sorted(merged_map.keys()):
                            safe_date = merged_map[k].replace('"', '\\"')
                            full_lua_lines.append(f'\t[{k}]="{safe_date}",')
                        full_lua_lines.append("}")
                        full_lua_block = "\n".join(full_lua_lines)
                        
                        new_mod_text = pattern.sub(lambda _: full_lua_block, mod_text, count=1)
                        try:
                            upload_to_bahaiworks(
                                title=target_module,
                                content=new_mod_text,
                                summary=f"Updated {lua_table_name} ({len(new_entries)} issues merged)",
                                check_exists=False
                            )
                            st.success(f"✅ Successfully merged {len(new_entries)} issues into `{target_module}` (Total entries: {len(merged_map)})!")
                            st.balloons()
                        except Exception as e:
                            st.error(f"Error uploading `{target_module}`: {e}")
