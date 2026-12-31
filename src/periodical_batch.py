import base64
import concurrent.futures
import io
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import fitz  # PyMuPDF
from PIL import Image
from google.genai import types

from src.batch_worker import _fitz_lock, process_single_page
from src.config import BASE_DIR
from src.gemini_processor import (
    MODEL_NAME,
    build_proofread_formatting_prompt,
    get_gemini_client,
)

PERIODICAL_BATCH_STATE_PATH: Path = BASE_DIR / "periodical_batch_jobs.json"
PERIODICAL_BATCH_TMP_DIR: Path = BASE_DIR / "batch_tmp"

TERMINAL_STATES = {
    "JOB_STATE_SUCCEEDED",
    "JOB_STATE_PARTIALLY_SUCCEEDED",
    "JOB_STATE_FAILED",
    "JOB_STATE_CANCELLED",
    "JOB_STATE_EXPIRED",
}


def load_periodical_batch_registry(
    state_path: Path = PERIODICAL_BATCH_STATE_PATH,
) -> list[dict[str, Any]]:
    if not state_path.exists():
        return []
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def save_periodical_batch_registry(
    runs: list[dict[str, Any]],
    state_path: Path = PERIODICAL_BATCH_STATE_PATH,
) -> None:
    tmp_path = Path(f"{state_path}.tmp")
    tmp_path.write_text(json.dumps(runs, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp_path, state_path)


def _render_pdf_page_jpeg_b64(doc: fitz.Document, page_num_1_based: int, jpeg_quality: int = 85) -> str:
    """Renders a 1-based PDF page at 2x scale to a base64-encoded JPEG string."""
    page = doc.load_page(page_num_1_based - 1)
    pix = page.get_pixmap(matrix=fitz.Matrix(2, 2))
    img = Image.open(io.BytesIO(pix.tobytes("png")))
    if img.mode != "RGB":
        img = img.convert("RGB")
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=jpeg_quality, optimize=True)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _build_batch_request_line(key: str, prompt: str, jpeg_b64: str) -> str:
    """Builds one JSONL line for the Gemini Batch API generateContent endpoint."""
    payload = {
        "key": key,
        "request": {
            "contents": [
                {
                    "role": "user",
                    "parts": [
                        {"text": prompt},
                        {
                            "inline_data": {
                                "mime_type": "image/jpeg",
                                "data": jpeg_b64,
                            }
                        },
                    ],
                }
            ]
        },
    }
    return json.dumps(payload, ensure_ascii=False)


