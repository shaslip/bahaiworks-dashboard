import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import fitz

from src.periodical_batch import (
    ingest_periodical_batch_results,
    load_periodical_batch_registry,
    refresh_periodical_batch_run,
    submit_periodical_batch_run,
)


def _make_pdf(path: Path, pages: int) -> None:
    doc = fitz.open()
    for i in range(pages):
        p = doc.new_page()
        p.insert_text((72, 72), f"Sample text on page {i + 1}")
    doc.save(str(path))
    doc.close()


class _FakeFilesAPI:
    def __init__(self, output_payloads: dict[str, bytes]):
        self.uploaded_lines: list[list[dict]] = []
        self.output_payloads = output_payloads

    def upload(self, file, config=None):
        lines = [json.loads(ln) for ln in Path(file).read_text(encoding="utf-8").splitlines() if ln.strip()]
        idx = len(self.uploaded_lines)
        self.uploaded_lines.append(lines)
        return SimpleNamespace(name=f"files/in-{idx}")

    def download(self, file):
        return self.output_payloads[file]


class _FakeBatchesAPI:
    def __init__(self):
        self.created = []
        self.states = {}
        self.output_files = {}

    def create(self, model, src, config=None):
        idx = len(self.created)
        job_name = f"batches/job-{idx}"
        self.created.append((model, src, config))
        self.states[job_name] = "JOB_STATE_PENDING"
        return SimpleNamespace(name=job_name, state=SimpleNamespace(name="JOB_STATE_PENDING"))

    def get(self, name):
        st = self.states[name]
        out_f = self.output_files.get(name)


class TestPeriodicalBatch(unittest.TestCase):
    def test_sharded_submit_refresh_ingest_and_recitation_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            pdf1 = tmp_path / "issue1.pdf"
            pdf2 = tmp_path / "issue2.pdf"
            _make_pdf(pdf1, 3)
            _make_pdf(pdf2, 2)

            ckpt1 = str(tmp_path / "temp_master_issue1.json")
            ckpt2 = str(tmp_path / "temp_master_issue2.json")
            state_path = tmp_path / "batch_jobs.json"
            batch_tmp = tmp_path / "batch_tmp"

            prepared = [
                {
                    "idx": 0,
                    "wiki_title": "Bahá’í Canada/Series1/Volume 1/Issue 1/Text",
                    "wiki_pdf_name": "Bahai_Canada_Vol1_No1-Series1.pdf",
                    "pdf_path": str(pdf1),
                    "short_name": "issue1.pdf",
                    "page_count": 3,
                    "pages_to_process": [1, 2, 3],
                    "wip_file_path": str(tmp_path / "wip_1.txt"),
                    "temp_master_path": ckpt1,
                    "uploaded": False,
                },
                {
                    "idx": 1,
                    "wiki_title": "Bahá’í Canada/Series1/Volume 1/Issue 2/Text",
                    "wiki_pdf_name": "Bahai_Canada_Vol1_No2-Series1.pdf",
                    "pdf_path": str(pdf2),
                    "short_name": "issue2.pdf",
                    "page_count": 2,
                    "pages_to_process": [1, 2],
                    "wip_file_path": str(tmp_path / "wip_2.txt"),
                    "temp_master_path": ckpt2,
                    "uploaded": False,
                },
            ]

            out_shard_0 = "\n".join([
                json.dumps({"key": "0||1", "response": {"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": "  Page 1 clean"}]}}]}}),
                json.dumps({"key": "0||2", "response": {"candidates": [{"finishReason": "RECITATION", "content": {"parts": []}}]}}),
            ]).encode("utf-8")
            out_shard_1 = "\n".join([
                json.dumps({"key": "0||3", "response": {"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": "Page 3 clean"}]}}]}}),
                json.dumps({"key": "1||1", "response": {"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": "Issue 2 Page 1"}]}}]}}),
            ]).encode("utf-8")
            out_shard_2 = "\n".join([
                json.dumps({"key": "1||2", "response": {"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": "--BLANK--"}]}}]}}),
            ]).encode("utf-8")

            fake_files = _FakeFilesAPI({"files/out-0": out_shard_0, "files/out-1": out_shard_1, "files/out-2": out_shard_2})
            fake_batches = _FakeBatchesAPI()
            fake_client = SimpleNamespace(files=fake_files, batches=fake_batches)

            with patch("src.periodical_batch.get_gemini_client", return_value=fake_client):
                rec = submit_periodical_batch_run(
                    prepared_issues=prepared,
                    base_title="Bahá’í_Canada/Series1",
                    shard_size=2,
                    state_path=state_path,
                    tmp_dir=batch_tmp,
                )

                # 5 pages with shard_size=2 -> 3 shards (2, 2, 1)
                self.assertEqual(len(rec["shards"]), 3)
                self.assertEqual(rec["submitted_pages"], 5)
                self.assertEqual(len(fake_files.uploaded_lines), 3)
                self.assertEqual(list(batch_tmp.glob("*.jsonl")), [])

                for i in range(3):
                    fake_batches.states[f"batches/job-{i}"] = "JOB_STATE_SUCCEEDED"
                    fake_batches.output_files[f"batches/job-{i}"] = f"files/out-{i}"

                refreshed = refresh_periodical_batch_run(rec["run_id"], state_path=state_path)
                self.assertTrue(all(s["state"] == "JOB_STATE_SUCCEEDED" for s in refreshed["shards"]))

                _, ingested_cnt, fallbacks = ingest_periodical_batch_results(rec["run_id"], state_path=state_path)
                self.assertEqual(ingested_cnt, 4)
                self.assertEqual(len(fallbacks), 1)
                self.assertEqual(fallbacks[0][:2], (0, 2))
                self.assertIn("RECITATION", fallbacks[0][2])

                saved1 = json.loads(Path(ckpt1).read_text(encoding="utf-8"))
                saved2 = json.loads(Path(ckpt2).read_text(encoding="utf-8"))
                self.assertEqual(saved1["1"], "Page 1 clean")
                self.assertNotIn("2", saved1)
                self.assertEqual(saved1["3"], "Page 3 clean")
                self.assertEqual(saved2["1"], "Issue 2 Page 1")
                self.assertEqual(saved2["2"], "--BLANK--")
                self.assertEqual(len(load_periodical_batch_registry(state_path)), 1)


if __name__ == "__main__":
    unittest.main()

        dest = SimpleNamespace(file_name=out_f) if out_f else None
        return SimpleNamespace(name=name, state=SimpleNamespace(name=st), dest=dest, error=None)
