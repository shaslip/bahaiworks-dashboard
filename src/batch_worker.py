import os
import json
import io
import threading
import fitz  # PyMuPDF
from PIL import Image
from src.gemini_processor import proofread_with_formatting, transcribe_with_document_ai, reformat_raw_text

_fitz_lock = threading.Lock()
_docai_semaphore = threading.Semaphore(10)
_checkpoint_lock = threading.Lock()
_file_locks = {}

def _get_file_lock(file_path):
    with _checkpoint_lock:
        if file_path not in _file_locks:
            _file_locks[file_path] = threading.Lock()
        return _file_locks[file_path]

def get_page_image_data(pdf_path, page_num_1_based):
    with _fitz_lock:
        if isinstance(pdf_path, fitz.Document):
            doc = pdf_path
            if doc.is_closed or page_num_1_based > len(doc):
                return None
            page = doc.load_page(page_num_1_based - 1)
            pix = page.get_pixmap(matrix=fitz.Matrix(2, 2))
            png_bytes = pix.tobytes("png")
        else:
            doc = fitz.open(pdf_path)
            if page_num_1_based > len(doc):
                doc.close()
                return None  
            
            page = doc.load_page(page_num_1_based - 1)
            pix = page.get_pixmap(matrix=fitz.Matrix(2, 2))
            png_bytes = pix.tobytes("png")
            doc.close()
    return Image.open(io.BytesIO(png_bytes))

def process_single_page(page_num, pdf_path, ocr_strategy, temp_file_path, shared_results, shared_log_list, log_prefix="", global_log_list=None, book_title=None, chapter_title=None):
    file_lock = _get_file_lock(temp_file_path)

    def _log(msg):
        shared_log_list.append(msg)
        if global_log_list is not None:
            global_log_list.append(f"{log_prefix}{msg}" if log_prefix else msg)

    with file_lock:
        existing_val = shared_results.get(str(page_num)) or shared_results.get(page_num)
        if existing_val and "ERROR" not in existing_val:
            _log(f"⏩ Skipping Page {page_num} (Already processed)")
            return True

    img = get_page_image_data(pdf_path, page_num)
    if img is None:
        doc_pages = None
        if isinstance(pdf_path, fitz.Document):
            with _fitz_lock:
                if not pdf_path.is_closed:
                    doc_pages = len(pdf_path)
        detail = (
            f"Page {page_num} out of range (PDF has only {doc_pages} pages)"
            if doc_pages is not None
            else f"Could not render Page {page_num} (out of range or unreadable PDF)"
        )
        with file_lock:
            _log(f"❌ SKIPPING Page {page_num} due to failure: {detail}")
            shared_results[str(page_num)] = ""
            atomic_tmp = f"{temp_file_path}.tmp"
            with open(atomic_tmp, "w", encoding="utf-8") as f:
                json.dump(shared_results, f)
            os.replace(atomic_tmp, temp_file_path)
        return False

    final_text = ""

    try:
        if ocr_strategy == "DocAI Only":
            _log(f"🤖 [DocAI Only Mode] Processing Page {page_num}...")
            with _docai_semaphore:
                raw_ocr = transcribe_with_document_ai(img)
            if "DOCAI_ERROR" in raw_ocr:
                _log(f"⚠️ DocAI Failed on Page {page_num}. Attempting Gemini Rescue...")
                final_text = proofread_with_formatting(img, book_title=book_title, chapter_title=chapter_title)
            else:
                final_text = reformat_raw_text(raw_ocr, book_title=book_title, chapter_title=chapter_title)
                if "FORMATTING_ERROR" in final_text:
                    _log(f"⚠️ DocAI Formatting Failed on Page {page_num}. Attempting Gemini Rescue...")
                    rescue_text = proofread_with_formatting(img, book_title=book_title, chapter_title=chapter_title)
                    if "GEMINI_ERROR" in rescue_text or "Recitation" in rescue_text or "Copyright" in rescue_text:
                        _log(f"⚠️ Rescue also failed on Page {page_num}. Saving RAW OCR text.")
                        final_text = raw_ocr + "\n\n"
                    else:
                        final_text = rescue_text
        else:
            final_text = proofread_with_formatting(img, book_title=book_title, chapter_title=chapter_title)
            is_gemini_error = "GEMINI_ERROR" in final_text or "Recitation" in final_text or "Copyright" in final_text

            if is_gemini_error:
                _log(f"⚠️ Page {page_num} blocked/failed on Gemini. Falling back to DocAI...")
                with _docai_semaphore:
                    raw_ocr = transcribe_with_document_ai(img)
                if "DOCAI_ERROR" in raw_ocr:
                    final_text = "DOCAI_ERROR"
                else:
                    formatted_text = reformat_raw_text(raw_ocr, book_title=book_title, chapter_title=chapter_title)
                    if "FORMATTING_ERROR" in formatted_text:
                        _log(f"⚠️ Formatting failed on Page {page_num}. Saving RAW OCR text.")
                        final_text = raw_ocr + "\n\n"
                    else:
                        final_text = formatted_text
    except Exception as e:
        _log(f"🚨 FATAL_RATE_LIMIT on Page {page_num}: {e}")
        return False

    system_error_flags = ["GEMINI_ERROR", "DOCAI_ERROR", "FORMATTING_ERROR"]
    with file_lock:
        if not final_text or any(flag in final_text for flag in system_error_flags):
            error_summary = final_text if final_text else "Empty Response"
            _log(f"❌ SKIPPING Page {page_num} due to failure: {error_summary}")
            shared_results[str(page_num)] = ""
        else:
            shared_results[str(page_num)] = final_text
            _log(f"✅ Saved Page {page_num} locally")

        atomic_tmp = f"{temp_file_path}.tmp"
        with open(atomic_tmp, "w", encoding="utf-8") as f:
            json.dump(shared_results, f)
        os.replace(atomic_tmp, temp_file_path)

    return True

