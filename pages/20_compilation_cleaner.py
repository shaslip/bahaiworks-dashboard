import concurrent.futures
import time

import pandas as pd
import requests
import streamlit as st
from dotenv import load_dotenv

from src.compilation_cleaner import (
    BENCHMARK_PAGES,
    EXTRA_COMPILATION_PREFIXES,
    TIER1_RULES,
    apply_surgical_patches_to_wikitext,
    build_compact_diff_preview,
    build_tier2_proposal_rows,
    build_unified_diff,
    cancel_compilation_batch_job,
    discover_compilation_pages,
    extract_tier2_windows,
    fetch_category_compilation_roots,
    is_pdf_wrapper_page,
    load_batch_job_registry,
    propose_compilation_llm_patches_packed,
    refresh_compilation_batch_job,
    run_tier1_cleanup,
    scan_wikitext_defects,
    submit_compilation_batch_job,
    validate_patch_safety,
)
from src.mediawiki_uploader import (
    fetch_wikitext_batch,
    get_csrf_token,
    upload_to_bahaiworks,
)

load_dotenv()

st.set_page_config(page_title="Compilation Cleaner", page_icon="📚", layout="wide")
st.title("📚 Compilation Cleaner & Citation Normalizer")
st.caption(
    "Audit and surgically repair formatting, OCR, and attribution defects across compilations on `bahai.works` "
    "(authenticated MediaWiki reads/writes + **Tier 1** deterministic regexes + **Tier 2** surgical Gemini `find` ➔ `replace` patching)."
)

# ==============================================================================
# 1. TARGET SCOPE LOADER (AUTHENTICATED)
# ==============================================================================
st.subheader("1️⃣ Target Scope (Compilations Inventory)")

col_mode, col_cfg = st.columns([1.2, 2.8])
with col_mode:
    scope_mode = st.radio(
        "Discovery Source",
        [
            "🧪 Dry-Run Benchmark (2 Pages)",
            "🗂️ Category:Compilations (+ Subpages)",
            "📑 Preset Roster & Custom Prefix",
            "📝 Explicit Page Titles",
        ],
    )
    skip_pdf_wrappers = st.checkbox(
        "Skip `<pdf>`-only root wrapper pages during scan",
        value=True,
        help="Skips root pages that only embed `<pdf>File:...</pdf>` so scanning focuses on `/Text` and chapter subpages.",
    )
    exclude_prefixes_raw = st.text_area(
        "Exclude Title Prefixes (one per line, optional)",
        height=68,
        placeholder="e.g. Unrestrained as the Wind",
        help="Any discovered page whose title starts with one of these prefixes is excluded from the queue.",
    )


def _reset_queue(titles: list[str]) -> None:
    excludes = [ln.strip().replace("_", " ").lower() for ln in exclude_prefixes_raw.splitlines() if ln.strip()]
    filtered = [
        t for t in dict.fromkeys(titles)
        if not any(t.lower().startswith(ex) for ex in excludes)
    ]
    st.session_state["cc_target_titles"] = filtered
    for k in ("cc_wikitext_cache", "cc_scan_rows", "cc_t1_proposals", "cc_t2_proposals"):
        st.session_state.pop(k, None)


