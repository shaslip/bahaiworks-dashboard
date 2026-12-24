"""
Local SQLite Transcription Job Service & Detached Background Worker (`src/transcription_worker.py`).

Run as a detached worker via: `python -m src.transcription_worker`
Guarded by an OS file lock (`fcntl.flock`) so at most one worker runs at a time,
draining all `PENDING` jobs in `bahai_works.db` and exiting cleanly when idle.
"""
import datetime
import json
import os
import re
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from sqlalchemy import case, desc, func, select
from sqlalchemy.orm import Session

from src import config
from src.database import Base, TranscriptionJob, engine
from src.mediawiki_uploader import (
    API_URL,
    MEDIA_API_URL,
    build_wiki_diff_url,
    build_wiki_page_url,
    ensure_works_backlink_on_media_file,
    fetch_page_info,
    upload_to_bahaiworks,
    upload_to_mediawiki,
)
from src.transcription_engine import (
    detect_transcript_ts_level,
    inspect_media_url,
    run_gemini_media_transcription,
)

try:
    import fcntl
except ImportError:  # pragma: no cover (Windows fallback)
    fcntl = None

_SCHEMA_ENSURED = False


def ensure_transcription_table() -> None:
    global _SCHEMA_ENSURED
    if not _SCHEMA_ENSURED:
        Base.metadata.create_all(engine, tables=[TranscriptionJob.__table__])
        _SCHEMA_ENSURED = True


def _format_ts(val: Any) -> Optional[str]:
    if val is None:
        return None
    if isinstance(val, datetime.datetime):
        return val.strftime("%Y-%m-%d %H:%M:%S UTC")
    return str(val)


def _shape_job(row: TranscriptionJob, *, include_drafts: bool = False) -> Dict[str, Any]:
    tr_title = row.target_transcript_title
    tt_title = row.target_timedtext_title
    pub_tr_rev = int(row.published_transcript_rev_id) if row.published_transcript_rev_id else None
    pub_tt_rev = int(row.published_timedtext_rev_id) if row.published_timedtext_rev_id else None
    old_tr_rev = int(row.existing_transcript_rev_id) if row.existing_transcript_rev_id else None
    old_tt_rev = int(row.existing_timedtext_rev_id) if row.existing_timedtext_rev_id else None

    try:
        header_meta = json.loads(row.header_meta_json or "{}")
    except Exception:
        header_meta = {}

    out: Dict[str, Any] = {
        "job_id": row.job_id,
        "batch_group_id": row.batch_group_id,
        "model_name": row.model_name,
        "input_url": row.input_url or "",
        "source_site": row.source_site or "bahaimedia",
        "media_filename": row.media_filename or "",
        "file_page_url": build_wiki_page_url("bahaimedia", f"File:{row.media_filename or ''}"),
        "media_direct_url": row.media_direct_url or "",
        "media_mime": row.media_mime or "",
        "media_size_bytes": row.media_size_bytes,
        "media_duration_sec": row.media_duration_sec,
        "language_code": row.language_code or "en",
        "target_transcript_title": tr_title,
        "transcript_page_url": build_wiki_page_url("bahaiworks", tr_title) if tr_title else None,
        "target_timedtext_title": tt_title,
        "timedtext_page_url": build_wiki_page_url("bahaimedia", tt_title) if tt_title else None,
        "generate_transcript": bool(row.generate_transcript),
        "generate_subtitles": bool(row.generate_subtitles),
        "header_meta": header_meta,
        "existing_transcript_rev_id": old_tr_rev,
        "existing_transcript_ts_level": row.existing_transcript_ts_level,
        "existing_timedtext_rev_id": old_tt_rev,
        "status": row.status or "PENDING",
        "progress_pct": int(row.progress_pct or 0),
        "progress_stage": row.progress_stage or "",
        "chunk_count": int(row.chunk_count or 0),
        "chunks_completed": int(row.chunks_completed or 0),
        "prompt_tokens": int(row.prompt_tokens or 0),
        "candidate_tokens": int(row.candidate_tokens or 0),
        "estimated_cost_usd": float(row.estimated_cost_usd or 0.0),
        "has_transcript_draft": bool(row.transcript_wikitext),
        "has_subtitles_draft": bool(row.subtitles_srt),
        "published_transcript_rev_id": pub_tr_rev,
        "published_transcript_at": _format_ts(row.published_transcript_at),
        "published_transcript_diff_url": (
            build_wiki_diff_url("bahaiworks", tr_title, pub_tr_rev, old_tr_rev) if (tr_title and pub_tr_rev) else None
        ),
        "published_timedtext_rev_id": pub_tt_rev,
        "published_timedtext_at": _format_ts(row.published_timedtext_at),
        "published_timedtext_diff_url": (
            build_wiki_diff_url("bahaimedia", tt_title, pub_tt_rev, old_tt_rev) if (tt_title and pub_tt_rev) else None
        ),
        "file_backlink_added": bool(row.file_backlink_added),
        "error_message": row.error_message,
        "created_at": _format_ts(row.created_at),
        "started_at": _format_ts(row.started_at),
        "completed_at": _format_ts(row.completed_at),
        "updated_at": _format_ts(row.updated_at),
    }
    if include_drafts:
        out["transcript_wikitext"] = row.transcript_wikitext
        out["subtitles_srt"] = row.subtitles_srt
        out["existing_transcript_wikitext"] = row.existing_transcript_wikitext
        out["existing_timedtext_srt"] = row.existing_timedtext_srt
    return out


