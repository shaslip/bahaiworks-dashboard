import time

import pandas as pd
import requests
import streamlit as st
from dotenv import load_dotenv

from src.compilation_cleaner import (
    build_compact_diff_preview,
    build_unified_diff,
    discover_compilation_pages,
)
from src.correspondence_structurer import (
    ANTIPODES_PILOT_PAGE,
    ANTIPODES_ROOT,
    CORRESPONDENCE_PRESET_PREFIXES,
    SECONDARY_QUICK_FIX_TITLES,
    apply_secondary_quick_fixes,
    scan_correspondence_queue,
    transform_correspondence_queue,
)
from src.mediawiki_uploader import (
    fetch_wikitext_batch,
    get_csrf_token,
    upload_to_bahaiworks,
)

load_dotenv()

st.set_page_config(page_title="Correspondence Structurer", page_icon="📨", layout="wide")
st.title("📨 Correspondence Structurer (`=== Letter Dates ===` & `<ref>` Footnotes)")
st.caption(
    "Standardize chronological correspondence volumes (`Messages to the Antipodes/*`, `Unfolding Destiny/*`, etc.) on `bahai.works`: "
    "unscramble misplaced page blocks, convert letter dates into `=== Date [Recipient] ===` section anchors, "
    "migrate page-bottom `<sup>N</sup>` + `----` footnotes to inline `<ref>...</ref>` + `<references />` (including cross-subpage & multi-page spilled footnotes), "
    "rejoin mid-sentence page breaks, and restore missing opening `{{page|...}}` markers."
)

# ==============================================================================
# 1. TARGET SCOPE LOADER (AUTHENTICATED)
# ==============================================================================
st.subheader("1️⃣ Target Scope (Correspondence Volume or Pilot Page)")

col_mode, col_cfg = st.columns([1.3, 2.7])
with col_mode:
    scope_mode = st.radio(
        "Queue Preset",
        [
            "🧪 Pilot Page (`Messages to the Antipodes/1922`)",
            "📕 Full Volume: `Messages to the Antipodes/*` (41 subpages)",
            "📗 Full Volume: `Unfolding Destiny/*` (12 subpages)",
            "📙 Custom Correspondence Prefix",
            "📝 Explicit Page Titles",
        ],
    )


def _reset_cs_queue(titles: list[str]) -> None:
    deduped = list(dict.fromkeys(t.strip().replace("_", " ") for t in titles if t.strip()))
    st.session_state["cs_target_titles"] = deduped
    for k in ("cs_wikitext_cache", "cs_scan_rows", "cs_proposals", "cs_sec_proposals"):
        st.session_state.pop(k, None)