with col_cfg:
    if scope_mode.startswith("🧪"):
        st.info(
            "Loads the two recommended dry-run benchmark pages:\n"
            "- `Unrestrained as the Wind/Interpersonal relationships`\n"
            "- `Lights of Guidance/Alcohol, Drugs And Tobacco`"
        )
        if st.button("📥 Load Benchmark Pages into Queue", type="primary"):
            _reset_queue(list(BENCHMARK_PAGES))
            st.success(f"Loaded {len(BENCHMARK_PAGES)} benchmark pages.")

    elif scope_mode.startswith("🗂️"):
        if st.button("🔄 Fetch `Category:Compilations` Roots (Authenticated)"):
            with st.spinner("Querying Category:Compilations..."):
                try:
                    roots = fetch_category_compilation_roots()
                    st.session_state["cc_cat_roots"] = roots
                    st.success(f"Found {len(roots)} root compilation(s) in Category:Compilations.")
                except Exception as e:
                    st.error(f"Failed to query Category:Compilations: {e}")

        cat_roots = st.session_state.get("cc_cat_roots", [])
        selected_roots = st.multiselect(
            "Select Compilation Root(s) to Expand",
            options=cat_roots,
            default=[],
            placeholder="Fetch roots above, then pick 1+ compilations (or leave empty to expand all)",
        )
        include_subs = st.checkbox("Expand all subpages (`Root/...`)", value=True, key="cc_cat_subs")
        if st.button("📥 Expand & Load Selected Category Roots", type="primary", disabled=not cat_roots):
            roots_to_expand = selected_roots or cat_roots
            with st.spinner(f"Expanding {len(roots_to_expand)} compilation root(s)..."):
                try:
                    titles = discover_compilation_pages(root_titles=roots_to_expand, include_subpages=include_subs)
                    _reset_queue(titles)
                    st.success(f"Discovered {len(titles)} candidate page(s).")
                except Exception as e:
                    st.error(f"Discovery failed: {e}")

    elif scope_mode.startswith("📑"):
        chosen_presets = st.multiselect(
            "Preset Compilation Prefixes",
            options=EXTRA_COMPILATION_PREFIXES,
            default=["Unrestrained as the Wind/"],
        )
        custom_prefix = st.text_input(
            "Additional Custom Prefix (`apprefix`)",
            placeholder="e.g. Lights of Guidance/",
        )
        if st.button("📥 Expand Preset & Custom Prefixes", type="primary"):
            prefs = list(chosen_presets)
            if custom_prefix.strip():
                prefs.append(custom_prefix.strip())
            with st.spinner(f"Discovering pages under {len(prefs)} prefix(es)..."):
                try:
                    titles = discover_compilation_pages(prefixes=prefs, include_subpages=True)
                    _reset_queue(titles)
                    st.success(f"Discovered {len(titles)} candidate page(s).")
                except Exception as e:
                    st.error(f"Prefix discovery failed: {e}")

    else:
        raw_titles = st.text_area(
            "Paste Page Titles (one per line)",
            height=110,
            placeholder="Unrestrained as the Wind/Interpersonal relationships\nLights of Guidance/Alcohol, Drugs And Tobacco",
        )
        if st.button("📥 Load Explicit Titles", type="primary"):
            titles = [ln.strip().replace("_", " ") for ln in raw_titles.splitlines() if ln.strip()]
            _reset_queue(titles)
            st.success(f"Loaded {len(st.session_state['cc_target_titles'])} page(s).")

target_titles: list[str] = st.session_state.get("cc_target_titles", [])
if target_titles:
    st.info(f"📋 **Active Queue:** `{len(target_titles)}` page(s) loaded.")

st.divider()


def _fetch_queue_wikitext(titles: list[str], force_refresh: bool = False) -> dict[str, str]:
    cache: dict[str, str] = st.session_state.get("cc_wikitext_cache", {})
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
        st.session_state["cc_wikitext_cache"] = cache
    return {t: cache[t] for t in titles if t in cache}


# ==============================================================================
# 2. THREE-TAB WORKFLOW
# ==============================================================================
tab_scan, tab_tier1, tab_tier2 = st.tabs([
    "🔍 Tab 1: Compilation Scanner & Defect Report",
    "🤖 Tab 2: Tier 1 — Deterministic Cleanup (Batch Diff & Apply)",
    "🧠 Tab 3: Tier 2 — Surgical LLM Patcher (`Ibid.`, Citations & OCR)",
])

