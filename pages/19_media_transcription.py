import os
import sys
import pandas as pd
import streamlit as st

# --- Path Setup ---
current_dir = os.path.dirname(os.path.abspath(__file__))
project_root = os.path.dirname(current_dir)
if project_root not in sys.path:
    sys.path.append(project_root)

from src import config
from src.mediawiki_uploader import (
    MEDIA_USER,
    WORKS_USER,
    verify_bot_login,
)
from src.transcription_engine import discover_bulk_media_items, estimate_transcription_cost_usd
from src.transcription_worker import (
    bulk_publish_transcription_jobs,
    create_bulk_transcription_jobs,
    create_transcription_job,
    delete_transcription_job,
    ensure_transcription_table,
    get_existing_job_statuses_map,
    get_transcription_job,
    inspect_media_url_with_db,
    is_worker_running,
    list_transcription_jobs,
    publish_transcription_job_to_wikis,
    retry_transcription_job,
    spawn_transcription_worker,
    update_transcription_job_drafts,
)

st.set_page_config(page_title="Media Transcription Studio", page_icon="🎙️", layout="wide")
ensure_transcription_table()

LANGUAGE_OPTIONS = ["en", "fa", "ar", "es", "fr", "de", "pt", "ru", "zh", "tr", "it", "nl", "hi", "ja", "ko", "sw"]


def _fmt_duration(sec) -> str:
    if not sec or sec <= 0:
        return "—"
    s = int(round(float(sec)))
    h = s // 3600
    m = (s % 3600) // 60
    r = s % 60
    return f"{h}:{m:02d}:{r:02d}" if h > 0 else f"{m}:{r:02d}"


def _fmt_mb(num_bytes) -> str:
    if not num_bytes or num_bytes <= 0:
        return ""
    return f"{float(num_bytes) / (1024 * 1024):.1f} MB"


def _is_video_job(job: dict) -> bool:
    mime = str(job.get("media_mime") or "").lower()
    fn = str(job.get("media_filename") or "").lower()
    return mime.startswith("video/") or fn.endswith((".mp4", ".webm", ".ogv", ".mov", ".mkv"))


# --- Session State Init ---
st.session_state.setdefault("tr_selected_job_id", None)
st.session_state.setdefault("tr_inspection", None)
st.session_state.setdefault("tr_bulk_result", None)
st.session_state.setdefault("tr_bot_status", {})
st.session_state.setdefault("tr_confirm_bulk_pub", False)


# ==============================================================================
# SIDEBAR: BOT STATUS, LANGUAGE & WORKER CONTROLS
# ==============================================================================
with st.sidebar:
    st.header("🎙️ Transcription Settings")
    default_lang = st.selectbox("Default Media Language", LANGUAGE_OPTIONS, index=0)
    st.caption(f"Model: `{config.TRANSCRIPTION_GEMINI_MODEL}` (v1beta)")

    st.divider()
    st.subheader("Wiki Bot Accounts (.env)")
    st.caption(f"Bahai.works: `{WORKS_USER or 'NOT SET'}`")
    st.caption(f"Bahai.media: `{MEDIA_USER or 'NOT SET'}`")

    if st.button("🔐 Test Bot Logins", width="stretch"):
        results = {}
        for site in ("bahaiworks", "bahaimedia"):
            try:
                results[site] = verify_bot_login(site)
            except Exception as exc:
                results[site] = {"ok": False, "error": str(exc)}
        st.session_state["tr_bot_status"] = results

    for site, label in (("bahaiworks", "bahai.works"), ("bahaimedia", "bahai.media")):
        info = st.session_state["tr_bot_status"].get(site)
        if info:
            if info.get("ok"):
                st.success(f"✅ {label}: `{info.get('verified_username')}`")
            else:
                st.error(f"❌ {label}: {info.get('error', 'Missing edit right')}")

    st.divider()
    st.subheader("Background Worker")
    worker_active = is_worker_running()
    if worker_active:
        st.success("🟢 Worker running")
    else:
        st.info("⚪ Worker idle")
    if st.button("▶️ Resume / Kick Worker", width="stretch"):
        if spawn_transcription_worker():
            st.toast("Background transcription worker triggered.")
        else:
            st.error("Failed to start background worker.")


