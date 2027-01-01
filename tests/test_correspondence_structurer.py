import unittest

from src.correspondence_structurer import (
    apply_secondary_quick_fixes,
    extract_h3_anchors,
    scan_correspondence_queue,
    transform_correspondence_queue,
    unscramble_antipodes_volume,
    validate_correspondence_invariants,
)


class TestCorrespondenceStructurer(unittest.TestCase):
    def test_pilot_1922_exact_transformation_and_anchors(self):
        raw_1922 = (
            "{{header\n | title = [[../]]\n | section = 1922\n | notes = {{ps|1}}\n}}\n"
            "{{page|1|file=Messages to the Antipodes.pdf|page=17}}\n"
            "== 1922 ==\n\n"
            "'''19 December 1922''' [Clara & Hyde Dunn]<sup>1</sup>\n\n"
            "AWAITING LOVINGLY GLAD TIDINGS OF AUSTRALIAN FRIENDS IN HOLY LAND\n\n"
            "'''20 December 1922'''<sup>2</sup>\n\n"
            "''To the Bahá’ís of Australia''\n\n"
            "::''Your brother in His Service,''\n"
            "::''Shoghi''\n\n"
            "----\n\n"
            "1. Clara (1869-1960) and Hyde Dunn (1855-1941) were among the few Bahá’ís...\n\n"
            "2. Printed in ''Star of the West'' 14:5, August 1923, p.153.\n\n"
            "__NOTOC__\n"
        )
        props = transform_correspondence_queue({"Messages to the Antipodes/1922": raw_1922})
        self.assertEqual(len(props), 1)
        out = props[0]["_new_wikitext"]

        expected = (
            "{{header\n | title = [[../]]\n | section = 1922\n | notes = {{ps|1}}\n}}\n"
            "{{page|1|file=Messages to the Antipodes.pdf|page=17}}\n"
            "== 1922 ==\n\n"
            "=== 19 December 1922 [Clara & Hyde Dunn]<ref>Clara (1869-1960) and Hyde Dunn (1855-1941) were among the few Bahá’ís...</ref> ===\n\n"
            "AWAITING LOVINGLY GLAD TIDINGS OF AUSTRALIAN FRIENDS IN HOLY LAND\n\n"
            "=== 20 December 1922<ref>Printed in ''Star of the West'' 14:5, August 1923, p.153.</ref> ===\n\n"
            "''To the Bahá’ís of Australia''\n\n"
            "::''Your brother in His Service,''\n"
            "::''Shoghi''\n\n"
            "== Footnotes ==\n"
            "<references />\n"
            "__NOTOC__\n"
        )
        self.assertEqual(out, expected)
        anchors = extract_h3_anchors("Messages to the Antipodes/1922", out)
        self.assertEqual(
            anchors[0]["url"],
            "https://bahai.works/Messages_to_the_Antipodes/1922#19_December_1922_%5BClara_%26_Hyde_Dunn%5D",
        )
        self.assertEqual(
            anchors[1]["url"],
            "https://bahai.works/Messages_to_the_Antipodes/1922#20_December_1922",
        )

    def test_1924_missing_opening_page_demote_h2_and_rejoin_mid_sentence_break(self):
        raw_1924 = (
            "{{header\n | title = [[../]]\n | section = 1924\n}}\n\n"
            "== 1924 ==\n\n"
            "'''26 January 1924'''\n\n"
            "''Friends!''\n"
            "{{page|20|file=Messages to the Antipodes.pdf|page=36}}''A fresh breeze...''\n\n"
            "10 October 1924\n\n"
            "Dear Sister,\n\n"
            "{{page|21|file=Messages to the Antipodes.pdf|page=37}}I wish to thank you for your kind letter to our dear Shoghi Effendi<sup>7</sup>, and\n\n"
            "----\n"
            "7. Note seven.\n\n"
            "{{page|22|file=Messages to the Antipodes.pdf|page=38}}desire to assure you of his prayers.\n\n"
            "== 26 December 1924 [Effie Baker] ==\n\n"
            "''My dear sister,''\n"
            "__NOTOC__\n"
        )
        props = transform_correspondence_queue({"Messages to the Antipodes/1924": raw_1924})
        self.assertEqual(len(props), 1)
        out = props[0]["_new_wikitext"]

        self.assertIn("{{page|19|file=Messages to the Antipodes.pdf|page=35}}\n== 1924 ==", out)
        self.assertIn("=== 26 January 1924 ===", out)
        self.assertIn("=== 10 October 1924 ===", out)
        self.assertIn("=== 26 December 1924 [Effie Baker] ===", out)
        self.assertIn(
            "dear Shoghi Effendi<ref>Note seven.</ref>, and {{page|22|file=Messages to the Antipodes.pdf|page=38}}desire to assure you",
            out,
        )
        self.assertEqual(props[0]["Warnings"], "")


    def test_cross_subpage_and_spilled_multipage_footnotes(self):
        wt_1926 = (
            "== 1926 ==\n\n"
            "{{page|48|file=Messages to the Antipodes.pdf|page=64}}30 November 1926 [Mary Juleff, Perth]<sup>24</sup>\n\n"
            "Dear Bahá’í Sister,\n"
            "__NOTOC__\n"
        )
        wt_1927 = (
            "== 1927 ==\n\n"
            "11 January 1927\n\n"
            "He will pray earnestly that your sincere efforts to make Bahá’u’lláh’s Revelation widely known\n\n"
            "----\n"
            "24. Mrs Mary Juleff was a Bahá’í in Perth in the mid 1920s.\n"
            "{{page|49|file=Messages to the Antipodes.pdf|page=65}}will bring forth much fruit.\n"
            "__NOTOC__\n"
        )
        wt_spilled = (
            "{{page|23|file=Messages to the Antipodes.pdf|page=39}}\n"
            "== 1925 ==\n\n"
            "'''8 May 1925''' [Sarah Blundell]<sup>10</sup>\n\n"
            "First page body<sup>11</sup>\n\n"
            "----\n"
            "<small>10. Alvin & Gertrude Blum moved from North America to New</small>\n"
            "{{page|24|file=Messages to the Antipodes.pdf|page=40}}continues body.\n\n"
            "----\n"
            "Zealand in July 1947.\n\n"
            "11. Second footnote text.\n"
            "{{page|25|file=Messages to the Antipodes.pdf|page=41}}Final paragraph.\n"
            "__NOTOC__\n"
        )
        props = transform_correspondence_queue({
            "Messages to the Antipodes/1925": wt_spilled,
            "Messages to the Antipodes/1926": wt_1926,
            "Messages to the Antipodes/1927": wt_1927,
        })
        by_t = {p["Title"]: p for p in props}

        self.assertIn(
            "=== 30 November 1926 [Mary Juleff, Perth]<ref>Mrs Mary Juleff was a Bahá’í in Perth in the mid 1920s.</ref> ===",
            by_t["Messages to the Antipodes/1926"]["_new_wikitext"],
        )
        self.assertIn(
            "widely known {{page|49|file=Messages to the Antipodes.pdf|page=65}}will bring forth much fruit.",
            by_t["Messages to the Antipodes/1927"]["_new_wikitext"],
        )
        self.assertNotIn("----", by_t["Messages to the Antipodes/1927"]["_new_wikitext"])

        out_25 = by_t["Messages to the Antipodes/1925"]["_new_wikitext"]
        self.assertIn("<ref>Alvin & Gertrude Blum moved from North America to New Zealand in July 1947.</ref>", out_25)
        self.assertIn("<ref>Second footnote text.</ref>", out_25)
        self.assertEqual(by_t["Messages to the Antipodes/1925"]["Warnings"], "")

    def test_date_variants_inline_addressee_banner_and_internal_h4(self):
        wt_1944 = (
            "{{page|206|file=Messages to the Antipodes.pdf|page=222}}\n"
            "<center><div style=\"font-size: 200%;\">'''''1944'''''</div></center>\n\n"
            "'''26 November 1944'''[Olga Peak]\n\n"
            "'''13 March 1944''' Mr. James Heggie: [National Spiritual Assembly]\n\n"
            "Dear Bahá’í Brother:\n\n"
            "== LIST OF ORIENTAL TERMS ==\n\n"
            "Abádih<br />\n"
            "__NOTOC__\n"
        )
        props = transform_correspondence_queue({"Messages to the Antipodes/1944": wt_1944})
        out = props[0]["_new_wikitext"]
        self.assertIn("== 1944 ==", out)
        self.assertIn("=== 26 November 1944 [Olga Peak] ===", out)
        self.assertIn("=== 13 March 1944 [National Spiritual Assembly] ===\n\nMr. James Heggie:", out)
        self.assertIn("==== LIST OF ORIENTAL TERMS ====", out)


    def test_unscramble_1939_1957_addendum_and_index(self):
        wt = {
            "Messages to the Antipodes/1939": (
                "{{header\n | section = 1939\n}}\n"
                "{{page|157|file=Messages to the Antipodes.pdf|page=173}}\n== 1939 ==\n\n"
                "28 October 1939\n\nDear Friends,\n"
                "{{page|452|file=Messages to the Antipodes.pdf|page=468}}27 June 1957\n\n1957 text on 452.\n"
                "{{page|158|file=Messages to the Antipodes.pdf|page=174}}1939 continues here.\n__NOTOC__\n"
            ),
            "Messages to the Antipodes/1957": (
                "{{header\n | section = 1957\n}}\n"
                "{{page|450|file=Messages to the Antipodes.pdf|page=466}}\n== 1957 ==\n\n'''20 May 1957'''\n\nBody 450.\n"
                "{{page|467|file=Messages to the Antipodes.pdf|page=483}}\n== ''Addendum''* ==\n\n2 August 1926\n\nBody.\n\n<nowiki>*</nowiki> This letter was received by the editor just prior to publication.\n"
                "{{page|468|file=Messages to the Antipodes.pdf|page=484}}\n== Index ==\n\n=== A ===\n\n‘Abdu’l-Bahá 9\n"
                "{{page|451|file=Messages to the Antipodes.pdf|page=467}}'''31 May 1957'''\n\nBody 451.\n__NOTOC__\n"
            ),
            "Messages to the Antipodes/Addendum": (
                "{{header\n | section = Addendum\n}}\n"
                "{{page|451|file=Messages to the Antipodes.pdf|page=483}}\nAddendum*\n2 August 1926\nUnformatted.\n__NOTOC__\n"
            ),
            "Messages to the Antipodes/Index": (
                "{{header\n | section = Index\n}}\n"
                "{{page|452|file=Messages to the Antipodes.pdf|page=484}}\nIndex\nA\n__NOTOC__\n"
            ),
        }
        props = transform_correspondence_queue(wt)
        by_t = {p["Title"]: p["_new_wikitext"] for p in props}

        self.assertNotIn("page|452", by_t["Messages to the Antipodes/1939"])
        self.assertLess(
            by_t["Messages to the Antipodes/1957"].index("page|451"),
            by_t["Messages to the Antipodes/1957"].index("page|452"),
        )
        self.assertIn("== Addendum<ref>This letter was received", by_t["Messages to the Antipodes/Addendum"])
        self.assertIn("=== 2 August 1926 ===", by_t["Messages to the Antipodes/Addendum"])
        self.assertIn("{{page|468|file=Messages to the Antipodes.pdf|page=484}}", by_t["Messages to the Antipodes/Index"])

    def test_secondary_quick_fixes_stray_p284_and_unclosed_wikitable(self):
        raw_muhj = "{{m|151.3}} {{page|283}}First.\n\n<p284>\n\n{{m|151.7}} Second.\n"
        fixed_muhj, notes, warns = apply_secondary_quick_fixes("MUHJ63-86/151/Test", raw_muhj)
        self.assertIn("{{page|284}}", fixed_muhj)
        self.assertNotIn("<p284>", fixed_muhj)
        self.assertEqual(warns, [])

        raw_tbl = "Intro line\n{| class=\"wikitable\"\n| A || B\n== Next Section ==\nText\n"
        fixed_tbl, notes_t, warns_t = apply_secondary_quick_fixes("Test/Table", raw_tbl)
        self.assertIn("|}\n\n== Next Section ==", fixed_tbl)
        self.assertEqual(warns_t, [])

    def test_unfolding_destiny_symbol_footnotes_docai_running_heads_and_dates(self):
        raw_ud = (
            "{{header\n | title = [[../]]\n}}\n"
            "{{page|297|file=Unfolding_Destiny.pdf|page=321}}ROLE IN TEN YEAR CRUSADE (1953-1957)\n"
            "1953 (Convention)\n"
            "297\n"
            "WARMLY CONGRATULATE ASSEMBLED DELEGATES*\n\n"
            "* First page note.\n"
            "{{page|298|file=Unfolding_Destiny.pdf|page=322}}'''''17 April 1954*'''''\n\n"
            "First joint message.\n\n"
            "'''''20 April 1954'''''**\n\n"
            "Second message.\n\n"
            "'''''21 April 1954*'''''\n\n"
            "I am forwarding you herewith a copy of the Guardian’s\n\n"
            "----\n"
            "<small>*Joint Convention Message.<br />\n"
            "**On report that all territories opened.</small>\n"
            "{{page|299|file=Unfolding_Destiny.pdf|page=323}}UNFOLDING DESTINY\n"
            "299\n"
            "message to the Convention.\n\n"
            "* Bullet item one\n"
            "* Bullet item two\n\n"
            "'''''Naw-Rúz, 1955'''''\n\n"
            "Text.\n\n"
            "== To Entire Bahá’í World, 5 January 1956 ==\n\n"
            "Text.\n\n"
            "20 March 1956—National Teaching Committee\n\n"
            "<center>12 June 1956*</center>\n\n"
            "<div style=\"font-size: 85%;\">*Centered date note.</div>\n"
            "__NOTOC__\n"
        )
        props = transform_correspondence_queue({
            "Unfolding Destiny/The British role in the Ten Year Crusade": raw_ud
        })
        self.assertEqual(len(props), 1)
        self.assertTrue(props[0]["Approve"])
        self.assertEqual(props[0]["Warnings"], "")
        out = props[0]["_new_wikitext"]

        self.assertIn("== The British role in the Ten Year Crusade ==", out)
        self.assertNotIn("ROLE IN TEN YEAR CRUSADE (1953-1957)", out)
        self.assertNotIn("UNFOLDING DESTINY\n299", out)
        self.assertIn("=== 1953 (Convention) ===", out)
        self.assertIn("DELEGATES<ref>First page note.</ref>", out)
        self.assertIn('<ref name="p298_ast1_', out)
        self.assertIn("=== 20 April 1954<ref>On report that all territories opened.</ref> ===", out)
        self.assertIn(
            "copy of the Guardian’s {{page|299|file=Unfolding_Destiny.pdf|page=323}}message to the Convention.",
            out,
        )
        # Real bullet lists without inline callouts must remain intact
        self.assertIn("* Bullet item one\n* Bullet item two", out)
        self.assertIn("=== Naw-Rúz, 1955 ===", out)
        self.assertIn("=== To Entire Bahá’í World, 5 January 1956 ===", out)
        self.assertIn("=== 20 March 1956 — National Teaching Committee ===", out)
        self.assertIn("=== 12 June 1956<ref>Centered date note.</ref> ===", out)
        self.assertIn("== Footnotes ==\n<references />\n__NOTOC__", out)

    def test_mid_paragraph_blockquote_blank_line_and_colon_seams(self):
        from src.page_seam_rejoiner import rejoin_mid_paragraph_page_seams

        # 1. BQ_BOTH (`Antipodes/1923` p. 10) + BQ_ONE_MID (`Unfolding Destiny` p. 35)
        #    + legitimate finished blockquote (`worked her way through.<sup>33</sup></blockquote>`)
        #    + colon-indented mid-sentence (`Unfolding Destiny` p. 100)
        #    + mid-sentence \n\n collapse + photo-caption protection + untouched single-\n seam
        wt = (
            "<blockquote>\n"
            "''“Well is it with that fearless warrior, who holds aloft the''\n"
            "</blockquote>\n"
            "{{page|10|file=Antipodes.pdf|page=26}}<blockquote>\n"
            "Standard of Divine Guidance, and obtains the true victory...”\n"
            "</blockquote>\n\n"
            "<blockquote>\n"
            "“The disciples of Christ purged themselves of self and passion,\n"
            "</blockquote>\n"
            "{{page|35|file=UD.pdf|page=59}}and with absolute detachment followed in their footsteps!”\n\n"
            "Having grasped the significance of these words,\n"
            "{{page|36|file=UD.pdf|page=60}}we continue on a normal single-newline seam.\n\n"
            "<blockquote>\n"
            "And she worked her way through.<sup>33</sup>\n"
            "</blockquote>\n"
            "{{page|37|file=UD.pdf|page=61}}This was not Mary’s only experience in higher education.\n\n"
            ":''The books you have sent me are being widely distributed and I am''\n"
            "{{page|100|file=UD.pdf|page=124}}''sure they will serve to stimulate genuine interest.''\n\n"
            "''...would for a time confuse the Divine''\n\n"
            "{{page|19|file=Antipodes.pdf|page=35}}''Message of Bahá’u’lláh, obscure His Covenant.''\n\n"
            "''Hyde Dunn''\n\n"
            "{{page|245|file=Antipodes.pdf|page=261}}''James Heggie''\n"
        )
        cleaned, notes, warns, cnt = rejoin_mid_paragraph_page_seams(wt)
        self.assertEqual(cnt, 4)
        self.assertEqual(warns, [])
        self.assertEqual(cleaned.lower().count("<blockquote"), 3)
        self.assertEqual(cleaned.lower().count("</blockquote>"), 3)
        # 1. BQ_BOTH merged
        self.assertIn("holds aloft the''\n{{page|10|file=Antipodes.pdf|page=26}}Standard of Divine Guidance", cleaned)
        # 2. BQ_ONE_MID extended to closing quote
        self.assertIn("followed in their footsteps!”\n</blockquote>\n\nHaving grasped", cleaned)
        # 3. Normal single-newline seam left untouched
        self.assertIn("significance of these words,\n{{page|36|file=UD.pdf|page=60}}we continue", cleaned)
        # 4. Legitimate finished blockquote before <sup>33</sup> preserved
        self.assertIn("worked her way through.<sup>33</sup>\n</blockquote>\n{{page|37|file=UD.pdf|page=61}}This was not Mary’s", cleaned)
        # 5. Colon-indented paragraph kept on single : line with merged ''
        self.assertIn(
            ":''The books you have sent me are being widely distributed and I am {{page|100|file=UD.pdf|page=124}}sure they will serve",
            cleaned,
        )
        # 6. Mid-sentence \n\n collapsed to single \n
        self.assertIn("confuse the Divine''\n{{page|19|file=Antipodes.pdf|page=35}}''Message of Bahá’u’lláh", cleaned)
        # 7. Standalone photo captions NOT glued together
        self.assertIn("''Hyde Dunn''\n\n{{page|245|file=Antipodes.pdf|page=261}}''James Heggie''", cleaned)


if __name__ == "__main__":
    unittest.main()