# ------------------------------------------------------------------------------
# TAB 1: COMPILATION SCANNER & DEFECT REPORT
# ------------------------------------------------------------------------------
with tab_scan:
    st.subheader("🔍 Compilation Scanner & Defect Report")
    st.caption(
        "Fetches live wikitext in authenticated batches of 50, runs all Tier 1 & Tier 2 detectors, "
        "and produces a sortable audit report with CSV export."
    )

    c_sc1, c_sc2 = st.columns([1.2, 2.8])
    with c_sc1:
        force_refetch = st.checkbox("Force live refetch from wiki", value=False, key="cc_force_refetch")
    with c_sc2:
        run_scan = st.button("🔍 Scan Loaded Queue", type="primary", disabled=not target_titles)

    if run_scan:
        with st.spinner(f"Fetching & scanning {len(target_titles)} page(s)..."):
            wt_map = _fetch_queue_wikitext(target_titles, force_refresh=force_refetch)
            rows = []
            skipped_pdfs = 0
            for t in target_titles:
                wt = wt_map.get(t, "")
                if not wt:
                    continue
                if skip_pdf_wrappers and is_pdf_wrapper_page(wt):
                    skipped_pdfs += 1
                    continue
                counts = scan_wikitext_defects(wt)
                rows.append({"Title": t, "Chars": len(wt), **counts})
            st.session_state["cc_scan_rows"] = rows
            st.session_state["cc_skipped_pdfs"] = skipped_pdfs

    scan_rows = st.session_state.get("cc_scan_rows")
    if scan_rows is not None:
        skipped_pdfs = st.session_state.get("cc_skipped_pdfs", 0)
        df_scan = pd.DataFrame(scan_rows)
        if df_scan.empty:
            st.warning(f"No prose pages scanned (skipped {skipped_pdfs} `<pdf>` wrapper page(s)).")
        else:
            df_scan = df_scan.sort_values(by="total_defects", ascending=False).reset_index(drop=True)
            m1, m2, m3, m4, m5, m6 = st.columns(6)
            m1.metric("Pages Scanned", len(df_scan))
            m2.metric("Mid-Quote Headers", int(df_scan["mid_quote_headers"].sum()))
            m3.metric("Mid-Para Page Splits", int(df_scan["mid_para_page_splits"].sum()) if "mid_para_page_splits" in df_scan else 0)
            m4.metric("Broken Hyphens", int(df_scan["broken_hyphens"].sum()))
            m5.metric("Hard Wraps", int(df_scan["hard_wraps"].sum()))
            m6.metric("Ibid. Citations", int(df_scan["ibid_count"].sum()))
            if skipped_pdfs:
                st.caption(f"Skipped `{skipped_pdfs}` `<pdf>`-only root wrapper page(s).")

            st.dataframe(df_scan, width="stretch", hide_index=True)

            csv_bytes = df_scan.to_csv(index=False).encode("utf-8")
            st.download_button(
                "⬇️ Download Audit Report CSV",
                data=csv_bytes,
                file_name="compilation_defect_report.csv",
                mime="text/csv",
            )