with col_cfg:
    if scope_mode.startswith("🧪"):
        st.info(
            "Loads **`Messages to the Antipodes/1922`** alone so you can inspect its unified diff, "
            "generated `#anchor` URLs, and upload/verify the pilot subpage on `bahai.works` before running the full 41-subpage queue."
        )
        if st.button("📥 Load Pilot Page (`1922`)", type="primary"):
            _reset_cs_queue([ANTIPODES_PILOT_PAGE])
            st.success(f"Loaded pilot page: `{ANTIPODES_PILOT_PAGE}`.")

    elif scope_mode.startswith("📕"):
        st.info(
            "Discovers all **41 subpages** under `Messages to the Antipodes/` (`1922`–`1957`, `Addendum`, "
            "`Introduction`, `Preface`, `Glossary`, `Index`) via authenticated MediaWiki `allpages` so cross-subpage "
            "footnotes (`24, 39, 45, 142`) and the `1939` ↔ `1957` page splice resolve together."
        )
        if st.button("📥 Discover & Load All `Messages to the Antipodes/*` Subpages", type="primary"):
            with st.spinner("Querying `Messages to the Antipodes/` subpages..."):
                try:
                    titles = discover_compilation_pages(prefixes=[f"{ANTIPODES_ROOT}/"], include_subpages=True)
                    _reset_cs_queue(titles)
                    st.success(f"Loaded {len(titles)} subpage(s) under `{ANTIPODES_ROOT}/`.")
                except Exception as e:
                    st.error(f"Discovery failed: {e}")

    elif scope_mode.startswith("📗"):
        st.info(
            "Discovers all **12 subpages** under `Unfolding Destiny/` (`The seeds are tended (1922-1944)`, "
            "`The Six Year Plan (1944-1950)`, `The Africa Plan (1950-1953)`, `The British role in the Ten Year Crusade`, "
            "`Letters to local Spiritual Assemblies`, `Excerpts from letters to individuals`, plus front/back matter) — "
            "converting all ~646 letter dates to `=== ... ===`, migrating per-page `*` / `**` / `***` footnotes to `<ref>`, "
            "and stripping raw DocAI running headers."
        )
        if st.button("📥 Discover & Load All `Unfolding Destiny/*` Subpages", type="primary"):
            with st.spinner("Querying `Unfolding Destiny/` subpages..."):
                try:
                    titles = discover_compilation_pages(prefixes=["Unfolding Destiny/"], include_subpages=True)
                    _reset_cs_queue(titles)
                    st.success(f"Loaded {len(titles)} subpage(s) under `Unfolding Destiny/`.")
                except Exception as e:
                    st.error(f"Discovery failed: {e}")

    elif scope_mode.startswith("📙"):
        chosen_prefs = st.multiselect(
            "Preset Correspondence Prefixes",
            options=CORRESPONDENCE_PRESET_PREFIXES,
            default=["Unfolding Destiny/"],
        )
        custom_pref = st.text_input(
            "Additional Custom Prefix (`apprefix`)",
            placeholder="e.g. Arohanui/ or Dawn of a New Day/",
        )
        if st.button("📥 Discover & Load Prefix Subpages", type="primary"):
            prefs = list(chosen_prefs)
            if custom_pref.strip():
                prefs.append(custom_pref.strip())
            with st.spinner(f"Discovering pages under {len(prefs)} prefix(es)..."):
                try:
                    titles = discover_compilation_pages(prefixes=prefs, include_subpages=True)
                    _reset_cs_queue(titles)
                    st.success(f"Loaded {len(titles)} subpage(s).")
                except Exception as e:
                    st.error(f"Prefix discovery failed: {e}")

    else:
        raw_titles = st.text_area(
            "Paste Page Titles (one per line)",
            height=110,
            placeholder="Messages to the Antipodes/1922\nMessages to the Antipodes/1923\nMessages to the Antipodes/1924",
        )
        if st.button("📥 Load Explicit Page Titles", type="primary"):
            _reset_cs_queue(raw_titles.splitlines())
            st.success(f"Loaded {len(st.session_state['cs_target_titles'])} page(s).")

target_titles: list[str] = st.session_state.get("cs_target_titles", [])
if target_titles:
    st.info(f"📋 **Active Queue:** `{len(target_titles)}` subpage(s) loaded.")

st.divider()


def _fetch_cs_wikitext(titles: list[str], force_refresh: bool = False) -> dict[str, str]:
    cache: dict[str, str] = st.session_state.get("cs_wikitext_cache", {})
    missing = titles if force_refresh else [t for t in titles if t not in cache]
    if missing:
        sess = requests.Session()
        try:
            get_csrf_token(sess)
            fetched = fetch_wikitext_batch(missing, session=sess)
            for t in missing:
                if t in fetched:
                    cache[t] = fetched[t]
        finally:
            sess.close()
        st.session_state["cs_wikitext_cache"] = cache
    return {t: cache[t] for t in titles if t in cache}