def find_existing_job_for_media(media_filename: str, language_code: str = "en") -> Optional[Dict[str, Any]]:
    """Checks for an active (PENDING/RUNNING) or COMPLETED job for (media_filename, language_code)."""
    ensure_transcription_table()
    clean_fn = str(media_filename or "").strip().lower()
    clean_lang = str(language_code or "en").strip().lower() or "en"
    if not clean_fn:
        return None
    status_rank = case((TranscriptionJob.status.in_(["PENDING", "RUNNING"]), 0), else_=1)
    with Session(engine) as session:
        stmt = (
            select(TranscriptionJob)
            .where(
                func.lower(TranscriptionJob.media_filename) == clean_fn,
                func.lower(TranscriptionJob.language_code) == clean_lang,
                TranscriptionJob.status.in_(["PENDING", "RUNNING", "COMPLETED"]),
            )
            .order_by(status_rank, desc(TranscriptionJob.created_at))
            .limit(1)
        )
        row = session.execute(stmt).scalar_one_or_none()
        if not row:
            return None
        return {
            "job_id": row.job_id,
            "status": row.status,
            "progress_pct": int(row.progress_pct or 0),
            "progress_stage": row.progress_stage or "",
            "published_transcript_rev_id": row.published_transcript_rev_id,
            "published_timedtext_rev_id": row.published_timedtext_rev_id,
            "created_at": _format_ts(row.created_at),
            "completed_at": _format_ts(row.completed_at),
        }


def get_existing_job_statuses_map(filenames: Sequence[str], language_code: str = "en") -> Dict[str, str]:
    """Batch lookup of existing job statuses by lowercase media filename."""
    ensure_transcription_table()
    lowered = [str(fn).strip().lower() for fn in filenames if str(fn).strip()]
    if not lowered:
        return {}
    clean_lang = str(language_code or "en").strip().lower() or "en"
    status_rank = case((TranscriptionJob.status.in_(["PENDING", "RUNNING"]), 0), else_=1)
    out: Dict[str, str] = {}
    with Session(engine) as session:
        stmt = (
            select(TranscriptionJob.media_filename, TranscriptionJob.status)
            .where(
                func.lower(TranscriptionJob.media_filename).in_(lowered),
                func.lower(TranscriptionJob.language_code) == clean_lang,
                TranscriptionJob.status.in_(["PENDING", "RUNNING", "COMPLETED"]),
            )
            .order_by(status_rank, desc(TranscriptionJob.created_at))
        )
        for fn, st in session.execute(stmt).all():
            key = str(fn).strip().lower()
            out.setdefault(key, str(st))
    return out