# ------------------------------------------------------------------------------
# TAB 2: TIER 1 DETERMINISTIC CLEANUP (BATCH DIFF & APPLY)
# ------------------------------------------------------------------------------
with tab_tier1:
    st.subheader("🤖 Tier 1: Deterministic Cleanup (Zero LLM)")
    st.caption(
        "Toggle individual deterministic rules, inspect compact and unified line-by-line diffs, "
        "and upload approved edits via authenticated `upload_to_bahaiworks()`."
    )

    enabled_t1: list[str] = []
    r_cols = st.columns(2)
    for idx, (rule_key, (rule_label, _)) in enumerate(TIER1_RULES.items()):
        default_on = rule_key not in ("unwrap_hard_newlines", "fix_malformed_templates")
        with r_cols[idx % 2]:
            if st.checkbox(rule_label, value=default_on, key=f"cc_t1_rule_{rule_key}"):
                enabled_t1.append(rule_key)

    if st.button(
        "🔍 Preview Tier 1 Diffs on Loaded Queue",
        type="primary",
        disabled=(not target_titles or not enabled_t1),
    ):
        with st.spinner(f"Running Tier 1 rules on {len(target_titles)} page(s)..."):
            wt_map = _fetch_queue_wikitext(target_titles, force_refresh=False)
            proposals = []
            for t in target_titles:
                raw_wt = wt_map.get(t, "")
                if not raw_wt or (skip_pdf_wrappers and is_pdf_wrapper_page(raw_wt)):
                    continue
                new_wt, notes, _ = run_tier1_cleanup(raw_wt, enabled_t1)
                if new_wt != raw_wt:
                    diffs = build_compact_diff_preview(raw_wt, new_wt, max_items=6)
                    proposals.append({
                        "Approve": True,
                        "Title": t,
                        "Fixes Applied": "; ".join(notes),
                        "Changed Hunks": len(diffs),
                        "Before (Preview)": " | ".join(f"L{d['line']}: {d['before']}" for d in diffs[:3]),
                        "After (Preview)": " | ".join(f"L{d['line']}: {d['after']}" for d in diffs[:3]),
                        "_raw_wikitext": raw_wt,
                        "_new_wikitext": new_wt,
                        "_summary": f"Bot/Dashboard: {'; '.join(notes)}",
                    })
            st.session_state["cc_t1_proposals"] = proposals

    t1_props = st.session_state.get("cc_t1_proposals")
    if t1_props is not None:
        if not t1_props:
            st.success("✅ No Tier 1 deterministic changes needed on the loaded queue.")
        else:
            st.write(f"✅ **Tier 1 proposed edits for `{len(t1_props)}` page(s).**")
            df_t1 = pd.DataFrame(t1_props)
            edited_t1 = st.data_editor(
                df_t1.drop(columns=["_raw_wikitext", "_new_wikitext", "_summary"]),
                width="stretch",
                hide_index=True,
                disabled=["Title", "Fixes Applied", "Changed Hunks", "Before (Preview)", "After (Preview)"],
                key="cc_t1_editor",
            )

            with st.expander("🔎 Inspect Full Unified Diff per Page", expanded=False):
                diff_titles = [p["Title"] for p in t1_props]
                chosen_diff_title = st.selectbox("Select Page to Inspect Diff", diff_titles, key="cc_t1_diff_sel")
                chosen_prop = next(p for p in t1_props if p["Title"] == chosen_diff_title)
                udiff = build_unified_diff(
                    chosen_prop["_raw_wikitext"], chosen_prop["_new_wikitext"], title=chosen_diff_title
                )
                st.code(udiff[:25000], language="diff")

            c_up1, c_up2 = st.columns([1.2, 2.8])
            with c_up1:
                rate_delay = st.number_input("Delay between uploads (sec)", min_value=0.0, max_value=5.0, value=0.4, step=0.1)
            approved_t1 = edited_t1[edited_t1["Approve"] == True].index.tolist()
            with c_up2:
                st.write("")
                do_upload_t1 = st.button(
                    f"🚀 Upload {len(approved_t1)} Approved Tier 1 Edit(s) to Bahai.works",
                    type="primary",
                    disabled=not approved_t1,
                )

            if do_upload_t1:
                prog = st.progress(0)
                status = st.empty()
                sess = requests.Session()
                try:
                    get_csrf_token(sess)
                    ok_cnt = 0
                    errors = []
                    for i, idx in enumerate(approved_t1, 1):
                        item = t1_props[idx]
                        title = item["Title"]
                        status.write(f"Uploading ({i}/{len(approved_t1)}): `{title}`...")
                        try:
                            upload_to_bahaiworks(
                                title=title,
                                content=item["_new_wikitext"],
                                summary=item["_summary"],
                                check_exists=False,
                                session=sess,
                            )
                            ok_cnt += 1
                            st.session_state.setdefault("cc_wikitext_cache", {})[title] = item["_new_wikitext"]
                            if rate_delay > 0 and i < len(approved_t1):
                                time.sleep(rate_delay)
                        except Exception as e:
                            errors.append(f"{title}: {e}")
                        prog.progress(i / len(approved_t1))

                    status.success(f"🎉 Uploaded {ok_cnt}/{len(approved_t1)} Tier 1 edit(s) to Bahai.works!")
                    if errors:
                        with st.expander("⚠️ Upload Errors"):
                            for err in errors:
                                st.error(err)
                finally:
                    sess.close()