# ==============================================================================
# HEADER
# ==============================================================================
st.title("🎙️ Media Transcription & Subtitle Studio")
st.caption(
    "Transcribe audio & video from **bahai.media** via `gemini-transcribe-1` (word-level timestamps & diarization), "
    "review drafts side-by-side with existing pages, and publish `Transcript:` pages to **bahai.works** "
    "and `TimedText:*.srt` subtitles to **bahai.media**."
)

# ==============================================================================
# STEP 1: SINGLE FILE INSPECTOR & BULK / CATEGORY SCANNER
# ==============================================================================
tab_single, tab_bulk = st.tabs(["🎵 Single File", "📂 Bulk / Category Scanner"])

with tab_single:
    c_url, c_btn = st.columns([5, 1.3])
    with c_url:
        url_input = st.text_input(
            "Bahai.media File URL",
            placeholder="https://bahai.media/File:15.1_US_Bahai_Newsreel_Fall_2005.mp4",
            label_visibility="collapsed",
            key="tr_single_url_input",
        )
    with c_btn:
        inspect_clicked = st.button("🔍 Inspect Media", type="primary", width="stretch")

    if inspect_clicked:
        if not url_input.strip():
            st.warning("Paste a bahai.media File URL first.")
        else:
            with st.spinner("Inspecting bahai.media file, TimedText subtitles, and linked bahai.works Transcript..."):
                try:
                    st.session_state["tr_inspection"] = inspect_media_url_with_db(url_input.strip(), language_code=default_lang)
                except Exception as exc:
                    st.session_state["tr_inspection"] = None
                    st.error(f"Inspection failed: {exc}")

    ins = st.session_state.get("tr_inspection")
    if ins:
        with st.container(border=True):
            est_cost = estimate_transcription_cost_usd(ins.get("media_duration_sec"))
            h1, h2 = st.columns([4, 1.5])
            with h1:
                st.markdown(f"### `{ins['media_filename']}`")
                bits = [
                    _fmt_duration(ins.get("media_duration_sec")),
                    _fmt_mb(ins.get("media_size_bytes")),
                    ins.get("media_mime") or "",
                    f"Est. cost: ~${est_cost:.4f}",
                ]
                st.caption(" · ".join(b for b in bits if b))
            with h2:
                st.link_button("View on bahai.media ↗", ins["file_page_url"], width="stretch")

            if ins.get("is_video"):
                st.video(ins["media_direct_url"])
            else:
                st.audio(ins["media_direct_url"])

            force_rerun = False
            ex_job = ins.get("existing_job")
            if ex_job:
                if ex_job["status"] in ("PENDING", "RUNNING"):
                    st.warning(f"⏳ Already in progress (`{ex_job['status']}`, {ex_job.get('progress_pct', 0)}%).")
                else:
                    st.warning("📝 A completed transcription draft for this file already exists in your queue.")
                    force_rerun = st.checkbox("Re-run transcription anyway (starts a fresh Gemini run)", key="tr_force_rerun")
                if st.button("Open Existing Job in Workbench", key="tr_open_existing_btn"):
                    st.session_state["tr_selected_job_id"] = ex_job["job_id"]
                    st.rerun()

            if ins.get("transcript_is_human_proofread"):
                st.info(
                    f"ℹ️ Existing Bahai.works transcript is marked as proofread (`{{{{ts|{ins['transcript_ts_level']}}}}}`). "
                    "You can still generate a new draft here to compare changes side-by-side."
                )

            col_tr, col_tt = st.columns(2)
            with col_tr:
                gen_tr = st.checkbox("Generate Transcript (bahai.works)", value=True, key="tr_gen_tr")
                target_tr_title = st.text_input(
                    "Target bahai.works Title",
                    value=ins.get("target_transcript_title") or "",
                    placeholder="Transcript:Speaker Name/Talk Title",
                    disabled=not gen_tr,
                    key=f"tr_title_{ins['media_filename']}",
                )
                author_meta, year_meta = "", ""
                if not ins.get("transcript_exists") and gen_tr:
                    mc1, mc2 = st.columns(2)
                    author_meta = mc1.text_input("Author (optional)", key=f"tr_au_{ins['media_filename']}")
                    year_meta = mc2.text_input("Year (optional)", key=f"tr_yr_{ins['media_filename']}")
                elif ins.get("transcript_exists"):
                    st.caption(f"Existing page found (rev `{ins.get('transcript_rev_id')}`, {ins.get('transcript_existing_timestamp_count', 0)} anchors).")

            with col_tt:
                gen_tt = st.checkbox("Generate Subtitles (bahai.media)", value=True, key="tr_gen_tt")
                target_tt_title = st.text_input(
                    "Target bahai.media Subtitles Page",
                    value=ins.get("target_timedtext_title") or "",
                    disabled=not gen_tt,
                    key=f"tt_title_{ins['media_filename']}",
                )
                if ins.get("timedtext_exists"):
                    st.caption(f"Existing TimedText page found (rev `{ins.get('timedtext_rev_id')}`).")

            blocked_by_dup = bool(
                ex_job and (ex_job["status"] in ("PENDING", "RUNNING") or (ex_job["status"] == "COMPLETED" and not force_rerun))
            )
            if st.button("▶️ Start Transcription Job", type="primary", disabled=(not gen_tr and not gen_tt) or blocked_by_dup):
                try:
                    created = create_transcription_job(
                        input_url=ins["input_url"],
                        generate_transcript=gen_tr,
                        generate_subtitles=gen_tt,
                        target_transcript_title=target_tr_title.strip() if gen_tr else None,
                        target_timedtext_title=target_tt_title.strip() if gen_tt else None,
                        language_code=ins["language_code"],
                        header_meta={"author": author_meta.strip(), "year": year_meta.strip()},
                        force_rerun=force_rerun,
                    )
                    st.session_state["tr_selected_job_id"] = created["job_id"]
                    st.session_state["tr_inspection"] = None
                    st.toast(f"Queued {created['media_filename']}!")
                    st.rerun()
                except Exception as exc:
                    st.error(f"Could not start job: {exc}")


