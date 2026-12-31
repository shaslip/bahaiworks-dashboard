import json
import os
import tempfile
import unittest
import fitz

from src.batch_worker import process_single_page
from src.pdf_resolver import (
    build_vol_iss_pdf_index,
    find_all_local_pdfs,
    find_local_pdf,
    format_pdf_candidate_label,
    get_pdf_page_count,
    inspect_master_json,
    resolve_local_pdf_for_wiki,
    resolve_pdf_candidates,
)


def _create_dummy_pdf(path, num_pages):
    doc = fitz.open()
    for _ in range(num_pages):
        doc.new_page()
    doc.save(path)
    doc.close()


class TestPdfResolver(unittest.TestCase):
    def test_multiple_matches_do_not_guess_until_user_chooses(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            pamphlet_dir = os.path.join(tmpdir, "3.Pamphlets")
            book_dir = os.path.join(tmpdir, "HuddlestonJohn")
            os.makedirs(pamphlet_dir)
            os.makedirs(book_dir)

            pamphlet_pdf = os.path.join(pamphlet_dir, "The_Earth_is_But_One_Country.pdf")
            book_pdf = os.path.join(book_dir, "The_Earth_is_but_One_Country.pdf")
            _create_dummy_pdf(pamphlet_pdf, 4)
            _create_dummy_pdf(book_pdf, 12)

            all_matches = find_all_local_pdfs("The_Earth_is_but_One_Country.pdf", tmpdir)
            self.assertEqual(all_matches, sorted([pamphlet_pdf, book_pdf]))

            # Must not guess when 2+ candidates exist
            self.assertIsNone(find_local_pdf("The_Earth_is_but_One_Country.pdf", tmpdir))

            state = {"master_pdf": "The_Earth_is_but_One_Country.pdf"}
            resolved, candidates = resolve_pdf_candidates(state, tmpdir)
            self.assertIsNone(resolved)
            self.assertEqual(candidates, sorted([pamphlet_pdf, book_pdf]))

            # Once user picks the real book, custom_pdf_path resolves while still returning all candidates
            state["custom_pdf_path"] = book_pdf
            resolved2, candidates2 = resolve_pdf_candidates(state, tmpdir)
            self.assertEqual(resolved2, book_pdf)
            self.assertEqual(candidates2, sorted([pamphlet_pdf, book_pdf]))

            self.assertEqual(get_pdf_page_count(pamphlet_pdf), 4)
            self.assertEqual(get_pdf_page_count(book_pdf), 12)
            self.assertIn("12 pages", format_pdf_candidate_label(book_pdf))

    def test_single_match_resolves_automatically(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            only_pdf = os.path.join(tmpdir, "Unique_Book.pdf")
            _create_dummy_pdf(only_pdf, 5)

            self.assertEqual(find_local_pdf("Unique_Book.pdf", tmpdir), only_pdf)
            resolved, candidates = resolve_pdf_candidates({"master_pdf": "Unique_Book.pdf"}, tmpdir)
            self.assertEqual(resolved, only_pdf)
            self.assertEqual(candidates, [only_pdf])

    def test_inspect_master_json_rejects_empty_file(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            master_path = os.path.join(tmpdir, "master_Test.pdf.json")
            with open(master_path, "w", encoding="utf-8") as f:
                json.dump({}, f)

            info = inspect_master_json(master_path, [8, 9, 10])
            self.assertTrue(info["exists"])
            self.assertTrue(info["valid_json"])
            self.assertEqual(info["matched_pages"], 0)
            self.assertEqual(info["missing_pages"], [8, 9, 10])
            self.assertFalse(info["is_ready"])

            with open(master_path, "w", encoding="utf-8") as f:
                json.dump({"8": "Hello", "9": "   ", "10": "World"}, f)

            info2 = inspect_master_json(master_path, [8, 9, 10])
            self.assertTrue(info2["is_ready"])
            self.assertEqual(info2["matched_pages"], 2)
            self.assertEqual(info2["missing_pages"], [9])

    def test_process_single_page_out_of_range_logs_error(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            short_pdf = os.path.join(tmpdir, "short.pdf")
            temp_json = os.path.join(tmpdir, "temp_master.json")
            _create_dummy_pdf(short_pdf, 3)

            shared_results = {}
            shared_logs = []
            with fitz.open(short_pdf) as doc:
                ok = process_single_page(
                    page_num=10,
                    pdf_path=doc,
                    ocr_strategy="Gemini (Default)",
                    temp_file_path=temp_json,
                    shared_results=shared_results,
                    shared_log_list=shared_logs,
                )

            self.assertFalse(ok)
            self.assertEqual(shared_results.get("10"), "")
            self.assertTrue(any("❌ SKIPPING Page 10" in m and "only 3 pages" in m for m in shared_logs))

    def test_resolve_local_pdf_for_wiki_series_suffix_and_vol_issue_fallback(self):
        local_map = {
            "bahai_canada_vol2_no4.pdf": "/tmp/1979-1990_BC/Bahai_Canada_Vol2_No4.pdf",
            "bahai_canada_vol10_no7.pdf": "/tmp/1979-1990_BC/Bahai_Canada_Vol10_No7.pdf",
            "bc_vol03_no05.pdf": "/tmp/1979-1990_BC/BC_Vol03_No05.pdf",
        }
        vi_index = build_vol_iss_pdf_index(local_map)

        # Tier 1: exact normalized match
        k1, p1 = resolve_local_pdf_for_wiki("Bahai_Canada_Vol2_No4.pdf", local_map, vi_index)
        self.assertEqual(k1, "bahai_canada_vol2_no4.pdf")
        self.assertEqual(p1, local_map["bahai_canada_vol2_no4.pdf"])

        # Tier 2: trailing -Series1 suffix stripped
        k2, p2 = resolve_local_pdf_for_wiki("Bahai_Canada_Vol2_No4-Series1.pdf", local_map, vi_index)
        self.assertEqual(k2, "bahai_canada_vol2_no4.pdf")
        self.assertEqual(p2, local_map["bahai_canada_vol2_no4.pdf"])

        k3, p3 = resolve_local_pdf_for_wiki("Bahai_Canada_Vol10_No7-Series1.pdf", local_map, vi_index)
        self.assertEqual(k3, "bahai_canada_vol10_no7.pdf")
        self.assertEqual(p3, local_map["bahai_canada_vol10_no7.pdf"])

        # Tier 3: unambiguous (vol, iss) fallback with different prefix & leading zeros
        k4, p4 = resolve_local_pdf_for_wiki("Bahai_Canada_Vol3_No5-Series1.pdf", local_map, vi_index)
        self.assertEqual(k4, "bc_vol03_no05.pdf")
        self.assertEqual(p4, local_map["bc_vol03_no05.pdf"])

        # Ambiguous (vol, iss) within same folder must NOT guess
        ambiguous_map = {
            "bc_series1_vol4_no1.pdf": "/tmp/BC/BC_Series1_Vol4_No1.pdf",
            "bc_series2_vol4_no1.pdf": "/tmp/BC/BC_Series2_Vol4_No1.pdf",
        }
        amb_index = build_vol_iss_pdf_index(ambiguous_map)
        k5, p5 = resolve_local_pdf_for_wiki("Bahai_Canada_Vol4_No1.pdf", ambiguous_map, amb_index)
        self.assertIsNone(k5)
        self.assertIsNone(p5)


if __name__ == "__main__":
    unittest.main()