# ------------------------------------------------------------------------------
# TAB 3: TIER 2 SURGICAL LLM PATCHER (IBID., CITATIONS & OCR)
# ------------------------------------------------------------------------------
with tab_tier2:
    st.subheader("🧠 Tier 2: Surgical LLM Patcher (`find` ➔ `replace`)")
    st.caption(
        "Packs targeted local windows (including 1–3 preceding citation lines for `Ibid.`) into batched Gemini calls. "
        "Enforces `wikitext.count(find) == 1` and `{{page|...}}` immutability before any edit is applied."
    )

    c_cat, c_ibid, c_cit = st.columns([1.3, 1.5, 1.2])
    with c_cat:
        t2_categories = st.multiselect(
            "Target Defect Categories",
            options=["ibid", "citation_format", "ocr_punctuation", "fused_page_word"],
            default=["ibid", "citation_format", "ocr_punctuation", "fused_page_word"],
            format_func=lambda k: {
                "ibid": "Ibid. Resolution",
                "citation_format": "Inconsistent Citation Formatting",
                "ocr_punctuation": "OCR Punctuation Suspects",
                "fused_page_word": "Letter-Fused word{{page}}word",
            }[k],
        )
    with c_ibid:
        ibid_choice = st.radio(
            "`Ibid.` Resolution Mode",
            [
                "Preserve `Ibid.` via template (`{{ibid|...}}`)",
                "Expand `Ibid.` explicitly inline",
            ],
            index=0,
        )
        ibid_mode = "inline" if ibid_choice.startswith("Expand") else "template"
        ibid_template = st.text_input(
            "`Ibid.` Template Format (used when preserving `Ibid.`)",
            value="{{ibid|RESOLVED_SOURCE}}",
            disabled=(ibid_mode == "inline"),
        )
    with c_cit:
        citation_style = st.selectbox(
            "Target Citation Line Style",
            options=[":''...''", ":(...)"],
            index=0,
            help="Standard format for unindented citation lines on the same compilation.",
        )

    t2_exec_mode = st.radio(
        "Execution Mode",
        [
            "⚡ Interactive (Fast, standard pricing)",
            "💸 Async Gemini Batch API (50% Off — submit now, poll & load results when done)",
        ],
        horizontal=True,
        key="cc_t2_exec_mode",
    )
    use_async_batch = t2_exec_mode.startswith("💸")

    if not use_async_batch:
        c_lim1, c_lim2, c_lim3 = st.columns(3)
        with c_lim1:
            t2_page_limit = st.number_input("Max Pages to Inspect", min_value=1, max_value=200, value=min(20, max(1, len(target_titles))))
        with c_lim2:
            t2_win_per_page = st.number_input("Max Windows per Page", min_value=1, max_value=250, value=100)
        with c_lim3:
            t2_pack_size = st.slider("Windows Packed per Gemini Call", min_value=1, max_value=12, value=5)
    else:
        c_lim2, c_lim3 = st.columns(2)
        with c_lim2:
            t2_win_per_page = st.number_input("Max Windows per Page", min_value=1, max_value=250, value=100)
        with c_lim3:
            t2_pack_size = st.slider("Windows Packed per Batch Request", min_value=1, max_value=12, value=5)
        st.caption(f"Async Batch mode submits **all `{len(target_titles)}` page(s)** in the active queue (no page cap).")

    def _prepare_tier2_windows(batch_titles: list[str]) -> tuple[list[dict], dict[str, str]]:
        wt_map = _fetch_queue_wikitext(batch_titles, force_refresh=False)
        prepared: list[dict] = []
        next_id = 0
        for t in batch_titles:
            raw_wt = wt_map.get(t, "")
            if not raw_wt or (skip_pdf_wrappers and is_pdf_wrapper_page(raw_wt)):
                continue
            wins = extract_tier2_windows(
                t, raw_wt, categories=t2_categories, window_radius=320, max_windows_per_page=int(t2_win_per_page)
            )
            for w in wins:
                w["id"] = next_id
                next_id += 1
                prepared.append(w)
        return prepared, wt_map

    if not use_async_batch:
        if st.button(
            "🧠 Generate Surgical Tier 2 LLM Patches",
            type="primary",
            disabled=(not target_titles or not t2_categories),
        ):
            batch_titles = target_titles[: int(t2_page_limit)]
            with st.spinner(f"Extracting Tier 2 windows from {len(batch_titles)} page(s)..."):
                prepared, wt_map = _prepare_tier2_windows(batch_titles)

            if not prepared:
                st.info("No Tier 2 defect windows found for the selected categories.")
                st.session_state["cc_t2_proposals"] = []
            else:
                chunks = [prepared[i : i + int(t2_pack_size)] for i in range(0, len(prepared), int(t2_pack_size))]
                prog = st.progress(0)
                status = st.empty()
                status.write(f"Sending **{len(prepared)}** window(s) in **{len(chunks)}** packed Gemini call(s)...")

                patches_by_id: dict[int, dict] = {}
                with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
                    futs = [
                        ex.submit(
                            propose_compilation_llm_patches_packed,
                            ch,
                            ibid_mode,
                            ibid_template,
                            citation_style,
                        )
                        for ch in chunks
                    ]
                    for done_i, fut in enumerate(concurrent.futures.as_completed(futs), 1):
                        patches_by_id.update(fut.result())
                        prog.progress(done_i / len(chunks))
                        status.write(f"Completed packed call {done_i}/{len(chunks)}...")

                rows_t2 = build_tier2_proposal_rows(prepared, patches_by_id, wt_map)
                st.session_state["cc_t2_proposals"] = rows_t2
                status.success(f"Generated {len(rows_t2)} Tier 2 patch proposal(s) across {len(chunks)} Gemini call(s).")
    else:
        c_b1, c_b2 = st.columns([2, 1.5])
        with c_b1:
            batch_label = st.text_input(
                "Batch Job Display Name (optional)",
                placeholder="e.g. lights-of-guidance-ibid-sweep",
                key="cc_t2_batch_label",
            )
        with c_b2:
            st.write("")
            submit_batch = st.button(
                "💸 Submit Async Batch Job (50% Off)",
                type="primary",
                disabled=(not target_titles or not t2_categories),
            )

        if submit_batch:
            batch_titles = list(target_titles)
            with st.spinner(f"Extracting windows & submitting Gemini Batch job for {len(batch_titles)} page(s)..."):
                prepared, _ = _prepare_tier2_windows(batch_titles)
                if not prepared:
                    st.info("No Tier 2 defect windows found for the selected categories.")
                else:
                    try:
                        rec = submit_compilation_batch_job(
                            prepared_windows=prepared,
                            pack_size=int(t2_pack_size),
                            ibid_mode=ibid_mode,
                            ibid_template=ibid_template,
                            citation_style=citation_style,
                            display_name=batch_label.strip() or None,
                        )
                        st.success(
                            f"Submitted Batch Job `{rec['job_name']}` ({rec['window_count']} windows in "
                            f"{rec['chunk_count']} packed requests). Initial state: `{rec['state']}`."
                        )
                    except Exception as e:
                        st.error(f"Batch submission failed: {e}")

        saved_jobs = load_batch_job_registry()
        if saved_jobs:
            st.markdown("##### 📦 Saved Async Batch Jobs")
            job_options = {
                f"{j.get('display_name', '')} | {j.get('state', '')} | {j.get('window_count', 0)} win | {j['job_name']}": j
                for j in saved_jobs
            }
            chosen_job_label = st.selectbox("Select Batch Job", list(job_options.keys()), key="cc_t2_batch_sel")
            chosen_job = job_options[chosen_job_label]

            jb1, jb2 = st.columns([2, 1])
            with jb1:
                if st.button("🔄 Poll Status & Load Results into Approval Queue", key="cc_t2_batch_poll"):
                    with st.spinner(f"Polling `{chosen_job['job_name']}`..."):
                        try:
                            state_str, patches_by_id, err_msg = refresh_compilation_batch_job(chosen_job["job_name"])
                            if state_str in ("JOB_STATE_SUCCEEDED", "JOB_STATE_PARTIALLY_SUCCEEDED"):
                                job_titles = chosen_job.get("titles") or sorted({w["title"] for w in chosen_job.get("prepared", [])})
                                wt_map = _fetch_queue_wikitext(job_titles, force_refresh=True)
                                rows_t2 = build_tier2_proposal_rows(chosen_job.get("prepared", []), patches_by_id, wt_map)
                                st.session_state["cc_t2_proposals"] = rows_t2
                                st.success(f"✅ Job `{state_str}`! Loaded {len(rows_t2)} patch proposal(s) into the approval queue below.")
                            else:
                                st.info(f"Job state: `{state_str}`" + (f" — {err_msg}" if err_msg else ""))
                        except Exception as e:
                            st.error(f"Failed to poll batch job: {e}")
            with jb2:
                if st.button("🛑 Cancel Job", key="cc_t2_batch_cancel"):
                    try:
                        cancel_compilation_batch_job(chosen_job["job_name"])
                        st.warning(f"Cancelled `{chosen_job['job_name']}`.")
                    except Exception as e:
                        st.error(f"Cancel failed: {e}")

    t2_props = st.session_state.get("cc_t2_proposals")
    if t2_props:
        df_t2 = pd.DataFrame(t2_props)
        edited_t2 = st.data_editor(
            df_t2.drop(columns=["_preceding_citations"]),
            width="stretch",
            hide_index=True,
            disabled=["Title", "Category", "Confidence", "Crosses Heading"],
            key="cc_t2_editor",
        )

        with st.expander("🔍 Side-by-Side Surgical Diff Cards (with `Ibid.` Context)", expanded=False):
            for idx, row in edited_t2.iterrows():
                if not row["Find (Exact)"]:
                    continue
                badge = "⚠️ Crosses Heading" if row["Crosses Heading"] else ""
                st.markdown(
                    f"**`{row['Title']}`** — `{row['Category']}` | `{row['Confidence']}` {badge} — {row['Summary']}"
                )
                prev_cits = t2_props[idx].get("_preceding_citations") or []
                if prev_cits:
                    st.caption("Preceding citation(s) (read-only context):")
                    for pc in prev_cits:
                        st.text(f"  ↳ {pc}")
                c1, c2 = st.columns(2)
                with c1:
                    st.caption("BEFORE (`find`)")
                    st.code(row["Find (Exact)"], language="mediawiki")
                with c2:
                    st.caption("AFTER (`replace`)")
                    st.code(row["Replace (Surgical)"], language="mediawiki")
                st.divider()

        approved_t2_idxs = edited_t2[edited_t2["Approve"] == True].index.tolist()
        if st.button(
            f"🚀 Apply & Upload {len(approved_t2_idxs)} Approved Tier 2 Patch(es) to Bahai.works",
            type="primary",
            disabled=not approved_t2_idxs,
        ):
            # Group approved patches by page title so each page receives ONE clean edit
            by_title: dict[str, list[dict[str, str]]] = {}
            for idx in approved_t2_idxs:
                row = edited_t2.loc[idx]
                by_title.setdefault(row["Title"], []).append({
                    "find": str(row["Find (Exact)"]),
                    "replace": str(row["Replace (Surgical)"]),
                    "summary": str(row["Summary"] or "Surgical compilation fix"),
                })

            prog = st.progress(0)
            status = st.empty()
            sess = requests.Session()
            try:
                get_csrf_token(sess)
                # Always refetch live wikitext for target pages right before applying patches
                live_map = fetch_wikitext_batch(list(by_title.keys()), session=sess)
                ok_pages = 0
                warnings: list[str] = []

                for i, (title, patches) in enumerate(by_title.items(), 1):
                    live_wt = live_map.get(title, "")
                    if not live_wt:
                        warnings.append(f"{title}: Could not fetch live wikitext.")
                        continue
                    patched_wt, applied_summs, patch_errs = apply_surgical_patches_to_wikitext(live_wt, patches)
                    for pe in patch_errs:
                        warnings.append(f"{title}: {pe}")

                    if patched_wt == live_wt or not applied_summs:
                        continue

                    summary_str = "Bot/Dashboard: " + "; ".join(dict.fromkeys(applied_summs))[:220]
                    status.write(f"Uploading ({i}/{len(by_title)}): `{title}` ({len(applied_summs)} patch(es))...")
                    try:
                        upload_to_bahaiworks(
                            title=title,
                            content=patched_wt,
                            summary=summary_str,
                            check_exists=False,
                            session=sess,
                        )
                        ok_pages += 1
                        st.session_state.setdefault("cc_wikitext_cache", {})[title] = patched_wt
                    except Exception as e:
                        warnings.append(f"{title}: Upload error: {e}")

                    prog.progress(i / len(by_title))

                status.success(f"🎉 Uploaded surgical Tier 2 patches to {ok_pages}/{len(by_title)} page(s)!")
                if warnings:
                    with st.expander("⚠️ Patch / Upload Warnings"):
                        for w in warnings:
                            st.warning(w)
            finally:
                sess.close()