with tab_bulk:
    b_mode = st.radio(
        "Bulk Source",
        ["Bahai.media Category", "Bahai.works Unproofread Backlog", "Paste File URLs"],
        horizontal=True,
        key="tr_bulk_mode",
    )

    cat_input, inc_subcats, urls_text = "", False, ""
    scan_clicked = False

    if b_mode == "Bahai.media Category":
        bc1, bc2 = st.columns([4.5, 1.3])
        with bc1:
            cat_input = st.text_input(
                "Category URL or Name",
                placeholder="https://bahai.media/Category:US_Bahá’í_Newsreel or Category:Audio talks",
                label_visibility="collapsed",
                key="tr_bulk_cat",
            )
        with bc2:
            scan_clicked = st.button("🔎 Scan Category", type="primary", width="stretch")
        inc_subcats = st.checkbox("Include subcategories (1 level deep)", key="tr_bulk_subcats")
    elif b_mode == "Bahai.works Unproofread Backlog":
        st.caption("Loads pages from `Category:Transcripts needing proofreading` on bahai.works and resolves their linked bahai.media files.")
        scan_clicked = st.button("📚 Load Unproofread Backlog", type="primary")
    else:
        urls_text = st.text_area(
            "Paste bahai.media File URLs (one per line)",
            height=110,
            placeholder="https://bahai.media/File:Example_1.mp3\nhttps://bahai.media/File:Example_2.mp4",
            key="tr_bulk_urls",
        )
        scan_clicked = st.button("📋 Inspect URL List", type="primary")

    if scan_clicked:
        mode_key = (
            "media_category" if b_mode == "Bahai.media Category"
            else ("works_unproofread" if b_mode == "Bahai.works Unproofread Backlog" else "url_list")
        )
        with st.spinner("Scanning MediaWiki categories and checking existing transcripts & subtitles..."):
            try:
                res = discover_bulk_media_items(
                    mode=mode_key,
                    category_input=cat_input,
                    include_subcategories=inc_subcats,
                    raw_urls_text=urls_text,
                    language_code=default_lang,
                    max_items=120,
                )
                if res["items"]:
                    existing_map = get_existing_job_statuses_map(
                        [it["media_filename"] for it in res["items"]], language_code=default_lang
                    )
                    for it in res["items"]:
                        it["existing_job_status"] = existing_map.get(it["media_filename"].lower())
                st.session_state["tr_bulk_result"] = res
            except Exception as exc:
                st.error(f"Bulk scan failed: {exc}")

    bulk_res = st.session_state.get("tr_bulk_result")
    if bulk_res is not None:
        all_items = bulk_res.get("items") or []
        if not all_items:
            st.info(f"No supported audio/video files found in {bulk_res.get('source_label') or 'source'}.")
        else:
            f1, f2, f3, f4 = st.columns(4)
            skip_existing_srt = f1.checkbox("Hide files with existing .srt", value=False, key="tr_b_skip_srt")
            skip_proofread_ts = f2.checkbox("Hide proofread ({{ts|1..3}})", value=True, key="tr_b_skip_ts")
            bulk_gen_tr = f3.checkbox("Generate Transcripts", value=True, key="tr_b_gen_tr")
            bulk_gen_tt = f4.checkbox("Generate Subtitles", value=True, key="tr_b_gen_tt")

            visible = [
                it for it in all_items
                if not (skip_existing_srt and it.get("timedtext_exists"))
                and not (skip_proofread_ts and it.get("transcript_ts_level") is not None and it["transcript_ts_level"] >= 1)
            ]

            if not visible:
                st.info("All discovered files are hidden by the current filters.")
            else:
                df_rows = []
                for it in visible:
                    tags = [
                        f"{{{{ts|{it['transcript_ts_level']}}}}}" if it.get("transcript_ts_level") is not None
                        else ("Linked .works" if it.get("transcript_exists") else "New .works")
                    ]
                    if it.get("timedtext_exists"):
                        tags.append("Has .srt")
                    if it.get("existing_job_status"):
                        tags.append(f"Job:{it['existing_job_status']}")
                    df_rows.append({
                        "Select": not it.get("existing_job_status") and not (it.get("transcript_ts_level") is not None and it["transcript_ts_level"] >= 1),
                        "Media File": it["media_filename"],
                        "Duration": _fmt_duration(it.get("media_duration_sec")),
                        "Est. $": round(float(it.get("estimated_cost_usd") or 0.0), 4),
                        "Status": " · ".join(tags),
                        "Bahai.works Title": it["target_transcript_title"],
                        "Author": it.get("suggested_author") or "",
                        "Year": it.get("suggested_year") or "",
                    })

                edited_df = st.data_editor(
                    pd.DataFrame(df_rows),
                    width="stretch",
                    hide_index=True,
                    disabled=["Media File", "Duration", "Est. $", "Status"],
                    column_config={
                        "Select": st.column_config.CheckboxColumn(width="small"),
                        "Est. $": st.column_config.NumberColumn(format="$%.4f", width="small"),
                        "Duration": st.column_config.TextColumn(width="small"),
                    },
                    key=f"tr_bulk_editor_{bulk_res.get('source_label')}_{skip_existing_srt}_{skip_proofread_ts}",
                )
                sel_mask = edited_df["Select"] == True  # noqa: E712
                sel_count = int(sel_mask.sum())
                sel_cost = float(edited_df.loc[sel_mask, "Est. $"].sum()) if sel_count else 0.0

                q1, q2 = st.columns([3, 1.8])
                q1.markdown(
                    f"**{bulk_res.get('source_label')}** — `{sel_count}` of `{len(visible)}` selected · "
                    f"Est. total cost: **${sel_cost:.4f}**"
                )
                with q2:
                    if st.button(
                        f"▶️ Queue {sel_count} File(s)",
                        type="primary",
                        disabled=(sel_count == 0 or (not bulk_gen_tr and not bulk_gen_tt)),
                        width="stretch",
                    ):
                        by_fn = {it["media_filename"]: it for it in visible}
                        payload_items = [
                            {
                                "input_url": by_fn[r["Media File"]]["input_url"],
                                "target_transcript_title": str(r["Bahai.works Title"] or "").strip(),
                                "target_timedtext_title": by_fn[r["Media File"]]["target_timedtext_title"],
                                "author": str(r["Author"] or "").strip(),
                                "year": str(r["Year"] or "").strip(),
                                "generate_transcript": bulk_gen_tr,
                                "generate_subtitles": bulk_gen_tt,
                            }
                            for _, r in edited_df[sel_mask].iterrows()
                        ]
                        try:
                            qres = create_bulk_transcription_jobs(
                                items=payload_items,
                                generate_transcript=bulk_gen_tr,
                                generate_subtitles=bulk_gen_tt,
                                language_code=default_lang,
                            )
                            if qres["jobs"]:
                                st.session_state["tr_selected_job_id"] = qres["jobs"][0]["job_id"]
                            msg = f"Queued {qres['queued_count']} file(s) with {config.TRANSCRIPTION_GEMINI_MODEL}."
                            if qres["errors"]:
                                msg += f" ({len(qres['errors'])} skipped)"
                            st.success(msg)
                            if qres["errors"]:
                                with st.expander("Skipped items"):
                                    for err in qres["errors"]:
                                        st.write(f"- `{err['input_url']}`: {err['error']}")
                            st.rerun()
                        except Exception as exc:
                            st.error(f"Bulk queue failed: {exc}")