# ==============================================================================
# 2. THREE-TAB WORKFLOW
# ==============================================================================
tab_audit, tab_transform, tab_quickfix = st.tabs([
    "🔍 Tab 1: Volume Audit & Continuity Report",
    "⚙️ Tab 2: Standardize Headings & `<ref>` Footnotes (Diff, Anchors & Upload)",
    "🛠️ Tab 3: Secondary Quick-Fix Surgeon (`<p284>` & Wikitables)",
])

# ------------------------------------------------------------------------------
# TAB 1: VOLUME AUDIT & CONTINUITY REPORT
# ------------------------------------------------------------------------------
with tab_audit:
    st.subheader("🔍 Volume Audit & Footnote/Page Continuity Report")
    st.caption(
        "Fetches live wikitext in authenticated batches of 50 and reports `{{page}}` counts, missing opening "
        "`{{page|...}}` markers, bold/plain/misplaced-`h2` dates, `<sup>N</sup>` + `----` footnote blocks "
        "(including cross-subpage callouts), table balance, and out-of-order page splices."
    )

    c_a1, c_a2 = st.columns([1.2, 2.8])
    with c_a1:
        force_refetch = st.checkbox("Force live refetch from wiki", value=False, key="cs_force_refetch")
    with c_a2:
        run_audit = st.button("🔍 Audit Loaded Queue", type="primary", disabled=not target_titles)

    if run_audit:
        with st.spinner(f"Fetching & auditing {len(target_titles)} subpage(s)..."):
            wt_map = _fetch_cs_wikitext(target_titles, force_refresh=force_refetch)
            st.session_state["cs_scan_rows"] = scan_correspondence_queue(wt_map, ordered_titles=target_titles)

    scan_rows = st.session_state.get("cs_scan_rows")
    if scan_rows is not None:
        df_audit = pd.DataFrame(scan_rows)
        if df_audit.empty:
            st.warning("No pages returned from wiki.")
        else:
            m1, m2, m3, m4, m5, m6, m7 = st.columns(7)
            m1.metric("Subpages Audited", len(df_audit))
            m2.metric("Bold Dates", int(df_audit["bold"].sum()))
            m3.metric("Plain Dates", int(df_audit["plain"].sum()))
            m4.metric("Raw <sup>N</sup>", int(df_audit["sup"].sum()))
            m5.metric("Symbol * FNs", int(df_audit["ast_fn"].sum()) if "ast_fn" in df_audit else 0)
            m6.metric("---- Blocks", int(df_audit["hr"].sum()))
            m7.metric("Missing Open {{page}}", int((df_audit["Missing Open {{page}}"] == "Yes").sum()))

            scrambled = df_audit[df_audit["Page Order"] != "OK"]["Subpage"].tolist()
            if scrambled:
                st.warning(
                    f"⚠️ **Out-of-order `{{{{page|...}}}}` sequence detected on:** `{', '.join(scrambled)}` "
                    "(enable the **Unscramble `1939` ↔ `1957` / `Addendum` / `Index`** rule in Tab 2 to repair automatically)."
                )

            st.dataframe(df_audit, width="stretch", hide_index=True)
            st.download_button(
                "⬇️ Download Volume Audit CSV",
                data=df_audit.to_csv(index=False).encode("utf-8"),
                file_name="correspondence_volume_audit.csv",
                mime="text/csv",
            )