def inspect_media_url_with_db(raw_url: str, language_code: str = "en") -> Dict[str, Any]:
    res = inspect_media_url(raw_url, language_code=language_code)
    res["existing_job"] = find_existing_job_for_media(res["media_filename"], res["language_code"])
    return res


def _lock_file_path() -> Path:
    tmp_dir = Path(config.TRANSCRIPTION_TMP_DIR)
    tmp_dir.mkdir(parents=True, exist_ok=True)
    return tmp_dir / "transcription_worker.lock"


def is_worker_running() -> bool:
    if fcntl is None:
        return False
    lock_path = _lock_file_path()
    try:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
            return False
        except BlockingIOError:
            return True
        finally:
            os.close(fd)
    except OSError:
        return False


def spawn_transcription_worker() -> bool:
    """Spawns a detached `python -m src.transcription_worker` subprocess."""
    try:
        subprocess.Popen(
            [sys.executable, "-m", "src.transcription_worker"],
            cwd=str(config.BASE_DIR),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
        return True
    except Exception:
        return False


def _validate_and_resolve_targets(
    *,
    input_url: str,
    generate_transcript: bool,
    generate_subtitles: bool,
    target_transcript_title: Optional[str],
    target_timedtext_title: Optional[str],
    language_code: str,
) -> Dict[str, Any]:
    if not generate_transcript and not generate_subtitles:
        raise ValueError("Select at least one output to generate (Transcript and/or Subtitles).")

    inspected = inspect_media_url(input_url, language_code=language_code)
    eff_tr_title = re.sub(
        r"\s+",
        " ",
        str(target_transcript_title or inspected.get("target_transcript_title") or "").replace("_", " "),
    ).strip() or None
    existing_tr_rev = inspected.get("transcript_rev_id")
    existing_tr_ts = inspected.get("transcript_ts_level")
    existing_tr_wt = inspected.get("transcript_wikitext")

    if generate_transcript:
        if not eff_tr_title:
            raise ValueError(
                "Please specify the target bahai.works page title starting with 'Transcript:' (e.g., Transcript:Speaker Name/Talk Title)."
            )
        if not eff_tr_title.lower().startswith("transcript:") or not eff_tr_title.split(":", 1)[1].strip():
            raise ValueError("Target bahai.works title must be in the 'Transcript:' namespace.")
        eff_tr_title = f"Transcript:{eff_tr_title.split(':', 1)[1].strip()}"

        if eff_tr_title != inspected.get("target_transcript_title"):
            custom_info = fetch_page_info(eff_tr_title, api_url=API_URL, include_imageinfo=False)
            if custom_info.get("exists"):
                eff_tr_title = custom_info["title"]
                existing_tr_rev = custom_info.get("rev_id")
                existing_tr_wt = custom_info.get("wikitext")
                existing_tr_ts = detect_transcript_ts_level(existing_tr_wt)
            else:
                existing_tr_rev, existing_tr_wt, existing_tr_ts = None, None, None

    eff_tt_title = re.sub(
        r"\s+",
        " ",
        str(target_timedtext_title or inspected.get("target_timedtext_title") or "").replace("_", " "),
    ).strip() or None
    if generate_subtitles:
        if not eff_tt_title or not eff_tt_title.lower().startswith("timedtext:") or not eff_tt_title.lower().endswith(".srt"):
            raise ValueError("Target bahai.media subtitle title must match 'TimedText:<filename>.<lang>.srt'.")

    return {
        "inspected": inspected,
        "eff_tr_title": eff_tr_title,
        "eff_tt_title": eff_tt_title,
        "existing_tr_rev": existing_tr_rev,
        "existing_tr_ts": existing_tr_ts,
        "existing_tr_wt": existing_tr_wt,
    }


def create_transcription_job(
    *,
    input_url: str,
    generate_transcript: bool = True,
    generate_subtitles: bool = True,
    target_transcript_title: Optional[str] = None,
    target_timedtext_title: Optional[str] = None,
    language_code: str = "en",
    header_meta: Optional[Dict[str, Any]] = None,
    batch_group_id: Optional[str] = None,
    force_rerun: bool = False,
    spawn_worker: bool = True,
) -> Dict[str, Any]:
    ensure_transcription_table()
    resolved = _validate_and_resolve_targets(
        input_url=input_url,
        generate_transcript=generate_transcript,
        generate_subtitles=generate_subtitles,
        target_transcript_title=target_transcript_title,
        target_timedtext_title=target_timedtext_title,
        language_code=language_code,
    )
    inspected = resolved["inspected"]
    existing = find_existing_job_for_media(inspected["media_filename"], inspected["language_code"])
    if existing:
        fn_lbl = inspected["media_filename"]
        if existing["status"] in ("PENDING", "RUNNING"):
            raise ValueError(f"'{fn_lbl}' already has an active job ({existing['status']}).")
        if existing["status"] == "COMPLETED" and not force_rerun:
            raise ValueError(
                f"A completed transcription draft for '{fn_lbl}' already exists. Open it in the queue or check 'Re-run anyway'."
            )

    clean_meta = header_meta if isinstance(header_meta, dict) else {}
    job = TranscriptionJob(
        job_id=str(uuid.uuid4()),
        batch_group_id=batch_group_id,
        model_name=config.TRANSCRIPTION_GEMINI_MODEL,
        input_url=str(input_url).strip(),
        source_site=inspected["source_site"],
        media_filename=inspected["media_filename"],
        media_direct_url=inspected["media_direct_url"],
        media_mime=inspected["media_mime"],
        media_size_bytes=inspected.get("media_size_bytes"),
        media_duration_sec=inspected.get("media_duration_sec"),
        language_code=inspected["language_code"],
        target_transcript_title=resolved["eff_tr_title"],
        target_timedtext_title=resolved["eff_tt_title"],
        generate_transcript=bool(generate_transcript),
        generate_subtitles=bool(generate_subtitles),
        header_meta_json=json.dumps(clean_meta, ensure_ascii=False),
        existing_transcript_rev_id=resolved["existing_tr_rev"],
        existing_transcript_ts_level=resolved["existing_tr_ts"],
        existing_transcript_wikitext=resolved["existing_tr_wt"],
        existing_timedtext_rev_id=inspected.get("timedtext_rev_id"),
        existing_timedtext_srt=inspected.get("timedtext_srt"),
        status="PENDING",
        progress_pct=0,
        progress_stage=f"Queued for {config.TRANSCRIPTION_GEMINI_MODEL}",
    )
    with Session(engine) as session:
        session.add(job)
        session.commit()
        session.refresh(job)
        shaped = _shape_job(job, include_drafts=False)

    if spawn_worker:
        spawn_transcription_worker()
    return shaped


def create_bulk_transcription_jobs(
    *,
    items: Sequence[Dict[str, Any]],
    generate_transcript: bool = True,
    generate_subtitles: bool = True,
    language_code: str = "en",
) -> Dict[str, Any]:
    if not items:
        raise ValueError("Select at least one media file to queue.")
    if len(items) > 150:
        raise ValueError("A single bulk queue submission may contain at most 150 media files.")
    if not generate_transcript and not generate_subtitles:
        raise ValueError("Select at least one output (Transcript and/or Subtitles).")

    group_id = str(uuid.uuid4())
    queued: List[Dict[str, Any]] = []
    errors: List[Dict[str, str]] = []

    for entry in items:
        if not isinstance(entry, dict):
            continue
        url = str(entry.get("input_url") or "").strip()
        if not url:
            continue
        item_gen_tr = bool(entry.get("generate_transcript", generate_transcript))
        item_gen_srt = bool(entry.get("generate_subtitles", generate_subtitles))
        if not item_gen_tr and not item_gen_srt:
            continue
        try:
            created = create_transcription_job(
                input_url=url,
                generate_transcript=item_gen_tr,
                generate_subtitles=item_gen_srt,
                target_transcript_title=entry.get("target_transcript_title"),
                target_timedtext_title=entry.get("target_timedtext_title"),
                language_code=language_code,
                header_meta={
                    "author": str(entry.get("author") or ""),
                    "year": str(entry.get("year") or ""),
                },
                batch_group_id=group_id,
                spawn_worker=False,
            )
            queued.append(created)
        except Exception as exc:
            errors.append({"input_url": url, "error": str(exc)})

    if queued:
        spawn_transcription_worker()

    return {"batch_group_id": group_id, "queued_count": len(queued), "jobs": queued, "errors": errors}


def list_transcription_jobs(scope: str = "all", limit: int = 100) -> List[Dict[str, Any]]:
    ensure_transcription_table()
    cap = max(1, min(300, int(limit or 100)))
    eff = str(scope or "all").strip().lower()
    with Session(engine) as session:
        stmt = select(TranscriptionJob)
        if eff == "active":
            stmt = stmt.where(TranscriptionJob.status.in_(["PENDING", "RUNNING"]))
        elif eff == "unpublished":
            stmt = stmt.where(
                TranscriptionJob.status == "COMPLETED",
                (
                    (TranscriptionJob.generate_transcript.is_(True) & TranscriptionJob.published_transcript_rev_id.is_(None))
                    | (TranscriptionJob.generate_subtitles.is_(True) & TranscriptionJob.published_timedtext_rev_id.is_(None))
                ),
            )
        elif eff == "published":
            stmt = stmt.where(
                TranscriptionJob.status == "COMPLETED",
                (TranscriptionJob.published_transcript_rev_id.is_not(None) | TranscriptionJob.published_timedtext_rev_id.is_not(None)),
            )
        elif eff == "failed":
            stmt = stmt.where(TranscriptionJob.status == "FAILED")
        stmt = stmt.order_by(desc(TranscriptionJob.created_at)).limit(cap)
        rows = session.execute(stmt).scalars().all()
        return [_shape_job(r, include_drafts=False) for r in rows]


def get_transcription_job(job_id: str) -> Optional[Dict[str, Any]]:
    ensure_transcription_table()
    with Session(engine) as session:
        row = session.get(TranscriptionJob, str(job_id))
        return _shape_job(row, include_drafts=True) if row else None


def update_transcription_job_drafts(
    job_id: str,
    *,
    transcript_wikitext: Optional[str] = None,
    subtitles_srt: Optional[str] = None,
    target_transcript_title: Optional[str] = None,
    target_timedtext_title: Optional[str] = None,
) -> Dict[str, Any]:
    ensure_transcription_table()
    clean_tr_title: Optional[str] = None
    if target_transcript_title is not None:
        t = re.sub(r"\s+", " ", str(target_transcript_title).replace("_", " ")).strip()
        if not t.lower().startswith("transcript:") or not t.split(":", 1)[1].strip():
            raise ValueError("Target bahai.works page title must start with 'Transcript:'.")
        clean_tr_title = f"Transcript:{t.split(':', 1)[1].strip()}"

    clean_tt_title: Optional[str] = None
    if target_timedtext_title is not None:
        tt = re.sub(r"\s+", " ", str(target_timedtext_title).replace("_", " ")).strip()
        if not tt.lower().startswith("timedtext:") or not tt.lower().endswith(".srt"):
            raise ValueError("Target bahai.media subtitle title must match 'TimedText:<filename>.<lang>.srt'.")
        clean_tt_title = tt

    with Session(engine) as session:
        row = session.get(TranscriptionJob, str(job_id))
        if not row:
            raise LookupError("Transcription job not found.")
        if transcript_wikitext is not None:
            row.transcript_wikitext = transcript_wikitext
        if subtitles_srt is not None:
            row.subtitles_srt = subtitles_srt
        if clean_tr_title is not None:
            row.target_transcript_title = clean_tr_title
        if clean_tt_title is not None:
            row.target_timedtext_title = clean_tt_title
        row.updated_at = datetime.datetime.utcnow()
        session.commit()
        session.refresh(row)
        return _shape_job(row, include_drafts=True)


def retry_transcription_job(job_id: str, *, spawn_worker: bool = True) -> Dict[str, Any]:
    ensure_transcription_table()
    with Session(engine) as session:
        row = session.get(TranscriptionJob, str(job_id))
        if not row:
            raise LookupError("Transcription job not found.")
        row.status = "PENDING"
        row.progress_pct = 0
        row.progress_stage = f"Re-queued for {config.TRANSCRIPTION_GEMINI_MODEL}"
        row.error_message = None
        row.started_at = None
        row.completed_at = None
        row.updated_at = datetime.datetime.utcnow()
        session.commit()
        session.refresh(row)
        shaped = _shape_job(row, include_drafts=True)
    if spawn_worker:
        spawn_transcription_worker()
    return shaped


def delete_transcription_job(job_id: str) -> bool:
    ensure_transcription_table()
    with Session(engine) as session:
        row = session.get(TranscriptionJob, str(job_id))
        if not row:
            return False
        session.delete(row)
        session.commit()
        return True


def _publish_transcript_for_job(
    job: Dict[str, Any],
    *,
    add_file_backlink: bool,
    summary_clean: str,
) -> Dict[str, Any]:
    tr_title = str(job.get("target_transcript_title") or "").strip()
    tr_text = str(job.get("transcript_wikitext") or "").strip()
    if not tr_title or not tr_title.lower().startswith("transcript:"):
        raise ValueError("A valid 'Transcript:' title on bahai.works is required.")
    if not tr_text:
        raise ValueError("Transcript wikitext draft is empty.")

    live_tr = fetch_page_info(tr_title, api_url=API_URL, include_imageinfo=False)
    resp_data = upload_to_bahaiworks(tr_title, tr_text, summary=summary_clean)
    edit_res = resp_data.get("edit") or {}
    final_title = str(edit_res.get("title") or tr_title)
    new_rev = int(edit_res["newrevid"]) if edit_res.get("newrevid") is not None else live_tr.get("rev_id")
    old_rev = int(edit_res["oldrevid"]) if edit_res.get("oldrevid") else None
    nochange = "nochange" in edit_res

    backlink_done = False
    if add_file_backlink and job.get("media_filename"):
        backlink_done = ensure_works_backlink_on_media_file(
            media_filename=str(job["media_filename"]),
            transcript_title=final_title,
        )

    with Session(engine) as session:
        row = session.get(TranscriptionJob, str(job["job_id"]))
        if row:
            row.target_transcript_title = final_title
            if old_rev:
                row.existing_transcript_rev_id = old_rev
            if new_rev:
                row.published_transcript_rev_id = new_rev
            row.published_transcript_at = datetime.datetime.utcnow()
            row.file_backlink_added = bool(row.file_backlink_added or backlink_done)
            row.updated_at = datetime.datetime.utcnow()
            session.commit()

    return {
        "title": final_title,
        "rev_id": new_rev,
        "old_rev_id": old_rev,
        "nochange": nochange,
        "backlink_added": backlink_done,
        "page_url": build_wiki_page_url("bahaiworks", final_title),
        "diff_url": build_wiki_diff_url("bahaiworks", final_title, new_rev, old_rev),
    }


def _publish_subtitles_for_job(job: Dict[str, Any], *, summary_clean: str) -> Dict[str, Any]:
    tt_title = str(job.get("target_timedtext_title") or "").strip()
    srt_text = str(job.get("subtitles_srt") or "").strip()
    if not tt_title.lower().startswith("timedtext:") or not tt_title.lower().endswith(".srt"):
        raise ValueError("A valid 'TimedText:<filename>.<lang>.srt' title on bahai.media is required.")
    if not srt_text:
        raise ValueError("Subtitles (.srt) draft is empty.")

    live_tt = fetch_page_info(tt_title, api_url=MEDIA_API_URL, include_imageinfo=False)
    resp_data = upload_to_mediawiki(tt_title, srt_text, summary=summary_clean, api_url=MEDIA_API_URL)
    edit_res = resp_data.get("edit") or {}
    final_title = str(edit_res.get("title") or tt_title)
    new_rev = int(edit_res["newrevid"]) if edit_res.get("newrevid") is not None else live_tt.get("rev_id")
    old_rev = int(edit_res["oldrevid"]) if edit_res.get("oldrevid") else None
    nochange = "nochange" in edit_res

    with Session(engine) as session:
        row = session.get(TranscriptionJob, str(job["job_id"]))
        if row:
            row.target_timedtext_title = final_title
            if old_rev:
                row.existing_timedtext_rev_id = old_rev
            if new_rev:
                row.published_timedtext_rev_id = new_rev
            row.published_timedtext_at = datetime.datetime.utcnow()
            row.updated_at = datetime.datetime.utcnow()
            session.commit()

    return {
        "title": final_title,
        "rev_id": new_rev,
        "old_rev_id": old_rev,
        "nochange": nochange,
        "page_url": build_wiki_page_url("bahaimedia", final_title),
        "diff_url": build_wiki_diff_url("bahaimedia", final_title, new_rev, old_rev),
    }


def publish_transcription_job_to_wikis(
    job_id: str,
    *,
    publish_transcript: bool = False,
    publish_subtitles: bool = False,
    add_file_backlink: bool = False,
    edit_summary: str = "",
    transcript_wikitext: Optional[str] = None,
    subtitles_srt: Optional[str] = None,
    target_transcript_title: Optional[str] = None,
    target_timedtext_title: Optional[str] = None,
) -> Dict[str, Any]:
    if not publish_transcript and not publish_subtitles:
        raise ValueError("Select at least one destination to publish (Transcript and/or Subtitles).")

    if any(x is not None for x in (transcript_wikitext, subtitles_srt, target_transcript_title, target_timedtext_title)):
        update_transcription_job_drafts(
            job_id,
            transcript_wikitext=transcript_wikitext,
            subtitles_srt=subtitles_srt,
            target_transcript_title=target_transcript_title,
            target_timedtext_title=target_timedtext_title,
        )

    job = get_transcription_job(job_id)
    if not job:
        raise LookupError("Transcription job not found.")
    if job["status"] != "COMPLETED":
        raise ValueError("Only completed transcription jobs can be published to MediaWiki.")

    summary_clean = str(edit_summary or "AI-assisted transcription via Bahai.works Dashboard").strip()[:240]
    publish_results: Dict[str, Any] = {}
    if publish_transcript:
        publish_results["transcript"] = _publish_transcript_for_job(
            job, add_file_backlink=add_file_backlink, summary_clean=summary_clean
        )
    if publish_subtitles:
        publish_results["subtitles"] = _publish_subtitles_for_job(job, summary_clean=summary_clean)

    return {"job": get_transcription_job(job_id), "published": publish_results}


def bulk_publish_transcription_jobs(
    *,
    job_ids: Sequence[str],
    publish_transcript: bool = True,
    publish_subtitles: bool = True,
    add_file_backlink: bool = True,
    edit_summary: str = "",
) -> Dict[str, Any]:
    clean_ids = [str(j).strip() for j in (job_ids or []) if str(j).strip()]
    if not clean_ids:
        raise ValueError("Select at least one completed job to publish.")

    published_jobs: List[Dict[str, Any]] = []
    errors: List[Dict[str, str]] = []
    for jid in clean_ids:
        try:
            detail = get_transcription_job(jid)
            if not detail or detail.get("status") != "COMPLETED":
                continue
            do_tr = bool(publish_transcript and detail.get("generate_transcript") and detail.get("has_transcript_draft") and not detail.get("published_transcript_rev_id"))
            do_tt = bool(publish_subtitles and detail.get("generate_subtitles") and detail.get("has_subtitles_draft") and not detail.get("published_timedtext_rev_id"))
            if not do_tr and not do_tt:
                continue
            res = publish_transcription_job_to_wikis(
                jid,
                publish_transcript=do_tr,
                publish_subtitles=do_tt,
                add_file_backlink=bool(add_file_backlink and do_tr),
                edit_summary=edit_summary,
            )
            published_jobs.append(res["job"])
        except Exception as exc:
            errors.append({"job_id": jid, "error": str(exc)})
    return {"published_count": len(published_jobs), "jobs": published_jobs, "errors": errors}


# ==============================================================================
# DETACHED SINGLE-CONCURRENCY BACKGROUND WORKER LOOP
# ==============================================================================

def _recover_interrupted_running_jobs() -> None:
    with Session(engine) as session:
        rows = session.execute(select(TranscriptionJob).where(TranscriptionJob.status == "RUNNING")).scalars().all()
        for r in rows:
            r.status = "PENDING"
            r.progress_pct = 0
            r.progress_stage = "Re-queued after worker restart"
            r.started_at = None
            r.updated_at = datetime.datetime.utcnow()
        if rows:
            session.commit()


def _claim_next_pending_job() -> Optional[Dict[str, Any]]:
    with Session(engine) as session:
        row = (
            session.execute(
                select(TranscriptionJob)
                .where(TranscriptionJob.status == "PENDING")
                .order_by(TranscriptionJob.created_at.asc())
                .limit(1)
            )
            .scalar_one_or_none()
        )
        if not row:
            return None
        row.status = "RUNNING"
        row.started_at = datetime.datetime.utcnow()
        row.progress_pct = 5
        row.progress_stage = f"Preparing audio for {config.TRANSCRIPTION_GEMINI_MODEL}"
        row.error_message = None
        row.updated_at = datetime.datetime.utcnow()
        session.commit()
        session.refresh(row)
        return _shape_job(row, include_drafts=True)


def run_worker_drain_loop() -> int:
    ensure_transcription_table()
    lock_path = _lock_file_path()
    lock_fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
    if fcntl is not None:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(lock_fd)
            return 0

    processed = 0
    try:
        _recover_interrupted_running_jobs()
        while True:
            job = _claim_next_pending_job()
            if not job:
                break
            jid = job["job_id"]

            def _on_progress(pct: int, stage: str, done_c: int, tot_c: int) -> None:
                try:
                    with Session(engine) as psess:
                        prow = psess.get(TranscriptionJob, jid)
                        if prow:
                            prow.progress_pct = max(5, min(99, int(pct)))
                            prow.progress_stage = str(stage)[:200]
                            prow.chunks_completed = int(done_c)
                            prow.chunk_count = int(tot_c)
                            prow.updated_at = datetime.datetime.utcnow()
                            psess.commit()
                except Exception:
                    pass

            try:
                res = run_gemini_media_transcription(job, progress_cb=_on_progress)
                with Session(engine) as csess:
                    crow = csess.get(TranscriptionJob, jid)
                    if crow:
                        crow.status = "COMPLETED"
                        crow.progress_pct = 100
                        crow.progress_stage = "Ready for review & wiki publish"
                        crow.model_name = res.get("model_name") or crow.model_name
                        crow.media_size_bytes = res.get("media_size_bytes") or crow.media_size_bytes
                        crow.media_duration_sec = res.get("media_duration_sec") or crow.media_duration_sec
                        crow.chunk_count = int(res.get("chunk_count") or 0)
                        crow.chunks_completed = int(res.get("chunk_count") or 0)
                        crow.transcript_wikitext = res.get("transcript_wikitext")
                        crow.subtitles_srt = res.get("subtitles_srt")
                        crow.prompt_tokens = int(res.get("prompt_tokens") or 0)
                        crow.candidate_tokens = int(res.get("candidate_tokens") or 0)
                        crow.estimated_cost_usd = float(res.get("estimated_cost_usd") or 0.0)
                        crow.completed_at = datetime.datetime.utcnow()
                        crow.updated_at = datetime.datetime.utcnow()
                        csess.commit()
                processed += 1
            except Exception as exc:
                err_str = str(exc)[:1000]
                with Session(engine) as fsess:
                    frow = fsess.get(TranscriptionJob, jid)
                    if frow:
                        frow.status = "FAILED"
                        frow.progress_stage = "Failed"
                        frow.error_message = err_str
                        frow.completed_at = datetime.datetime.utcnow()
                        frow.updated_at = datetime.datetime.utcnow()
                        fsess.commit()
    finally:
        if fcntl is not None:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(lock_fd)
    return processed


if __name__ == "__main__":
    run_worker_drain_loop()