def _load_existing_checkpoint(temp_master_path: str) -> dict[str, str]:
    if not os.path.exists(temp_master_path):
        return {}
    try:
        with open(temp_master_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return {str(k): v for k, v in data.items() if isinstance(v, str) and v.strip()}
    except Exception:
        return {}


def _save_checkpoint_atomic(temp_master_path: str, results: dict[str, str]) -> None:
    tmp_path = f"{temp_master_path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(results, f, ensure_ascii=False)
    os.replace(tmp_path, temp_master_path)


def _upload_and_create_shard(
    client,
    jsonl_path: Path,
    run_label: str,
    shard_idx: int,
    count: int,
) -> dict[str, Any]:
    """Uploads a single JSONL shard via Gemini Files API and submits a Batch job."""
    uploaded = client.files.upload(
        file=str(jsonl_path),
        config=types.UploadFileConfig(
            display_name=f"{run_label}-shard-{shard_idx + 1}.jsonl",
            mime_type="application/jsonl",
        ),
    )
    job = client.batches.create(
        model=MODEL_NAME,
        src=uploaded.name,
        config=types.CreateBatchJobConfig(display_name=f"{run_label}-shard-{shard_idx + 1}"),
    )
    try:
        jsonl_path.unlink(missing_ok=True)
    except OSError:
        pass
    return {
        "shard_index": shard_idx,
        "job_name": job.name,
        "input_file_name": uploaded.name,
        "state": getattr(job.state, "name", str(job.state)),
        "page_count": count,
        "ingested": False,
    }


def _collect_uncached_work_items(
    prepared_issues: list[dict[str, Any]],
) -> tuple[list[tuple[int, int]], int, int]:
    """Returns (work_items, total_pages, cached_count) skipping already-checkpointed pages."""
    work_items: list[tuple[int, int]] = []
    cached_count = 0
    total_pages = 0
    for issue_pos, issue in enumerate(prepared_issues):
        existing = _load_existing_checkpoint(issue["temp_master_path"])
        pages = issue.get("pages_to_process") or list(range(1, issue["page_count"] + 1))
        total_pages += len(pages)
        for p in pages:
            if str(p) in existing:
                cached_count += 1
            else:
                work_items.append((issue_pos, p))
    return work_items, total_pages, cached_count




def submit_periodical_batch_run(
    prepared_issues: list[dict[str, Any]],
    base_title: str,
    copyright_mode: str = "1) Open (No tag)",
    shard_size: int = 500,
    max_shard_bytes: int = 250 * 1024 * 1024,
    jpeg_quality: int = 85,
    display_name: str | None = None,
    state_path: Path = PERIODICAL_BATCH_STATE_PATH,
    tmp_dir: Path = PERIODICAL_BATCH_TMP_DIR,
    progress_callback: Callable[[str, float], None] | None = None,
) -> dict[str, Any]:
    """
    Renders uncached pages across `prepared_issues` into sharded JSONL files,
    uploads each shard to Gemini Files API, submits async Batch API jobs (50% off),
    cleans up local JSONL files, and persists the Batch Run record.
    """
    if not prepared_issues:
        raise ValueError("No issues provided for batch submission.")

    tmp_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    run_id = f"pbatch-{ts}"
    clean_base = re.sub(r'[^A-Za-z0-9_-]+', '_', base_title).strip('_') or "periodical"
    run_label = display_name or f"{clean_base}-{ts}"

    work_items, total_pages, cached_count = _collect_uncached_work_items(prepared_issues)
    if not work_items:
        raise ValueError(
            f"All {total_pages} selected pages are already present in local checkpoints — nothing to submit."
        )

    client = get_gemini_client(timeout_ms=300_000)
    default_book_title = base_title.split("/")[0].replace("_", " ").strip()
    prompt_cache: dict[tuple[str | None, str | None], str] = {}
    shards: list[dict[str, Any]] = []

    shard_idx = 0
    shard_count = 0
    shard_bytes = 0
    current_jsonl_path = tmp_dir / f"{run_id}_shard_{shard_idx}.jsonl"
    jsonl_file = open(current_jsonl_path, "w", encoding="utf-8")

    open_doc_pos: int | None = None
    open_doc: fitz.Document | None = None
    rendered_so_far = 0

    try:
        for issue_pos, page_num in work_items:
            issue = prepared_issues[issue_pos]
            if open_doc_pos != issue_pos:
                if open_doc is not None:
                    open_doc.close()
                open_doc = fitz.open(issue["pdf_path"])
                open_doc_pos = issue_pos

            issue_book = issue.get("book_title") or default_book_title
            page_to_ch = issue.get("page_to_chapter") or {}
            ch_title = page_to_ch.get(str(page_num)) or page_to_ch.get(page_num) or issue.get("chapter_title")
            p_key = (issue_book, ch_title)
            if p_key not in prompt_cache:
                prompt_cache[p_key] = build_proofread_formatting_prompt(
                    book_title=issue_book,
                    chapter_title=ch_title,
                )

            jpeg_b64 = _render_pdf_page_jpeg_b64(open_doc, page_num, jpeg_quality=jpeg_quality)
            line = _build_batch_request_line(f"{issue_pos}||{page_num}", prompt_cache[p_key], jpeg_b64) + "\n"
            line_bytes = len(line.encode("utf-8"))

            if shard_count > 0 and (shard_count >= shard_size or (shard_bytes + line_bytes) > max_shard_bytes):
                jsonl_file.close()
                if progress_callback:
                    mb = current_jsonl_path.stat().st_size / (1024 * 1024)
                    progress_callback(
                        f"☁️ Uploading shard {shard_idx + 1} ({shard_count} pages, {mb:.1f} MB)...",
                        min(0.95, 0.05 + 0.90 * (rendered_so_far / len(work_items))),
                    )
                shards.append(_upload_and_create_shard(client, current_jsonl_path, run_label, shard_idx, shard_count))
                shard_idx += 1
                shard_count = 0
                shard_bytes = 0
                current_jsonl_path = tmp_dir / f"{run_id}_shard_{shard_idx}.jsonl"
                jsonl_file = open(current_jsonl_path, "w", encoding="utf-8")

            jsonl_file.write(line)
            shard_count += 1
            shard_bytes += line_bytes
            rendered_so_far += 1

            if progress_callback and (rendered_so_far % 20 == 0 or rendered_so_far == len(work_items)):
                progress_callback(
                    f"🖼️ Rendering pages for Batch API: {rendered_so_far} / {len(work_items)} (shard {shard_idx + 1})...",
                    min(0.92, 0.05 + 0.85 * (rendered_so_far / len(work_items))),
                )

        jsonl_file.close()
        if shard_count > 0:
            if progress_callback:
                mb = current_jsonl_path.stat().st_size / (1024 * 1024)
                progress_callback(f"☁️ Uploading final shard {shard_idx + 1} ({shard_count} pages, {mb:.1f} MB)...", 0.96)
            shards.append(_upload_and_create_shard(client, current_jsonl_path, run_label, shard_idx, shard_count))
    finally:
        if not jsonl_file.closed:
            jsonl_file.close()
        if open_doc is not None and not open_doc.is_closed:
            open_doc.close()

    record: dict[str, Any] = {
        "run_id": run_id,
        "display_name": run_label,
        "base_title": base_title,
        "copyright_mode": copyright_mode,
        "model": MODEL_NAME,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "total_issues": len(prepared_issues),
        "total_pages": total_pages,
        "submitted_pages": len(work_items),
        "cached_pages": cached_count,
        "shards": shards,
        "issues": prepared_issues,
        "completed": False,
    }
    registry = load_periodical_batch_registry(state_path)
    registry.insert(0, record)
    save_periodical_batch_registry(registry, state_path)

    if progress_callback:
        progress_callback(f"✅ Submitted {len(shards)} batch shard(s) ({len(work_items)} pages)!", 1.0)
    return record


def refresh_periodical_batch_run(
    run_id: str,
    state_path: Path = PERIODICAL_BATCH_STATE_PATH,
) -> dict[str, Any]:
    """Polls all shard jobs in a Batch Run, persists updated states, and returns the updated run record."""
    registry = load_periodical_batch_registry(state_path)
    target_run = next((r for r in registry if r.get("run_id") == run_id), None)
    if target_run is None:
        raise ValueError(f"Batch run '{run_id}' not found.")

    client = get_gemini_client(timeout_ms=120_000)
    for shard in target_run.get("shards", []):
        if shard.get("state") in TERMINAL_STATES:
            continue
        job = client.batches.get(name=shard["job_name"])
        shard["state"] = getattr(job.state, "name", str(job.state))
        if getattr(job, "error", None):
            shard["error"] = str(job.error)
        dest = getattr(job, "dest", None)
        if dest is not None and getattr(dest, "file_name", None):
            shard["output_file_name"] = dest.file_name

    target_run["updated_at"] = datetime.now(timezone.utc).isoformat()
    save_periodical_batch_registry(registry, state_path)
    return target_run


def _extract_text_from_batch_response_obj(obj: dict[str, Any]) -> tuple[str | None, str | None]:
    """
    Extracts clean proofread text from one Gemini Batch output JSONL object.
    Returns (text, fallback_reason). If fallback_reason is non-None, the page needs DocAI fallback.
    """
    if obj.get("error"):
        return None, f"API error: {obj['error']}"

    resp = obj.get("response") or {}
    prompt_fb = resp.get("promptFeedback") or resp.get("prompt_feedback") or {}
    if prompt_fb.get("blockReason") or prompt_fb.get("block_reason"):
        return None, f"Prompt blocked: {prompt_fb.get('blockReason') or prompt_fb.get('block_reason')}"

    cands = resp.get("candidates") or []
    if not cands:
        return None, "No candidates returned"

    first = cands[0]
    finish_reason = str(first.get("finishReason") or first.get("finish_reason") or "").upper()
    if any(flag in finish_reason for flag in ("RECITATION", "SAFETY", "PROHIBITED", "SPII")):
        return None, f"Blocked ({finish_reason})"

    parts = (first.get("content") or {}).get("parts") or []
    raw_text = "".join(str(p.get("text", "")) for p in parts if isinstance(p, dict)).strip()
    if not raw_text:
        return None, f"Empty response ({finish_reason or 'UNKNOWN'})"

    clean_text = re.sub(r'^[ \t]+', '', raw_text, flags=re.MULTILINE)
    return clean_text, None


def mark_batch_issue_uploaded(
    run_id: str,
    wiki_title: str,
    state_path: Path = PERIODICAL_BATCH_STATE_PATH,
) -> None:
    registry = load_periodical_batch_registry(state_path)
    for run in registry:
        if run.get("run_id") == run_id:
            for iss in run.get("issues", []):
                if iss.get("wiki_title") == wiki_title:
                    iss["uploaded"] = True
            run["completed"] = all(iss.get("uploaded") for iss in run.get("issues", []))
            run["updated_at"] = datetime.now(timezone.utc).isoformat()
            break
    save_periodical_batch_registry(registry, state_path)


def cancel_periodical_batch_run(
    run_id: str,
    state_path: Path = PERIODICAL_BATCH_STATE_PATH,
) -> dict[str, Any]:
    registry = load_periodical_batch_registry(state_path)
    target_run = next((r for r in registry if r.get("run_id") == run_id), None)
    if target_run is None:
        raise ValueError(f"Batch run '{run_id}' not found.")

    client = get_gemini_client(timeout_ms=60_000)
    for shard in target_run.get("shards", []):
        if shard.get("state") not in TERMINAL_STATES:
            try:
                client.batches.cancel(name=shard["job_name"])
            except Exception:
                pass
            shard["state"] = "JOB_STATE_CANCELLED"

    target_run["updated_at"] = datetime.now(timezone.utc).isoformat()
    save_periodical_batch_registry(registry, state_path)
    return target_run


def remove_periodical_batch_run(
    run_id: str,
    state_path: Path = PERIODICAL_BATCH_STATE_PATH,
) -> None:
    registry = load_periodical_batch_registry(state_path)
    registry = [r for r in registry if r.get("run_id") != run_id]
    save_periodical_batch_registry(registry, state_path)


def ingest_periodical_batch_results(
    run_id: str,
    state_path: Path = PERIODICAL_BATCH_STATE_PATH,
    progress_callback: Callable[[str, float], None] | None = None,
) -> tuple[dict[str, Any], int, list[tuple[int, int, str]]]:
    """
    Downloads output JSONL files for all succeeded shards in `run_id`, saves valid
    page texts into each issue's `temp_master_*.json` checkpoint, and returns:
      (updated_run, ingested_page_count, fallback_items)
    where `fallback_items` is a list of `(issue_pos, page_num, reason)` needing DocAI rescue.
    """
    registry = load_periodical_batch_registry(state_path)
    target_run = next((r for r in registry if r.get("run_id") == run_id), None)
    if target_run is None:
        raise ValueError(f"Batch run '{run_id}' not found.")

    client = get_gemini_client(timeout_ms=300_000)
    issues = target_run.get("issues", [])
    issue_checkpoints: dict[int, dict[str, str]] = {
        idx: _load_existing_checkpoint(issue["temp_master_path"])
        for idx, issue in enumerate(issues)
    }

    shards = target_run.get("shards", [])
    ingested_count = 0
    fallback_by_key: dict[tuple[int, int], str] = {}

    for s_idx, shard in enumerate(shards):
        if shard.get("ingested"):
            continue
        if progress_callback:
            progress_callback(
                f"⬇️ Downloading shard {s_idx + 1} / {len(shards)}...",
                (s_idx / max(len(shards), 1)),
            )
        job = client.batches.get(name=shard["job_name"])
        shard["state"] = getattr(job.state, "name", str(job.state))
        dest = getattr(job, "dest", None)
        dest_file = getattr(dest, "file_name", None) if dest else shard.get("output_file_name")
        if dest_file:
            shard["output_file_name"] = dest_file

        if shard["state"] not in ("JOB_STATE_SUCCEEDED", "JOB_STATE_PARTIALLY_SUCCEEDED") or not dest_file:
            continue

        raw_bytes = client.files.download(file=dest_file)
        for line in raw_bytes.decode("utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            req_key = str(obj.get("key", ""))
            if "||" not in req_key:
                continue
            try:
                issue_pos_str, page_num_str = req_key.split("||", 1)
                issue_pos = int(issue_pos_str)
                page_num = int(page_num_str)
            except ValueError:
                continue

            if issue_pos not in issue_checkpoints or issues[issue_pos].get("uploaded"):
                continue

            text, reason = _extract_text_from_batch_response_obj(obj)
            if text is not None:
                issue_checkpoints[issue_pos][str(page_num)] = text
                ingested_count += 1
            else:
                fallback_by_key[(issue_pos, page_num)] = reason or "Unknown error"

        shard["ingested"] = True

    for issue_pos, issue in enumerate(issues):
        if issue.get("uploaded"):
            continue
        ckpt = issue_checkpoints[issue_pos]
        if ckpt:
            _save_checkpoint_atomic(issue["temp_master_path"], ckpt)
        pages = issue.get("pages_to_process") or list(range(1, issue["page_count"] + 1))
        for p in pages:
            if str(p) not in ckpt and (issue_pos, p) not in fallback_by_key:
                fallback_by_key[(issue_pos, p)] = "Missing from batch output"

    target_run["updated_at"] = datetime.now(timezone.utc).isoformat()
    save_periodical_batch_registry(registry, state_path)

    fallback_items = sorted(
        [(pos, pg, reason) for (pos, pg), reason in fallback_by_key.items()],
        key=lambda x: (x[0], x[1]),
    )
    if progress_callback:
        progress_callback(
            f"✅ Ingested {ingested_count} page(s); {len(fallback_items)} page(s) queued for DocAI fallback.",
            1.0,
        )
    return target_run, ingested_count, fallback_items


def run_docai_fallback_for_items(
    issues: list[dict[str, Any]],
    fallback_items: list[tuple[int, int, str]],
    max_workers: int = 10,
    progress_callback: Callable[[int, int], None] | None = None,
) -> int:
    """Runs DocAI-only fallback concurrently for pages blocked or missing from Gemini Batch output."""
    if not fallback_items:
        return 0

    by_issue: dict[int, list[int]] = {}
    for issue_pos, page_num, _ in fallback_items:
        by_issue.setdefault(issue_pos, []).append(page_num)

    total_fb = len(fallback_items)
    done_fb = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as ex:
        open_docs: dict[int, fitz.Document] = {}
        futures = []
        try:
            for issue_pos, p_list in by_issue.items():
                iss = issues[issue_pos]
                ckpt = _load_existing_checkpoint(iss["temp_master_path"])
                doc = fitz.open(iss["pdf_path"])
                open_docs[issue_pos] = doc
                shared_logs: list[str] = []
                page_to_ch = iss.get("page_to_chapter") or {}
                b_title = iss.get("book_title")
                for pg in p_list:
                    ch_title = page_to_ch.get(str(pg)) or page_to_ch.get(pg) or iss.get("chapter_title")
                    futures.append(
                        ex.submit(
                            process_single_page,
                            pg,
                            doc,
                            "DocAI Only",
                            iss["temp_master_path"],
                            ckpt,
                            shared_logs,
                            book_title=b_title,
                            chapter_title=ch_title,
                        )
                    )
            for _ in concurrent.futures.as_completed(futures):
                done_fb += 1
                if progress_callback:
                    progress_callback(done_fb, total_fb)
        finally:
            with _fitz_lock:
                for doc in open_docs.values():
                    if not doc.is_closed:
                        doc.close()
    return done_fb