# ==============================================================================
# STEP 2: JOB QUEUE & REVIEW / PUBLISH WORKBENCH
# ==============================================================================
st.divider()

_has_active_now = len(list_transcription_jobs(scope="active", limit=1)) > 0


@st.fragment(run_every="3s" if _has_active_now else None)
def render_queue_and_workbench():
    scope_map = {
        "All": "all",
        "Active": "active",
        "Unpublished": "unpublished",
        "Published": "published",
        "Failed": "failed",
    }
    q_col, wb_col = st.columns([1.15, 2.5], gap="large")

    with q_col:
        qh1, qh2 = st.columns([3, 1])
        qh1.subheader("📋 Transcription Jobs")
        if qh2.button("🔄", help="Refresh queue", width="stretch"):
            st.rerun()

        scope_label = st.segmented_control(
            "Filter",
            options=list(scope_map.keys()),
            default="All",
            label_visibility="collapsed",
            key="tr_job_scope",
        ) or "All"
        jobs = list_transcription_jobs(scope=scope_map[scope_label], limit=100)

        ready_ids = [
            j["job_id"] for j in jobs
            if j["status"] == "COMPLETED"
            and (
                (j["generate_transcript"] and not j.get("published_transcript_rev_id"))
                or (j["generate_subtitles"] and not j.get("published_timedtext_rev_id"))
            )
        ]
        if ready_ids:
            if not st.session_state.get("tr_confirm_bulk_pub"):
                if st.button(f"🚀 Bulk Publish Ready ({len(ready_ids)})", width="stretch"):
                    st.session_state["tr_confirm_bulk_pub"] = True
                    st.rerun()
            else:
                st.warning(f"Publish {len(ready_ids)} completed draft(s) to Bahai.works / Bahai.media?")
                cb1, cb2 = st.columns(2)
                if cb1.button("✅ Confirm Publish", type="primary", width="stretch"):
                    st.session_state["tr_confirm_bulk_pub"] = False
                    with st.spinner(f"Publishing {len(ready_ids)} job(s)..."):
                        bpres = bulk_publish_transcription_jobs(
                            job_ids=ready_ids,
                            publish_transcript=True,
                            publish_subtitles=True,
                            add_file_backlink=True,
                        )
                    st.success(
                        f"Published {bpres['published_count']} job(s)"
                        + (f" ({len(bpres['errors'])} failed)" if bpres["errors"] else ".")
                    )
                    for err in bpres["errors"]:
                        st.error(f"{err['job_id'][:8]}: {err['error']}")
                    st.rerun()
                if cb2.button("Cancel", width="stretch"):
                    st.session_state["tr_confirm_bulk_pub"] = False
                    st.rerun()

        if not jobs:
            st.info("No jobs in this filter. Inspect a bahai.media URL above to start.")
        else:
            if not st.session_state.get("tr_selected_job_id"):
                st.session_state["tr_selected_job_id"] = jobs[0]["job_id"]

            for j in jobs:
                icon = {"COMPLETED": "✅", "RUNNING": "⏳", "PENDING": "🕒", "FAILED": "❌"}.get(j["status"], "•")
                badges = [j["status"]]
                if j["status"] in ("PENDING", "RUNNING"):
                    badges.append(f"{j.get('progress_pct', 0)}%")
                if j.get("published_transcript_rev_id"):
                    badges.append(".works✓")
                if j.get("published_timedtext_rev_id"):
                    badges.append(".srt✓")
                if j.get("estimated_cost_usd"):
                    badges.append(f"${j['estimated_cost_usd']:.4f}")
                is_sel = st.session_state.get("tr_selected_job_id") == j["job_id"]
                if st.button(
                    f"{icon} {j['media_filename']}\n{' · '.join(badges)}",
                    key=f"job_sel_{j['job_id']}",
                    type="primary" if is_sel else "secondary",
                    width="stretch",
                ):
                    st.session_state["tr_selected_job_id"] = j["job_id"]
                    st.rerun()
    with wb_col:
        sel_id = st.session_state.get("tr_selected_job_id")
        job = get_transcription_job(sel_id) if sel_id else None
        if not job:
            st.info("Select a transcription job on the left or inspect a bahai.media URL above.")
            return

        jid = job["job_id"]
        with st.container(border=True):
            # --- Workbench Header ---
            wh1, wh2 = st.columns([4, 1.3])
            with wh1:
                st.markdown(f"### `{job['media_filename']}`")
                meta_parts = [
                    f"**Status:** `{job['status']}`",
                    f"**Duration:** {_fmt_duration(job.get('media_duration_sec'))}",
                ]
                if job.get("existing_transcript_ts_level") is not None and job["existing_transcript_ts_level"] >= 1:
                    meta_parts.append(f"Existing `.works` `{{{{ts|{job['existing_transcript_ts_level']}}}}}`")
                if job.get("estimated_cost_usd"):
                    meta_parts.append(
                        f"**Cost:** `${job['estimated_cost_usd']:.4f}` "
                        f"({job.get('prompt_tokens', 0):,} in / {job.get('candidate_tokens', 0):,} out)"
                    )
                st.caption(" · ".join(meta_parts))
            with wh2:
                ac1, ac2 = st.columns(2)
                if job["status"] == "FAILED":
                    if ac1.button("🔁 Retry", key=f"retry_{jid}", width="stretch"):
                        retry_transcription_job(jid)
                        st.toast("Re-queued job.")
                        st.rerun()
                if ac2.button("🗑️", key=f"del_{jid}", help="Delete job from local queue", width="stretch"):
                    delete_transcription_job(jid)
                    st.session_state["tr_selected_job_id"] = None
                    st.rerun()

            links = [f"[bahai.media File ↗]({job['file_page_url']})"]
            if job.get("transcript_page_url"):
                links.append(f"[bahai.works Transcript ↗]({job['transcript_page_url']})")
            if job.get("timedtext_page_url"):
                links.append(f"[bahai.media Subtitles ↗]({job['timedtext_page_url']})")
            if job.get("published_transcript_diff_url"):
                links.append(f"[**Bahai.works Diff ↗**]({job['published_transcript_diff_url']})")
            if job.get("published_timedtext_diff_url"):
                links.append(f"[**Bahai.media Diff ↗**]({job['published_timedtext_diff_url']})")
            st.markdown(" · ".join(links))

            if job["status"] in ("PENDING", "RUNNING"):
                pct = max(0, min(100, int(job.get("progress_pct") or 0)))
                stage = job.get("progress_stage") or "Processing..."
                chunks_lbl = f" ({job['chunks_completed']}/{job['chunk_count']} segments)" if job.get("chunk_count") else ""
                st.progress(pct / 100.0, text=f"{stage}{chunks_lbl} — {pct}%")

            if job["status"] == "FAILED" and job.get("error_message"):
                st.error(job["error_message"])

            if job.get("media_direct_url"):
                if _is_video_job(job):
                    st.video(job["media_direct_url"])
                else:
                    st.audio(job["media_direct_url"])

            # --- Completed Draft Editor & Publish Controls ---
            if job["status"] == "COMPLETED":
                has_existing_any = bool(job.get("existing_transcript_wikitext") or job.get("existing_timedtext_srt"))
                compare_existing = (
                    st.toggle("Compare side-by-side with existing wiki page", value=False, key=f"cmp_{jid}")
                    if has_existing_any
                    else False
                )

                tr_title_val = job.get("target_transcript_title") or ""
                tt_title_val = job.get("target_timedtext_title") or ""
                tr_text_val = job.get("transcript_wikitext") or ""
                srt_text_val = job.get("subtitles_srt") or ""

                editor_tabs = []
                if job.get("generate_transcript"):
                    editor_tabs.append("📄 Bahai.works Transcript" + (" ✅" if job.get("published_transcript_rev_id") else ""))
                if job.get("generate_subtitles"):
                    editor_tabs.append("💬 Bahai.media Subtitles (.srt)" + (" ✅" if job.get("published_timedtext_rev_id") else ""))

                tabs_ui = st.tabs(editor_tabs)
                t_idx = 0
                if job.get("generate_transcript"):
                    with tabs_ui[t_idx]:
                        t_idx += 1
                        tr_title_val = st.text_input("Bahai.works Page Title", value=tr_title_val, key=f"ed_trt_{jid}")
                        if compare_existing and job.get("existing_transcript_wikitext"):
                            ec1, ec2 = st.columns(2)
                            ec1.text_area("Existing Bahai.works Wikitext (Read-Only)", value=job["existing_transcript_wikitext"], height=420, disabled=True, key=f"ex_tr_{jid}")
                            tr_text_val = ec2.text_area("Generated / Editable Wikitext", value=tr_text_val, height=420, key=f"ed_tr_{jid}")
                        else:
                            tr_text_val = st.text_area("Generated / Editable Wikitext", value=tr_text_val, height=420, key=f"ed_tr_{jid}")
                        st.download_button(
                            "⬇️ Download Wikitext (.txt)",
                            data=tr_text_val,
                            file_name=f"{job['media_filename']}.wikitext.txt",
                            mime="text/plain",
                            key=f"dl_tr_{jid}",
                        )

                if job.get("generate_subtitles"):
                    with tabs_ui[t_idx]:
                        tt_title_val = st.text_input("Bahai.media Subtitles Page", value=tt_title_val, key=f"ed_ttt_{jid}")
                        if compare_existing and job.get("existing_timedtext_srt"):
                            sc1, sc2 = st.columns(2)
                            sc1.text_area("Existing Bahai.media .srt (Read-Only)", value=job["existing_timedtext_srt"], height=420, disabled=True, key=f"ex_tt_{jid}")
                            srt_text_val = sc2.text_area("Generated / Editable .srt", value=srt_text_val, height=420, key=f"ed_tt_{jid}")
                        else:
                            srt_text_val = st.text_area("Generated / Editable .srt", value=srt_text_val, height=420, key=f"ed_tt_{jid}")
                        st.download_button(
                            "⬇️ Download Subtitles (.srt)",
                            data=srt_text_val,
                            file_name=f"{job['media_filename']}.{job['language_code']}.srt",
                            mime="application/x-subrip",
                            key=f"dl_tt_{jid}",
                        )
                st.divider()
                pc1, pc2 = st.columns([2, 1.3])
                edit_summary = pc1.text_input(
                    "MediaWiki Edit Summary",
                    value="AI-assisted transcription via Bahai.works Dashboard",
                    key=f"sum_{jid}",
                )
                add_backlink = (
                    pc2.checkbox(
                        "Add {{works|...}} backlink on bahai.media File page",
                        value=not bool(job.get("file_backlink_added")),
                        key=f"bl_{jid}",
                    )
                    if job.get("generate_transcript")
                    else False
                )

                b_cols = st.columns(4)
                if b_cols[0].button("💾 Save Draft", key=f"save_{jid}", width="stretch"):
                    try:
                        update_transcription_job_drafts(
                            jid,
                            transcript_wikitext=tr_text_val if job.get("generate_transcript") else None,
                            subtitles_srt=srt_text_val if job.get("generate_subtitles") else None,
                            target_transcript_title=tr_title_val if job.get("generate_transcript") else None,
                            target_timedtext_title=tt_title_val if job.get("generate_subtitles") else None,
                        )
                        st.success("Saved draft edits locally.")
                    except Exception as exc:
                        st.error(f"Save failed: {exc}")

                pub_choice = None
                if job.get("generate_transcript") and b_cols[1].button("📤 Publish Transcript", type="primary", key=f"pub_tr_{jid}", width="stretch"):
                    pub_choice = "transcript"
                if job.get("generate_subtitles") and b_cols[2].button("📤 Publish Subtitles", type="primary", key=f"pub_tt_{jid}", width="stretch"):
                    pub_choice = "subtitles"
                if job.get("generate_transcript") and job.get("generate_subtitles") and b_cols[3].button("🚀 Publish Both", type="primary", key=f"pub_both_{jid}", width="stretch"):
                    pub_choice = "both"

                if pub_choice:
                    try:
                        with st.spinner("Publishing to MediaWiki..."):
                            pres = publish_transcription_job_to_wikis(
                                jid,
                                publish_transcript=pub_choice in ("transcript", "both"),
                                publish_subtitles=pub_choice in ("subtitles", "both"),
                                add_file_backlink=bool(add_backlink and pub_choice in ("transcript", "both")),
                                edit_summary=edit_summary,
                                transcript_wikitext=tr_text_val if job.get("generate_transcript") else None,
                                subtitles_srt=srt_text_val if job.get("generate_subtitles") else None,
                                target_transcript_title=tr_title_val if job.get("generate_transcript") else None,
                                target_timedtext_title=tt_title_val if job.get("generate_subtitles") else None,
                            )
                        pub = pres.get("published") or {}
                        msgs = []
                        if "transcript" in pub:
                            msgs.append("Bahai.works (already up to date)" if pub["transcript"].get("nochange") else "Bahai.works")
                        if "subtitles" in pub:
                            msgs.append("Bahai.media (already up to date)" if pub["subtitles"].get("nochange") else "Bahai.media")
                        st.success(f"Published to {' & '.join(msgs)}!")
                        st.rerun()
                    except Exception as exc:
                        st.error(f"Publish failed: {exc}")


render_queue_and_workbench()