# ------------------------------------------------------------------------------
# TAB 2: STANDARDIZE HEADINGS & <ref> FOOTNOTES (DIFF, ANCHORS & UPLOAD)
# ------------------------------------------------------------------------------
with tab_transform:
    st.subheader("⚙️ Deterministic Correspondence Standardization (Zero LLM)")
    st.caption(
        "Transforms letter headers to `=== Date [Recipient] ===`, migrates `<sup>N</sup>` + `----` footnotes "
        "to inline `<ref>...</ref>` + `== Footnotes == / <references />`, rejoins mid-sentence page breaks, "
        "and enforces `{{page|...}}` / `{{header}}` / `<accesscontrol>` / `__NOTOC__` safety invariants."
    )

    rc1, rc2 = st.columns(2)
    with rc1:
        en_unscramble = st.checkbox(
            "0. Unscramble `Messages to the Antipodes` `1939` ↔ `1957` / `Addendum` / `Index` page blocks",
            value=True,
            key="cs_r_unscramble",
        )
        en_headings = st.checkbox(
            "1. Rule 1: Normalize `== Year ==` & convert bold/plain/`==` letter dates to `=== Date [Recipient] ===`",
            value=True,
            key="cs_r_headings",
        )
        en_footnotes = st.checkbox(
            "2. Rule 2: Migrate `<sup>N</sup>` + `----` footnotes to inline `<ref>...</ref>` & rejoin mid-sentence breaks",
            value=True,
            key="cs_r_footnotes",
        )
    with rc2:
        en_open_pg = st.checkbox(
            "3. Rule 3: Insert missing opening `{{page|N|file=...|page=...}}` markers above `== Year ==`",
            value=True,
            key="cs_r_open_pg",
        )
        en_tables = st.checkbox(
            "4. Rule 5: Verify `{| ... |}` wikitable balance & blank-line prose separation",
            value=True,
            key="cs_r_tables",
        )
        en_page_seams = st.checkbox(
            "5. Rule 6: Rejoin mid-paragraph `{{page|...}}` splits (premature `</blockquote>`, `\\n\\n` & `:` indents)",
            value=True,
            key="cs_r_page_seams",
        )
        auto_expand_antipodes_pool = st.checkbox(
            "Fetch full `Messages to the Antipodes/*` context in background when running partial subpage selection",
            value=True,
            help="Ensures cross-subpage footnotes (24, 39, 45, 142) still resolve even if you load a single year like 1926.",
            key="cs_auto_pool",
        )


    if st.button(
        "🔍 Preview Standardized Wikitext, Unified Diffs & Deep-Link Anchors",
        type="primary",
        disabled=not target_titles,
    ):
        with st.spinner(f"Running correspondence standardization across {len(target_titles)} subpage(s)..."):
            fetch_list = list(target_titles)
            if (
                auto_expand_antipodes_pool
                and any(t.startswith(f"{ANTIPODES_ROOT}/") for t in target_titles)
                and len(target_titles) < 40
            ):
                try:
                    sibs = discover_compilation_pages(prefixes=[f"{ANTIPODES_ROOT}/"], include_subpages=True)
                    fetch_list = list(dict.fromkeys(list(target_titles) + sibs))
                except Exception:
                    pass

            wt_map = _fetch_cs_wikitext(fetch_list, force_refresh=False)
            all_props = transform_correspondence_queue(
                wt_map,
                ordered_titles=fetch_list,
                enable_unscramble=en_unscramble,
                enable_footnotes=en_footnotes,
                enable_headings=en_headings,
                enable_opening_page=en_open_pg,
                enable_tables=en_tables,
                enable_page_seams=en_page_seams,
            )
            target_set = set(target_titles)
            st.session_state["cs_proposals"] = [p for p in all_props if p["Title"] in target_set]

    cs_props = st.session_state.get("cs_proposals")
    if cs_props is not None:
        if not cs_props:
            st.success("✅ All loaded subpages are already standardized — no changes needed!")
        else:
            tot_letters = sum(p["H3 Letters"] for p in cs_props)
            warn_cnt = sum(1 for p in cs_props if p["Warnings"])
            st.write(
                f"✅ **Proposed updates for `{len(cs_props)}` subpage(s)** "
                f"(`{tot_letters}` `=== Letter ===` anchors generated; `{warn_cnt}` page(s) with warnings)."
            )

            df_props = pd.DataFrame(cs_props)
            edited_props = st.data_editor(
                df_props.drop(columns=["_raw_wikitext", "_new_wikitext", "_summary", "_anchors"]),
                width="stretch",
                hide_index=True,
                disabled=[
                    "Title",
                    "H3 Letters",
                    "Changed Hunks",
                    "Fixes Applied",
                    "Warnings",
                    "Before (Preview)",
                    "After (Preview)",
                ],
                key="cs_props_editor",
            )

            with st.expander("🔎 Inspect Full Unified Diff, Final Wikitext & Deep-Link `#Anchor` URLs", expanded=True):
                prop_titles = [p["Title"] for p in cs_props]
                sel_title = st.selectbox("Select Subpage to Inspect", prop_titles, key="cs_diff_sel")
                sel_prop = next(p for p in cs_props if p["Title"] == sel_title)

                d_tab1, d_tab2, d_tab3 = st.tabs([
                    "📜 Unified Diff",
                    f"🔗 Generated Letter Anchors ({len(sel_prop['_anchors'])})",
                    "📄 Full Transformed Wikitext",
                ])
                with d_tab1:
                    udiff = build_unified_diff(
                        sel_prop["_raw_wikitext"], sel_prop["_new_wikitext"], title=sel_title, context_lines=3
                    )
                    st.code(udiff[:40000] if udiff else "(No text diff)", language="diff")
                with d_tab2:
                    if sel_prop["_anchors"]:
                        st.dataframe(pd.DataFrame(sel_prop["_anchors"]), width="stretch", hide_index=True)
                    else:
                        st.caption("No level-3 (`=== ... ===`) letter headings on this subpage.")
                with d_tab3:
                    st.code(sel_prop["_new_wikitext"][:40000], language="mediawiki")


            c_u1, c_u2 = st.columns([1.2, 2.8])
            with c_u1:
                rate_delay = st.number_input(
                    "Delay between uploads (sec)",
                    min_value=0.0,
                    max_value=5.0,
                    value=0.4,
                    step=0.1,
                    key="cs_rate_delay",
                )
            approved_idxs = edited_props[edited_props["Approve"] == True].index.tolist()
            with c_u2:
                st.write("")
                do_upload = st.button(
                    f"🚀 Upload {len(approved_idxs)} Approved Subpage(s) to Bahai.works",
                    type="primary",
                    disabled=not approved_idxs,
                )

            if do_upload:
                prog = st.progress(0)
                status = st.empty()
                sess = requests.Session()
                try:
                    get_csrf_token(sess)
                    ok_cnt = 0
                    errors: list[str] = []
                    for i, idx in enumerate(approved_idxs, 1):
                        item = cs_props[idx]
                        title = item["Title"]
                        status.write(f"Uploading ({i}/{len(approved_idxs)}): `{title}`...")
                        try:
                            upload_to_bahaiworks(
                                title=title,
                                content=item["_new_wikitext"],
                                summary=item["_summary"],
                                check_exists=False,
                                session=sess,
                            )
                            ok_cnt += 1
                            st.session_state.setdefault("cs_wikitext_cache", {})[title] = item["_new_wikitext"]
                            if rate_delay > 0 and i < len(approved_idxs):
                                time.sleep(rate_delay)
                        except Exception as e:
                            errors.append(f"{title}: {e}")
                        prog.progress(i / len(approved_idxs))

                    status.success(f"🎉 Uploaded {ok_cnt}/{len(approved_idxs)} standardized subpage(s) to Bahai.works!")
                    if errors:
                        with st.expander("⚠️ Upload Errors"):
                            for err in errors:
                                st.error(err)
                finally:
                    sess.close()



