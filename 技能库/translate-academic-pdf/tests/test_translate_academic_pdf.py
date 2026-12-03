from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np
import pymupdf


SCRIPT_DIR = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPT_DIR))

import translate_academic_pdf as tap  # noqa: E402


def raw_line(text: str, bbox: tuple[float, float, float, float], size: float) -> dict:
    return {
        "bbox": bbox,
        "spans": [{"text": text, "size": size, "color": 0}],
    }


class SemanticBlockTests(unittest.TestCase):
    def test_publisher_header_doi_and_title_are_separate(self) -> None:
        raw = {
            "lines": [
                raw_line("Article", (40, 95, 72, 105), 10),
                raw_line("https://doi.org/10.1234/example", (400, 96, 560, 105), 8),
                raw_line("A layout-preserving approach to", (40, 114, 500, 140), 26),
                raw_line("academic PDF translation", (40, 142, 470, 168), 26),
            ]
        }
        groups = tap.split_semantic_lines(raw, page_width=600)
        self.assertEqual([tap.group_text(group) for group in groups], [
            "Article",
            "https://doi.org/10.1234/example",
            "A layout-preserving approach to academic PDF translation",
        ])

    def test_url_only_group_is_not_translated(self) -> None:
        self.assertFalse(tap.should_translate("https://doi.org/10.1234/example"))

    def test_two_column_reading_order_does_not_promote_short_center_label(self) -> None:
        def block(x0: float, y0: float, x1: float, text: str) -> tap.TextBlock:
            return tap.TextBlock(
                page_number=1,
                rect=pymupdf.Rect(x0, y0, x1, y0 + 12),
                source=text,
                font_size=10,
                color=0,
                align=pymupdf.TEXT_ALIGN_LEFT,
                line_count=1,
                translated=text,
            )

        title = block(140, 20, 460, "Paper title")
        left_a = block(55, 100, 290, "left a")
        left_b = block(250, 80, 350, "short figure label")
        right = block(315, 70, 545, "right")
        ordered = tap.blocks_in_reading_order(
            [right, left_b, left_a, title], page_width=600
        )
        self.assertEqual(
            [item.source for item in ordered],
            ["Paper title", "short figure label", "left a", "right"],
        )


