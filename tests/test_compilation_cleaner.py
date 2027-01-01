import unittest

from src.compilation_cleaner import (
    apply_fix_fused_page_tags,
    apply_fix_malformed_templates,
    apply_join_line_break_hyphens,
    apply_remove_mid_quote_headers,
    apply_surgical_patches_to_wikitext,
    apply_unwrap_hard_newlines,
    extract_tier2_windows,
    is_pdf_wrapper_page,
    scan_wikitext_defects,
    validate_patch_safety,
)


class TestCompilationCleaner(unittest.TestCase):
    def test_remove_mid_quote_running_header_mid_sentence(self):
        wt = (
            "== The relationship of children to parents ==\n\n"
            "Thereupon God’s call will be raised: “Thousand\n"
            "{{page|123|file=Unrestranied_as_the_Wind.pdf|page=134}}\n"
            "== Relationship of children to parents ==\n\n"
            "upon thousand of what thou hast asked.\n"
        )
        cleaned, notes, cnt = apply_remove_mid_quote_headers(wt)
        self.assertEqual(cnt, 1)
        self.assertNotIn("== Relationship of children to parents ==", cleaned)
        self.assertIn("== The relationship of children to parents ==", cleaned)
        self.assertIn("{{page|123|file=Unrestranied_as_the_Wind.pdf|page=134}}\nupon thousand", cleaned)

    def test_legitimate_repeated_heading_not_after_page_is_preserved(self):
        wt = (
            "=== Prayers ===\n\n"
            "First prayer text.\n\n"
            "=== Prayers ===\n\n"
            "Second prayer text.\n"
        )
        cleaned, _, cnt = apply_remove_mid_quote_headers(wt)
        self.assertEqual(cnt, 0)
        self.assertEqual(cleaned, wt)

    def test_join_line_break_hyphens_and_preserve_compounds(self):
        wt = (
            "It causes defile-\nment of the soul and self-\nsacrifice is praised.\n"
            "Also defile-\n{{page|145|file=Unrestranied_as_the_Wind.pdf|page=156}}\nment here.\n"
        )
        cleaned, _, cnt = apply_join_line_break_hyphens(wt)
        self.assertEqual(cnt, 2)
        self.assertIn("defilement of the soul", cleaned)
        self.assertIn("self-\nsacrifice", cleaned)
        self.assertIn("defile{{page|145|file=Unrestranied_as_the_Wind.pdf|page=156}}ment here.", cleaned)

    def test_fix_fused_page_tags_only_punctuation_preceded(self):
        wt_punct = "end of sentence.{{page|146|file=Test.pdf|page=157}}Next sentence"
        cleaned, _, cnt = apply_fix_fused_page_tags(wt_punct)
        self.assertEqual(cnt, 1)
        self.assertEqual(cleaned, "end of sentence.{{page|146|file=Test.pdf|page=157}} Next sentence")

        wt_midword = "defile{{page|145|file=Test.pdf|page=156}}ment"
        cleaned2, _, cnt2 = apply_fix_fused_page_tags(wt_midword)
        self.assertEqual(cnt2, 0)
        self.assertEqual(cleaned2, wt_midword)

        wt_nl = "modern\n{{page|146|file=Test.pdf|page=157}}dance halls"
        cleaned3, _, cnt3 = apply_fix_fused_page_tags(wt_nl)
        self.assertEqual(cnt3, 0)
        self.assertEqual(cleaned3, wt_nl)

    def test_unwrap_hard_newlines_preserves_structure_and_citations(self):
        wt = (
            "{{header\n"
            " | title = [[../]]\n"
            "}}\n"
            "3. Blessed is he who remembereth\n"
            "his parents when communing with God.\n"
            "The Báb, Selections from the Writings of the Báb 94\n\n"
            "4. Second paragraph\n"
            "continues here.\n"
            ":''Bahá’u’lláh, in Family Life 2''\n"
        )
        cleaned, _, cnt = apply_unwrap_hard_newlines(wt)
        self.assertEqual(cnt, 2)
        self.assertIn("{{header\n | title = [[../]]\n}}", cleaned)
        self.assertIn("3. Blessed is he who remembereth his parents when communing with God.\nThe Báb, Selections", cleaned)
        self.assertIn("4. Second paragraph continues here.\n:''Bahá’u’lláh, in Family Life 2''", cleaned)

    def test_malformed_templates_syntax_only_preserves_typography(self):
        wt = "Bahá'í text {{page|12|file=Test.pdf|page=12} and {{o|1171}."
        cleaned, _, cnt = apply_fix_malformed_templates(wt)
        self.assertEqual(cnt, 2)
        self.assertIn("Bahá'í text {{page|12|file=Test.pdf|page=12}} and {{o|1171}}.", cleaned)

    def test_pdf_wrapper_detection(self):
        self.assertTrue(is_pdf_wrapper_page("{{header|title=Book}}\n<pdf>File:Book.pdf</pdf>\n[[Category:Compilations]]"))
        self.assertFalse(is_pdf_wrapper_page("== Chapter 1 ==\n" + ("Long prose text. " * 30)))

    def test_tier2_window_extraction_ibid_heading_cross_and_letter_fused(self):
        wt = (
            "=== Alcohol ===\n"
            "===={{o|1171}} First Extract ====\n"
            "\"Quote one.\"\n"
            ":(From a letter, 1925: Prohibition of Intoxicating Drinks)\n\n"
            "===={{o|1172}} Second Extract ====\n"
            "\"Quote one-b.\"\n"
            ":(From a letter, 1926: Ibid.)\n\n"
            "=== New Section ===\n"
            "===={{o|1173}} Third Extract ====\n"
            "\"Quote two.\"\n"
            ":(From a letter, 1927: Ibid.)\n\n"
            "modern{{page|10|file=A.pdf|page=10}}dance\n"
        )
        wins = extract_tier2_windows("Test/Page", wt, ["ibid", "fused_page_word"])
        ibid_wins = [w for w in wins if w["category"] == "ibid"]
        fused_wins = [w for w in wins if w["category"] == "fused_page_word"]
        self.assertEqual(len(ibid_wins), 2)
        self.assertFalse(ibid_wins[0]["crosses_heading"])
        self.assertTrue(ibid_wins[1]["crosses_heading"])
        self.assertEqual(len(ibid_wins[0]["preceding_citations"]), 1)
        self.assertEqual(len(fused_wins), 1)

    def test_citation_format_detects_on_behalf_long_and_italicized_unindented(self):
        wt = (
            "1. First quote.\n"
            ":''Bahá’u’lláh, in Family Life 2''\n\n"
            "2. Second quote.\n"
            "''On behalf of Shoghi Effendi, letter dated 5/3/36 to individual believer, qtd. by the Universal House of Justice in a letter dated 2/6/73 to all National Spiritual Assemblies, in Messages from The Universal House of Justice 109–10''\n\n"
            "3. Third quote.\n"
            "‘Abdu’l-Bahá, newly translated tablet attached to letter dated 4/15/85 on behalf of the Universal House of Justice to Bahá’í Publishing Trust of the United States\n\n"
            "4. Fourth quote.\n"
            "On behalf of the Universal House of Justice, letter dated 12/31/73 to individual believer, in Lights of Guidance 264\n"
        )
        wins = extract_tier2_windows("Test/Unrestrained", wt, ["citation_format"], max_windows_per_page=50)
        self.assertEqual(len(wins), 3)

    def test_patch_safety_and_sequential_apply(self):
        wt = (
            "First {{page|10|file=Unrestranied.pdf|page=10}} line.\n"
            ":(From a letter, 1926: Ibid.)\n"
        )
        ok, reason = validate_patch_safety(
            wt,
            "First {{page|10|file=Unrestranied.pdf|page=10}} line.",
            "First {{page|10|file=Unrestrained.pdf|page=10}} line.",
        )
        self.assertFalse(ok)
        self.assertEqual(reason, "PAGE_TAG_MODIFIED")

        patched, applied, errs = apply_surgical_patches_to_wikitext(
            wt,
            [{
                "find": ":(From a letter, 1926: Ibid.)",
                "replace": ":(From a letter, 1926: {{ibid|Prohibition of Intoxicating Drinks}})",
                "summary": "Annotate Ibid.",
            }],
        )
        self.assertEqual(errs, [])
        self.assertEqual(len(applied), 1)
        self.assertIn("{{ibid|Prohibition of Intoxicating Drinks}}", patched)

    def test_async_batch_submit_poll_and_build_rows(self):
        import json
        import tempfile
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import patch

        from src.compilation_cleaner import (
            build_tier2_proposal_rows,
            load_batch_job_registry,
            refresh_compilation_batch_job,
            submit_compilation_batch_job,
        )

        wt = "Quote.\n:(From a letter, 1926: Ibid.)\n"
        prepared = [{
            "id": 0,
            "title": "Test/Page",
            "category": "ibid",
            "window": wt,
            "preceding_citations": [":(From a letter, 1925: Compilation X)"],
            "crosses_heading": False,
        }]

        fake_create_job = SimpleNamespace(name="batches/fake-123", state=SimpleNamespace(name="JOB_STATE_PENDING"))
        fake_resp_json = json.dumps([{
            "id": 0,
            "find": ":(From a letter, 1926: Ibid.)",
            "replace": ":(From a letter, 1926: {{ibid|Compilation X}})",
            "category": "ibid",
            "confidence": "HIGH",
            "summary": "Annotate Ibid.",
        }])
        fake_done_job = SimpleNamespace(
            name="batches/fake-123",
            state=SimpleNamespace(name="JOB_STATE_SUCCEEDED"),
            error=None,
            dest=SimpleNamespace(
                inlined_responses=[SimpleNamespace(response=SimpleNamespace(text=fake_resp_json))],
                file_name=None,
            ),
        )

        class _FakeBatches:
            def create(self, **kwargs):
                return fake_create_job

            def get(self, name):
                return fake_done_job

        fake_client = SimpleNamespace(batches=_FakeBatches())

        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "batch_jobs.json"
            with patch("src.compilation_cleaner.get_gemini_client", return_value=fake_client):
                rec = submit_compilation_batch_job(prepared, pack_size=5, state_path=state_path)
                self.assertEqual(rec["job_name"], "batches/fake-123")
                self.assertEqual(len(load_batch_job_registry(state_path)), 1)

                state_str, patches_by_id, err = refresh_compilation_batch_job("batches/fake-123", state_path=state_path)
                self.assertEqual(state_str, "JOB_STATE_SUCCEEDED")
                self.assertIsNone(err)
                self.assertIn(0, patches_by_id)

                rows = build_tier2_proposal_rows(prepared, patches_by_id, {"Test/Page": wt})
                self.assertEqual(len(rows), 1)
                self.assertTrue(rows[0]["Approve"])
                self.assertIn("{{ibid|Compilation X}}", rows[0]["Replace (Surgical)"])

    def test_coalesce_overlapping_windows_and_overlap_warning_label(self):
        wt = (
            "1. First quote.\n"
            ":''Bahá’u’lláh, in Family Life 2''\n\n"
            "2. Second quote.\n"
            "Bahá’u’lláh. qtd. in letter dated 5/3/36, in Family Life 10\n"
        )
        wins = extract_tier2_windows("Test/Page", wt, ["citation_format", "ocr_punctuation"])
        self.assertEqual(len(wins), 1)
        self.assertIn("citation_format", wins[0]["category"])
        self.assertIn("ocr_punctuation", wins[0]["category"])

        patched, applied, errs = apply_surgical_patches_to_wikitext(
            wt,
            [
                {
                    "find": "2. Second quote.\nBahá’u’lláh. qtd. in letter dated 5/3/36, in Family Life 10",
                    "replace": "2. Second quote.\n:''Bahá’u’lláh. qtd. in letter dated 5/3/36, in Family Life 10''",
                    "summary": "Format citation",
                },
                {
                    "find": "2. Second quote.\nBahá’u’lláh. qtd. in letter dated 5/3/36, in Family Life 10",
                    "replace": "2. Second quote.\nBahá’u’lláh, qtd. in letter dated 5/3/36, in Family Life 10",
                    "summary": "Fix period",
                },
            ],
        )
        self.assertEqual(len(applied), 1)
        self.assertEqual(len(errs), 1)
        self.assertIn("OVERLAPPING_PATCH", errs[0])

    def test_rejoin_mid_paragraph_page_seams_in_tier1_and_uploader(self):
        from src.compilation_cleaner import apply_rejoin_mid_paragraph_page_seams
        from src.mediawiki_uploader import cleanup_page_seams

        wt = (
            "<blockquote>\n"
            "“O ye that stand fast in the Covenant! Bestirred, without rest, and\n"
            "</blockquote>\n"
            "{{page|5|file=Test.pdf|page=21}}\n"
            "steadfast to the end, this is the requirement of servitude.”\n\n"
            "Next normal paragraph.<sup>33</sup>\n"
            "</blockquote>\n"
        )
        # Fix misplaced closing tag test: separate clean blockquote
        wt_one = (
            "<blockquote>\n"
            "“O ye that stand fast in the Covenant! Bestirred, without rest, and\n"
            "</blockquote>\n"
            "{{page|5|file=Test.pdf|page=21}}steadfast to the end, this is the requirement of servitude.”\n\n"
            "We need but glance at the Words.\n"
        )
        cleaned, notes, cnt = apply_rejoin_mid_paragraph_page_seams(wt_one)
        self.assertEqual(cnt, 1)
        self.assertEqual(cleaned.lower().count("<blockquote"), 1)
        self.assertEqual(cleaned.lower().count("</blockquote>"), 1)
        self.assertIn("requirement of servitude.”\n</blockquote>\n\nWe need", cleaned)
        self.assertEqual(scan_wikitext_defects(wt_one)["mid_para_page_splits"], 1)

        # Also verify cleanup_page_seams in mediawiki_uploader
        up_cleaned = cleanup_page_seams(wt_one)
        self.assertIn("requirement of servitude.”\n</blockquote>\n\nWe need", up_cleaned)


if __name__ == "__main__":
    unittest.main()