def process_pdf_batch(batch_id, page_list, pdf_path, ocr_strategy, short_name, project_root, shared_log_list):
    gemini_consecutive_failures = 0
    docai_cooldown_pages = 0
    permanent_docai = False
    
    batch_file_path = os.path.join(project_root, f"temp_{short_name}_batch_{batch_id}.json")
    batch_results = {}
    
    if os.path.exists(batch_file_path):
        try:
            with open(batch_file_path, "r", encoding="utf-8") as f:
                saved_data = json.load(f)
                batch_results = {int(k): v for k, v in saved_data.items()}
        except json.JSONDecodeError:
            pass

    for page_num in page_list:
        if page_num in batch_results and batch_results[page_num] and "ERROR" not in batch_results[page_num]:
            shared_log_list.append(f"⏩ Skipping Page {page_num} (Already processed)")
            continue

        img = get_page_image_data(pdf_path, page_num)
        if img is None:
            continue
            
        final_text = ""
        force_docai = (ocr_strategy == "DocAI Only") or permanent_docai or (docai_cooldown_pages > 0)

        try:
            if force_docai:
                if ocr_strategy == "DocAI Only":
                    mode_label = "DocAI Only Mode"
                elif permanent_docai:
                    mode_label = "Permanent DocAI Fallback"
                else:
                    mode_label = f"Cooldown DocAI ({docai_cooldown_pages} left)"
                    docai_cooldown_pages -= 1
                    if docai_cooldown_pages == 0:
                        shared_log_list.append(f"🟢 Cooldown complete. Re-enabling Gemini for next page.")
                
                shared_log_list.append(f"🤖 [{mode_label}] Processing Page {page_num}...")
                
                with _docai_semaphore:
                    raw_ocr = transcribe_with_document_ai(img)
                if "DOCAI_ERROR" in raw_ocr:
                    shared_log_list.append(f"⚠️ DocAI Failed. Attempting Gemini Rescue...")
                    final_text = proofread_with_formatting(img)
                else:
                    final_text = reformat_raw_text(raw_ocr)
                    if "FORMATTING_ERROR" in final_text:
                        shared_log_list.append(f"⚠️ DocAI Formatting Failed. Attempting Gemini Rescue...")
                        rescue_text = proofread_with_formatting(img)
                        if "GEMINI_ERROR" in rescue_text or "Recitation" in rescue_text:
                            shared_log_list.append(f"⚠️ Rescue also failed. Saving RAW OCR text.")
                            final_text = raw_ocr + "\n\n"
                        else:
                            final_text = rescue_text

            else:
                final_text = proofread_with_formatting(img)
                is_gemini_error = "GEMINI_ERROR" in final_text or "Recitation" in final_text or "Copyright" in final_text

                if is_gemini_error:
                    gemini_consecutive_failures += 1
                    if gemini_consecutive_failures == 2:
                        docai_cooldown_pages = 5
                        shared_log_list.append(f"⚠️ 2 Consecutive Failures. Switching to DocAI for next 5 pages.")
                    elif gemini_consecutive_failures >= 3:
                        permanent_docai = True
                        shared_log_list.append(f"⛔ 3rd Strike. Switching to DocAI for remainder of batch.")
                    else:
                        shared_log_list.append(f"⚠️ Gemini Error ({gemini_consecutive_failures}/2). Retrying with DocAI...")

                    with _docai_semaphore:
                        raw_ocr = transcribe_with_document_ai(img)
                    if "DOCAI_ERROR" in raw_ocr:
                        final_text = "DOCAI_ERROR" 
                    else:
                        formatted_text = reformat_raw_text(raw_ocr)
                        if "FORMATTING_ERROR" in formatted_text:
                            shared_log_list.append(f"⚠️ Formatting failed. Saving RAW OCR text.")
                            final_text = raw_ocr + "\n\n"
                        else:
                            final_text = formatted_text
                else:
                    gemini_consecutive_failures = 0
        except Exception as e:
            shared_log_list.append(f"🚨 FATAL_RATE_LIMIT on Page {page_num}: {e}")
            return False

        system_error_flags = ["GEMINI_ERROR", "DOCAI_ERROR", "FORMATTING_ERROR"]
        if not final_text or any(flag in final_text for flag in system_error_flags):
            error_summary = final_text if final_text else "Empty Response"
            shared_log_list.append(f"❌ SKIPPING Page {page_num} due to failure: {error_summary}")
            batch_results[page_num] = "" 
        else:
            batch_results[page_num] = final_text
            shared_log_list.append(f"✅ Saved Page {page_num} locally")

        with open(batch_file_path, "w", encoding="utf-8") as f:
            json.dump(batch_results, f)

    return True