class PreservationTests(unittest.TestCase):
    def test_facing_layout_keeps_source_page_full_size(self) -> None:
        source = pymupdf.open()
        page = source.new_page(width=300, height=400)
        page.draw_rect((40, 80, 260, 260), color=(0, 0, 1), fill=(0.2, 0.8, 0.3))
        block = tap.TextBlock(
            page_number=1,
            rect=pymupdf.Rect(30, 280, 270, 320),
            source="A reviewed paragraph about planning.",
            font_size=10,
            color=0,
            align=pymupdf.TEXT_ALIGN_LEFT,
            line_count=1,
            translated="一段经过审校的规划文字。",
        )
        output, failures, _ = tap.build_facing_document(source, [block], "test")
        self.assertEqual(len(output), 2)
        self.assertEqual(output[0].rect, source[0].rect)
        self.assertEqual(failures, 0)
        np.testing.assert_array_equal(
            tap.render_rgb(output[0], 1.0),
            tap.render_rgb(source[0], 1.0),
        )
        output.close()
        source.close()

    def test_vector_figure_pixels_survive_overlay(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            source_path = Path(directory) / "source.pdf"
            output_path = Path(directory) / "output.pdf"
            document = pymupdf.open()
            page = document.new_page(width=300, height=300)
            page.draw_rect((120, 80, 260, 220), color=(0, 0, 1), fill=(1, 0.2, 0.2))
            page.insert_text((20, 42), "English body text", fontsize=11)
            document.save(source_path)
            document.close()

            document = pymupdf.open(source_path)
            block = tap.TextBlock(
                page_number=1,
                rect=pymupdf.Rect(18, 27, 112, 46),
                source="English body text",
                font_size=11,
                color=0,
                align=pymupdf.TEXT_ALIGN_LEFT,
                line_count=1,
                translated="中文正文",
            )
            inserted, failures = tap.overlay_translations(document, [block])
            document.save(output_path, garbage=0, clean=False)
            document.close()
            self.assertEqual((inserted, failures), (1, 0))

            source = pymupdf.open(source_path)
            output = pymupdf.open(output_path)
            source_rgb = tap.render_rgb(source[0], 1.0)
            output_rgb = tap.render_rgb(output[0], 1.0)
            np.testing.assert_array_equal(
                source_rgb[80:220, 120:260],
                output_rgb[80:220, 120:260],
            )
            source.close()
            output.close()

    def test_right_panel_line_overlap_audit_detects_collision(self) -> None:
        document = pymupdf.open()
        page = document.new_page(width=200, height=200)
        page.insert_text((110, 100), "First printable line", fontsize=12)
        page.insert_text((110, 101), "Second printable line", fontsize=12)
        collisions = tap.right_panel_line_overlaps(document)
        document.close()
        self.assertEqual(len(collisions), 1)
        self.assertEqual(collisions[0]["page"], 1)


class CacheTests(unittest.TestCase):
    def test_cache_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cache.jsonl"
            cache = tap.TranslationCache(path)
            key = cache.make_key("model", "eng_Latn", "zho_Hans", "hello")
            cache.put(key, "hello", "你好")
            self.assertEqual(tap.TranslationCache(path).get(key), "你好")

    def test_glossary_fingerprint_invalidates_cached_translation(self) -> None:
        first = tap.TranslationCache.make_key(
            "model", "eng_Latn", "zho_Hans", "hello", "glossary-a"
        )
        second = tap.TranslationCache.make_key(
            "model", "eng_Latn", "zho_Hans", "hello", "glossary-b"
        )
        self.assertNotEqual(first, second)


class CorrectionTests(unittest.TestCase):
    def test_reviewed_correction_replaces_one_unique_block(self) -> None:
        block = tap.TextBlock(
            page_number=1,
            rect=pymupdf.Rect(0, 0, 100, 20),
            source="For planning, evaluate many action sequences.",
            font_size=10,
            color=0,
            align=pymupdf.TEXT_ALIGN_LEFT,
            line_count=1,
            translated="draft",
        )
        count = tap.apply_corrections(
            [block],
            {"For planning, evaluate": "规划时，应评估多个动作序列。"},
        )
        self.assertEqual(count, 1)
        self.assertEqual(block.translated, "规划时，应评估多个动作序列。")

    def test_ambiguous_correction_prefix_is_rejected(self) -> None:
        blocks = [
            tap.TextBlock(
                page_number=index,
                rect=pymupdf.Rect(0, 0, 100, 20),
                source=f"Repeated prefix paragraph {index}",
                font_size=10,
                color=0,
                align=pymupdf.TEXT_ALIGN_LEFT,
                line_count=1,
                translated="draft",
            )
            for index in (1, 2)
        ]
        with self.assertRaises(ValueError):
            tap.apply_corrections(blocks, {"Repeated prefix": "修订"})


class TerminologyTests(unittest.TestCase):
    def make_block(self, source: str, translated: str) -> tap.TextBlock:
        return tap.TextBlock(
            page_number=3,
            rect=pymupdf.Rect(0, 0, 100, 20),
            source=source,
            font_size=10,
            color=0,
            align=pymupdf.TEXT_ALIGN_LEFT,
            line_count=1,
            translated=translated,
        )

    def test_rssm_is_hard_locked_to_one_canonical_translation(self) -> None:
        glossary = {"recurrent state space model": "循环状态空间模型"}
        protected, spans = tap.protect_spans(
            "3. Recurrent State-Space Model (RSSM)", glossary
        )
        self.assertNotIn("Recurrent State", protected)
        term_span = next(span for span in spans if span.kind == "term")
        acronym_span = next(span for span in spans if span.kind == "identifier")
        simulated_model_output = f"3. {term_span.token}（{acronym_span.token}）"
        restored = tap.restore_spans(simulated_model_output, spans)
        self.assertEqual(restored, "3. 循环状态空间模型（RSSM）")

    def test_placeholder_checker_tolerates_spacing_but_rejects_loss(self) -> None:
        source = "Use ZXQTERM0000QXZ here."
        self.assertTrue(tap.placeholders_intact(source, "使用 Z X Q TERM 0 0 0 0 Q X Z。"))
        self.assertFalse(tap.placeholders_intact(source, "这里使用该模型。"))
        identifier = "Use ZXQIDENTIFIER0000QXZ."
        self.assertTrue(
            tap.placeholders_intact(
                identifier,
                "使用 ZXQIDENTIFIER0000QXZ，ZXQIDENTIFIER0000QXZ 可预测未来。",
            )
        )

    def test_many_term_placeholders_are_not_flagged_as_repetition(self) -> None:
        source = " ".join(f"ZXQTERM{index:04d}QXZ" for index in range(8))
        output = "本文使用" + "、".join(
            f"ZXQTERM{index:04d}QXZ" for index in range(8)
        ) + "进行规划。"
        self.assertFalse(tap.pathological(source, output))

    def test_diagram_clause_is_contextual_and_generic_circle_is_not_locked(self) -> None:
        glossary = {
            "circles represent stochastic variables and squares deterministic variables":
                "圆形节点表示随机变量，方形节点表示确定性变量"
        }
        protected, spans = tap.protect_spans(
            "Circles represent stochastic variables and squares deterministic variables.",
            glossary,
        )
        self.assertEqual(len(spans), 1)
        self.assertEqual(tap.restore_spans(protected, spans), "圆形节点表示随机变量，方形节点表示确定性变量.")
        _, generic_spans = tap.protect_spans("A circle has a radius.", glossary)
        self.assertEqual(generic_spans, [])

    def test_audit_rejects_known_rssm_mistranslations(self) -> None:
        glossary = {"recurrent state space model": "循环状态空间模型"}
        bad = self.make_block(
            "Recurrent State Space Model (RSSM)",
            "复制国家空间模型（RSSM）",
        )
        report = tap.terminology_audit([bad], glossary, "zho_Hans")
        self.assertEqual(report["status"], "REVIEW")
        violation_types = {item["type"] for item in report["violations"]}
        self.assertIn("missing_canonical_term", violation_types)
        self.assertIn("forbidden_translation", violation_types)

    def test_audit_accepts_canonical_rssm_translation(self) -> None:
        glossary = {"recurrent state space model": "循环状态空间模型"}
        good = self.make_block(
            "Recurrent State-Space Model (RSSM)",
            "循环状态空间模型（RSSM）",
        )
        report = tap.terminology_audit([good], glossary, "zho_Hans")
        self.assertEqual(report["status"], "PASS")

    def test_audit_requires_resolution_of_defined_acronyms(self) -> None:
        block = self.make_block(
            "We introduce a New Technical Method (NTM).",
            "我们提出一种新技术方法（NTM）。",
        )
        report = tap.terminology_audit([block], {}, "zho_Hans")
        self.assertEqual(report["status"], "REVIEW")
        self.assertIn(
            "unresolved_acronym_definition",
            {item["type"] for item in report["violations"]},
        )

    def test_llm_prompt_explains_locked_term_and_document_context(self) -> None:
        protected, spans = tap.protect_spans(
            "We use a recurrent state space model.",
            {"recurrent state space model": "循环状态空间模型"},
        )
        chunk = tap.TranslationChunk(protected, tuple(spans), "Paper title: Learning Latent Dynamics")
        prompt = tap.academic_translation_prompt(chunk, "English", "Simplified Chinese")
        self.assertIn("canonical target '循环状态空间模型'", prompt)
        self.assertIn("Paper title: Learning Latent Dynamics", prompt)
        self.assertIn(next(span.token for span in spans if span.kind == "term"), prompt)

    def test_bing_short_placeholders_round_trip(self) -> None:
        source = "ZXQTERM0003QXZ and ZXQCITATION0001QXZ"
        shortened = tap.BingTranslator._shorten_placeholders(source)
        self.assertEqual(shortened, "{T3} and {C1}")
        self.assertEqual(tap.BingTranslator._expand_placeholders(shortened), source)

    def test_chinese_polish_removes_placeholder_spacing(self) -> None:
        self.assertEqual(
            tap.polish("在 潜空间 中使用 动作序列。", "zho_Hans"),
            "在潜空间中使用动作序列。",
        )

    def test_source_conditioned_polish_repairs_embedded_abstract_heading(self) -> None:
        polished = tap.source_conditioned_polish(
            "对于已知环境动态的任务，抽象规划很成功。",
            "Abstract Planning is successful for tasks with known environment dynamics.",
            "zho_Hans",
        )
        self.assertEqual(
            polished,
            "摘要\n对于已知环境动力学的任务，规划很成功。",
        )

    def test_citations_and_acronyms_are_restored_exactly(self) -> None:
        source = "RSSM follows prior work (Karl et al., 2016; Doerr et al., 2018) [12]."
        protected, spans = tap.protect_spans(source, {})
        self.assertNotIn("Karl et al.", protected)
        self.assertNotIn("RSSM", protected)
        self.assertEqual(tap.restore_spans(protected, spans), source)


class ReferenceHandlingTests(unittest.TestCase):
    def test_bibliography_entries_are_preserved_by_default(self) -> None:
        document = pymupdf.open()
        page = document.new_page(width=400, height=500)
        page.insert_text((30, 40), "References", fontsize=14)
        page.insert_text((30, 70), "Smith, J. A study of latent models. 2020.", fontsize=10)
        appendix_page = document.new_page(width=400, height=500)
        appendix_page.insert_text((30, 40), "A. Hyper Parameters", fontsize=14)
        appendix_page.insert_text(
            (30, 70), "We use the same learning rate for every task.", fontsize=10
        )
        blocks, _ = tap.collect_blocks(document, "zho_Hans", {}, False)
        sources = [block.source for block in blocks]
        self.assertIn("References", sources)
        self.assertFalse(any("Smith" in source for source in sources))
        self.assertTrue(any("Hyper Parameters" in source for source in sources))
        self.assertTrue(any("learning rate" in source for source in sources))
        document.close()


if __name__ == "__main__":
    unittest.main()