# ------------------------------------------------------------------------------
# TAB 3: SECONDARY QUICK-FIX SURGEON (<p284> & WIKITABLES)
# ------------------------------------------------------------------------------
with tab_quickfix:
    st.subheader("🛠️ Secondary Quick-Fix Surgeon (`<p284>` & Unclosed/Unpadded Wikitables)")
    st.caption(
        "Targeted preview & repair for stray literal `<pN>` page tags (e.g. `<p284>` on `MUHJ63-86/151/...`) "
        "and unclosed or unpadded `{| ... |}` wikitables across any `bahai.works` pages."
    )

    default_sec_text = "\n".join(SECONDARY_QUICK_FIX_TITLES)
    sec_raw_titles = st.text_area(
        "Target Pages for Secondary Quick-Fixes (one per line)",
        value=default_sec_text,
        height=95,
        key="cs_sec_titles_box",
    )
    sec_titles = [ln.strip().replace("_", " ") for ln in sec_raw_titles.splitlines() if ln.strip()]

    if st.button("🔍 Scan & Preview Secondary Quick-Fixes", type="primary", disabled=not sec_titles):
        with st.spinner(f"Fetching & scanning {len(sec_titles)} page(s)..."):
            sec_wt_map = _fetch_cs_wikitext(sec_titles, force_refresh=True)
            sec_props = []
            for t in sec_titles:
                raw_wt = sec_wt_map.get(t, "")
                if not raw_wt:
                    continue
                new_wt, notes, warns = apply_secondary_quick_fixes(t, raw_wt)
                if new_wt != raw_wt or warns:
                    diffs = build_compact_diff_preview(raw_wt, new_wt, max_items=6) if new_wt != raw_wt else []
                    summ = "; ".join(notes) or "Wikitable / page-tag syntax fix"
                    sec_props.append({
                        "Approve": bool(new_wt != raw_wt and not warns),
                        "Title": t,
                        "Fixes Applied": summ,
                        "Warnings": " | ".join(warns),
                        "Before (Preview)": " | ".join(f"L{d['line']}: {d['before']}" for d in diffs[:3]),
                        "After (Preview)": " | ".join(f"L{d['line']}: {d['after']}" for d in diffs[:3]),
                        "_raw_wikitext": raw_wt,
                        "_new_wikitext": new_wt,
                        "_summary": f"Bot/Dashboard: {summ}"[:245],
                    })
            st.session_state["cs_sec_proposals"] = sec_props

    sec_props = st.session_state.get("cs_sec_proposals")
    if sec_props is not None:
        if not sec_props:
            st.success("✅ No stray `<pN>` tags or broken wikitables found on the listed pages.")
        else:
            df_sec = pd.DataFrame(sec_props)
            ed_sec = st.data_editor(
                df_sec.drop(columns=["_raw_wikitext", "_new_wikitext", "_summary"]),
                width="stretch",
                hide_index=True,
                disabled=["Title", "Fixes Applied", "Warnings", "Before (Preview)", "After (Preview)"],
                key="cs_sec_editor",
            )
            sel_sec_t = st.selectbox("Inspect Unified Diff", [p["Title"] for p in sec_props], key="cs_sec_diff_sel")
            sel_sec_p = next(p for p in sec_props if p["Title"] == sel_sec_t)
            st.code(
                build_unified_diff(sel_sec_p["_raw_wikitext"], sel_sec_p["_new_wikitext"], title=sel_sec_t),
                language="diff",
            )

            app_sec = ed_sec[ed_sec["Approve"] == True].index.tolist()
            if st.button(
                f"🚀 Upload {len(app_sec)} Approved Quick-Fix Edit(s) to Bahai.works",
                type="primary",
                disabled=not app_sec,
            ):
                sess = requests.Session()
                try:
                    get_csrf_token(sess)
                    ok_s = 0
                    for idx in app_sec:
                        it = sec_props[idx]
                        upload_to_bahaiworks(
                            title=it["Title"],
                            content=it["_new_wikitext"],
                            summary=it["_summary"],
                            check_exists=False,
                            session=sess,
                        )
                        ok_s += 1
                    st.success(f"🎉 Uploaded {ok_s} quick-fix edit(s) to Bahai.works!")
                except Exception as e:
                    st.error(f"Quick-fix upload failed: {e}")
                finally:
                    sess.close()

