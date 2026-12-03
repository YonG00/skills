#!/usr/bin/env python3
"""Replace academic-PDF prose in place using BabelDOC's layout engine.

The translator is deliberately separate from the layout engine. BabelDOC owns
PDF parsing, paragraph reconstruction, formula protection, adaptive typesetting,
font embedding, and PDF regeneration. This adapter owns terminology locking,
reviewed corrections, translation caching, and the web translation request.

BabelDOC is an optional AGPL dependency; install it in an isolated environment
from ``requirements-babeldoc.txt`` before running this entry point.
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import logging
import os
import re
import shutil
import sys
import threading
import time
import unicodedata
from collections import Counter
from collections import defaultdict
from pathlib import Path
from typing import Sequence

import numpy as np
import pymupdf
import requests

try:
    from babeldoc.docvision.doclayout import DocLayoutModel
    from babeldoc.format.pdf.high_level import translate
    from babeldoc.format.pdf.translation_config import TranslationConfig
    from babeldoc.format.pdf.translation_config import WatermarkOutputMode
    from babeldoc.glossary import Glossary
    from babeldoc.glossary import GlossaryEntry
    from babeldoc.translator.translator import BaseTranslator
    from babeldoc.translator.translator import OpenAITranslator
    from babeldoc.translator.translator import set_translate_rate_limiter
except ImportError as exc:  # pragma: no cover - depends on optional environment
    raise SystemExit(
        "BabelDOC is required. Install requirements-babeldoc.txt in an isolated "
        f"Python 3.12 environment. Import failed: {exc}"
    ) from exc


LIGATURES = str.maketrans(
    {
        "ﬁ": "fi",
        "ﬂ": "fl",
        "ﬀ": "ff",
        "ﬃ": "ffi",
        "ﬄ": "ffl",
    }
)
URL_OR_EMAIL = re.compile(r"(?:https?://|www\.)\S+|[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}")
NUMERIC_CITATION = re.compile(r"\[(?:\d+[a-z]?\s*(?:[,;–-]\s*\d+[a-z]?\s*)*)\]")
AUTHOR_YEAR_CITATION = re.compile(
    r"\((?:[A-Z][A-Za-z'’-]+(?:\s+(?:et\s+al\.|and|&|[A-Z][A-Za-z'’-]+))*"
    r"\s*,?\s*(?:19|20)\d{2}[a-z]?(?:\s*;\s*)?)+\)"
)
FORMULA_TOKEN = re.compile(r"ZXQFORM\d{4}QXZ", re.IGNORECASE)
ACRONYM_OR_BRAND = re.compile(
    r"(?<![A-Za-z0-9_])(?!ZXQ(?:FORM|B)\d+QXZ)"
    r"(?:[A-Z]{2,}[A-Z0-9-]*|[A-Z][a-z]+[A-Z][A-Za-z0-9-]*)"
    r"(?![A-Za-z0-9_])"
)
LEGACY_IDENTIFIER = re.compile(
    r"(?<![A-Za-z0-9_])[A-Z][A-Z0-9-]{1,15}(?![A-Za-z0-9_])"
)
WORD = re.compile(r"[A-Za-zÀ-ÖØ-öø-ÿ]+(?:[-'][A-Za-zÀ-ÖØ-öø-ÿ]+)*")
ACADEMIC_SYSTEM_PROMPT = """You translate machine-learning academic papers into precise Simplified Chinese.
Preserve the paper's meaning, claims, uncertainty, citations, equations, variables, units, model names, dataset names, and acronyms. Keep recognizable model and method names such as PlaNet as abbreviations; do not invent Chinese expansions. Use every supplied glossary target exactly and consistently. Prefer established technical Chinese over literal word-for-word translation. Output only the translated content required by the caller."""
UNRESOLVED_PLACEHOLDER = re.compile(
    r"ZXQ[A-Z]+\d+QXZ|<\s*/?\s*style\b|[｛{]\s*[vV]\s*\d+\s*[｝}]"
)
BANNED_ZH_TERMS = {
    "可循环状态空间模型": "循环状态空间模型",
    "复制状态空间模型": "循环状态空间模型",
    "复发状态空间模型": "循环状态空间模型",
    "圆体": "圆形节点",
}


def normalized(text: str) -> str:
    return re.sub(r"\s+", " ", text.translate(LIGATURES)).strip().casefold()


def load_mapping(path: Path | None) -> dict[str, str]:
    if path is None:
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not all(
        isinstance(key, str) and isinstance(value, str)
        for key, value in data.items()
    ):
        raise ValueError(f"expected a string-to-string JSON object: {path}")
    return {key.strip(): value.strip() for key, value in data.items() if key.strip()}


def text_from_block(block: dict) -> str:
    return " ".join(
        "".join(span.get("text", "") for span in line.get("spans", []))
        for line in block.get("lines", [])
    ).strip()


def block_max_font_size(block: dict) -> float:
    return max(
        (
            float(span.get("size", 0.0))
            for line in block.get("lines", [])
            for span in line.get("spans", [])
        ),
        default=0.0,
    )


def probable_author_or_affiliation(text: str, page_number: int, y0: float, height: float) -> bool:
    if page_number != 1 or y0 > height * 0.47:
        return False
    words = re.findall(r"[A-Za-zÀ-ÖØ-öø-ÿ]+", text)
    if not 2 <= len(words) <= 100:
        return False
    prose = re.search(
        r"\b(?:is|are|was|were|we|our|this|that|using|learn|model|method|result|planning)\b",
        text,
        re.IGNORECASE,
    )
    titlecase = sum(word[:1].isupper() for word in words)
    affiliation = bool(
        re.search(
            r"\b(?:University|Institute|Laboratory|Research|Correspondence|Google|DeepMind)\b",
            text,
        )
    )
    return prose is None and (titlecase / len(words) >= 0.52 or affiliation)


def source_nontranslation_rects(source: pymupdf.Document) -> dict[int, list[pymupdf.Rect]]:
    """Locate author, formula-only, bibliography, and publisher regions."""
    ignored: dict[int, list[pymupdf.Rect]] = defaultdict(list)
    in_references = False
    for page_number, page in enumerate(source, 1):
        blocks = [
            block
            for block in page.get_text("dict", sort=True).get("blocks", [])
            if block.get("type") == 0
        ]
        for block in blocks:
            text = text_from_block(block)
            rect = pymupdf.Rect(block["bbox"])
            normalized_text = normalized(text).rstrip(".")
            if re.fullmatch(r"(?:references|bibliography)", normalized_text):
                in_references = True
                continue
            post_reference_heading = (
                block_max_font_size(block) >= 10.5
                and len(text) <= 100
                and bool(
                    re.match(
                        r"^(?:Appendix|Supplementary|Additional Experiments?|"
                        r"[A-J]\.\s+(?:Hyper Parameters|Planning Algorithm|"
                        r"Multi-Task Learning|Latent Overshooting|Activation Function|"
                        r"Bound Derivations|Additional Related Work|Video Predictions|"
                        r"State Diagnostics|Planning Parameters))$",
                        re.sub(r"\s+", " ", text).strip(),
                    )
                )
            )
            if in_references and post_reference_heading:
                in_references = False
            words = WORD.findall(text)
            visible = sum(not char.isspace() for char in text)
            letters = sum(char.isalpha() for char in text)
            formula_like = (
                len(words) < 5
                or (visible > 0 and letters / visible < 0.30)
                or bool(re.fullmatch(r"[\W\d_]+", text))
            )
            first_page_footer = page_number == 1 and rect.y0 > page.rect.height * 0.82
            if (
                in_references
                or formula_like
                or first_page_footer
                or probable_author_or_affiliation(
                    text, page_number, rect.y0, page.rect.height
                )
            ):
                ignored[page_number].append(rect)
    return ignored


def mostly_inside(rect: pymupdf.Rect, candidates: list[pymupdf.Rect]) -> bool:
    area = max(rect.get_area(), 1.0)
    covered = sum((rect & candidate).get_area() for candidate in candidates)
    return min(covered, area) / area >= 0.30


def untranslated_prose(
    output: pymupdf.Document,
    ignored: dict[int, list[pymupdf.Rect]],
) -> list[dict]:
    residues: list[dict] = []
    for page_number, page in enumerate(output, 1):
        for block in page.get_text("dict", sort=True).get("blocks", []):
            if block.get("type") != 0:
                continue
            text = text_from_block(block)
            english_words = re.findall(r"\b[A-Za-z][A-Za-z'-]{2,}\b", text)
            if len(english_words) < 10:
                continue
            # Translated acknowledgements legitimately retain personal names.
            cjk_present = bool(re.search(r"[\u3400-\u9fff]", text))
            proper_name_ratio = sum(word[:1].isupper() for word in english_words) / len(
                english_words
            )
            if proper_name_ratio >= 0.85 or (
                cjk_present and proper_name_ratio >= 0.65
            ):
                continue
            rect = pymupdf.Rect(block["bbox"])
            if mostly_inside(rect, ignored.get(page_number, [])):
                continue
            residues.append(
                {
                    "page": page_number,
                    "bbox": [round(value, 2) for value in rect],
                    "english_words": len(english_words),
                    "text": re.sub(r"\s+", " ", text)[:260],
                }
            )
    return residues


def render_rgb(page: pymupdf.Page, scale: float) -> np.ndarray:
    pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)
    return np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, 3)


def outside_text_change_ratios(
    source: Sequence[pymupdf.Page],
    output: Sequence[pymupdf.Page],
    scale: float,
) -> list[float]:
    ratios: list[float] = []
    for source_page, output_page in zip(source, output, strict=True):
        before = render_rgb(source_page, scale)
        after = render_rgb(output_page, scale)
        if before.shape != after.shape:
            ratios.append(1.0)
            continue
        mask = np.ones(before.shape[:2], dtype=bool)
        for block in source_page.get_text("dict").get("blocks", []):
            if block.get("type") != 0:
                continue
            rect = pymupdf.Rect(block["bbox"])
            rect = pymupdf.Rect(rect.x0 - 3, rect.y0 - 3, rect.x1 + 3, rect.y1 + 3)
            x0 = max(0, int(rect.x0 * scale))
            y0 = max(0, int(rect.y0 * scale))
            x1 = min(mask.shape[1], int(np.ceil(rect.x1 * scale)))
            y1 = min(mask.shape[0], int(np.ceil(rect.y1 * scale)))
            mask[y0:y1, x0:x1] = False
        changed = np.max(np.abs(before.astype(np.int16) - after.astype(np.int16)), axis=2) > 48
        ratios.append(float(changed[mask].mean()) if mask.any() else 0.0)
    return ratios


def selected_page_numbers(total: int, expression: str | None) -> list[int]:
    """Parse BabelDOC's 1-based comma/range page expression for QC."""
    if not expression:
        return list(range(1, total + 1))
    result: list[int] = []
    for item in expression.split(","):
        item = item.strip()
        if not item:
            continue
        if "-" in item:
            start_text, end_text = item.split("-", 1)
            start = int(start_text) if start_text else 1
            end = int(end_text) if end_text else total
            if start > end:
                start, end = end, start
            result.extend(range(start, end + 1))
        else:
            result.append(int(item))
    unique = list(dict.fromkeys(result))
    if not unique or any(page < 1 or page > total for page in unique):
        raise ValueError(f"invalid page expression for {total}-page PDF: {expression}")
    return unique


def validate_pdf(
    source_path: Path,
    output_path: Path,
    glossary: dict[str, str],
    render_scale: float,
    max_outside_change_ratio: float,
    pages: str | None = None,
) -> dict:
    source = pymupdf.open(source_path)
    output = pymupdf.open(output_path)
    try:
        selected_numbers = selected_page_numbers(len(source), pages)
        selected_source = [source[number - 1] for number in selected_numbers]
        output_pages = [page for page in output]
        source_sizes = [
            (round(page.rect.width, 3), round(page.rect.height, 3))
            for page in selected_source
        ]
        output_sizes = [
            (round(page.rect.width, 3), round(page.rect.height, 3))
            for page in output_pages
        ]
        page_geometry_match = (
            len(selected_source) == len(output_pages) and source_sizes == output_sizes
        )
        output_text = unicodedata.normalize(
            "NFKC", "\n".join(page.get_text() for page in output_pages)
        )
        placeholders = sorted(set(UNRESOLVED_PLACEHOLDER.findall(output_text)))
        ignored_original = source_nontranslation_rects(source)
        ignored = {
            output_number: ignored_original.get(source_number, [])
            for output_number, source_number in enumerate(selected_numbers, 1)
        }
        residues = untranslated_prose(output, ignored)
        outside_ratios = (
            outside_text_change_ratios(selected_source, output_pages, render_scale)
            if page_geometry_match
            else [1.0]
        )
        changed_pages = [
            {"page": index, "ratio": round(ratio, 6)}
            for index, ratio in enumerate(outside_ratios, 1)
            if ratio > max_outside_change_ratio
        ]
        source_text = "\n".join(page.get_text() for page in selected_source)
        active_terms = {
            source_term: target
            for source_term, target in glossary.items()
            if re.search(re.escape(source_term), source_text, re.IGNORECASE)
        }
        output_compact = re.sub(r"\s+", "", output_text)
        missing_targets = [
            {"source": source_term, "expected": target}
            for source_term, target in active_terms.items()
            if re.sub(r"\s+", "", unicodedata.normalize("NFKC", target))
            not in output_compact
        ]
        banned_terms = [
            {"found": bad, "expected": expected}
            for bad, expected in BANNED_ZH_TERMS.items()
            if bad in output_text
        ]
        required_names = [
            name for name in ("PlaNet", "RSSM", "MPC", "CEM", "POMDP", "RNN", "SSM", "VAE")
            if name in source_text and name not in output_text
        ]
        status = "PASS" if not (
            not page_geometry_match
            or placeholders
            or residues
            or changed_pages
            or missing_targets
            or banned_terms
            or required_names
        ) else "REVIEW"
        return {
            "status": status,
            "source": str(source_path),
            "output": str(output_path),
            "pages_source_total": len(source),
            "pages_selected": selected_numbers,
            "pages_output": len(output),
            "page_geometry_match": page_geometry_match,
            "page_sizes_source": source_sizes,
            "page_sizes_output": output_sizes,
            "unresolved_placeholders": placeholders,
            "untranslated_prose_count": len(residues),
            "untranslated_prose": residues,
            "outside_text_change_max_ratio": round(max(outside_ratios, default=0.0), 6),
            "outside_text_changed_pages": changed_pages,
            "active_glossary_terms": len(active_terms),
            "missing_glossary_targets": missing_targets,
            "banned_terminology": banned_terms,
            "missing_required_names": required_names,
            "image_objects_source": sum(
                len(page.get_images(full=True)) for page in selected_source
            ),
            "image_objects_output": sum(len(page.get_images(full=True)) for page in output),
        }
    finally:
        source.close()
        output.close()


def write_json(path: Path, value: dict) -> None:
    part = path.with_suffix(path.suffix + ".part")
    part.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    part.replace(path)


def replace_literal_labels(
    pdf_path: Path,
    replacements: dict[str, str],
    font_path: Path,
) -> dict[str, int]:
    """Replace short natural-language labels that layout models classify as math."""
    if not replacements:
        return {}
    document = pymupdf.open(pdf_path)
    hit_counts = {source: 0 for source in replacements}
    try:
        for page in document:
            page_replacements: list[tuple[pymupdf.Rect, str, float, int]] = []
            spans = [
                (span, tuple(line.get("dir", (1.0, 0.0))))
                for block in page.get_text("dict").get("blocks", [])
                if block.get("type") == 0
                for line in block.get("lines", [])
                for span in line.get("spans", [])
            ]
            for source_spec, target in replacements.items():
                page_prefix, separator, source = source_spec.partition("::")
                if not separator:
                    source = source_spec
                elif not page_prefix.isdigit():
                    raise ValueError(
                        f"literal overlay page prefix must be numeric: {source_spec}"
                    )
                elif int(page_prefix) != page.number + 1:
                    continue
                for rect in page.search_for(source):
                    matched_spans = [
                        (span, direction)
                        for span, direction in spans
                        if (pymupdf.Rect(span["bbox"]) & rect).get_area() > 0
                    ]
                    sizes = [
                        float(span.get("size", 8.0))
                        for span, _ in matched_spans
                    ]
                    font_size = min(sizes, default=max(6.0, rect.height * 0.72))
                    direction = matched_spans[0][1] if matched_spans else (1.0, 0.0)
                    rotation = 90 if abs(direction[1]) > abs(direction[0]) else 0
                    page.add_redact_annot(rect, fill=(1, 1, 1))
                    page_replacements.append((rect, target, font_size, rotation))
                    hit_counts[source_spec] += 1
            if not page_replacements:
                continue
            page.apply_redactions(images=0, graphics=0)
            font_name = f"ReviewCJK{page.number}"
            page.insert_font(fontname=font_name, fontfile=str(font_path))
            for rect, target, font_size, rotation in page_replacements:
                if rotation:
                    box = pymupdf.Rect(rect.x0 - 1, rect.y0, rect.x1 + 1, rect.y1)
                    fitted_size = min(
                        font_size,
                        box.height / max(1.0, len(target) * 0.95),
                    )
                    page.insert_text(
                        pymupdf.Point(box.x1 - 1, box.y1),
                        target,
                        fontsize=fitted_size,
                        fontname=font_name,
                        color=(0, 0, 0),
                        rotate=rotation,
                        overlay=True,
                    )
                else:
                    baseline = pymupdf.Point(
                        rect.x0, rect.y1 - max(1.0, rect.height * 0.16)
                    )
                    page.insert_text(
                        baseline,
                        target,
                        fontsize=font_size,
                        fontname=font_name,
                        color=(0, 0, 0),
                        overlay=True,
                    )
        missing = [source for source, count in hit_counts.items() if count == 0]
        if missing:
            raise RuntimeError(f"literal label replacements not found: {missing}")
        temporary = pdf_path.with_suffix(".literal.part.pdf")
        document.save(temporary, garbage=4, deflate=True)
        document.close()
        temporary.replace(pdf_path)
        return hit_counts
    finally:
        if not document.is_closed:
            document.close()


def apply_manual_text_patches(
    pdf_path: Path,
    patches_path: Path | None,
    font_path: Path,
) -> int:
    """Apply reviewed coordinate-level fixes for irreducible local collisions."""
    if patches_path is None:
        return 0
    patches = json.loads(patches_path.read_text(encoding="utf-8"))
    if not isinstance(patches, list):
        raise ValueError(f"manual text patches must be a JSON list: {patches_path}")
    document = pymupdf.open(pdf_path)
    try:
        by_page: dict[int, list[dict]] = defaultdict(list)
        for patch in patches:
            if not isinstance(patch, dict):
                raise ValueError("each manual text patch must be an object")
            page_number = patch.get("page")
            rect = patch.get("redact")
            text = patch.get("text")
            position = patch.get("position")
            if (
                not isinstance(page_number, int)
                or not 1 <= page_number <= len(document)
                or not isinstance(rect, list)
                or len(rect) != 4
                or not all(isinstance(value, (int, float)) for value in rect)
                or not isinstance(text, str)
                or not isinstance(position, list)
                or len(position) != 2
                or not all(isinstance(value, (int, float)) for value in position)
            ):
                raise ValueError(f"invalid manual text patch: {patch}")
            by_page[page_number].append(patch)
        for page_number, page_patches in by_page.items():
            page = document[page_number - 1]
            for patch in page_patches:
                page.add_redact_annot(pymupdf.Rect(patch["redact"]), fill=(1, 1, 1))
            page.apply_redactions(images=0, graphics=0)
            font_name = f"ManualCJK{page.number}"
            page.insert_font(fontname=font_name, fontfile=str(font_path))
            for patch in page_patches:
                page.insert_text(
                    pymupdf.Point(*patch["position"]),
                    patch["text"],
                    fontsize=float(patch.get("font_size", 7.0)),
                    fontname=font_name,
                    color=(0, 0, 0),
                    rotate=int(patch.get("rotate", 0)),
                    overlay=True,
                )
        temporary = pdf_path.with_suffix(".manual.part.pdf")
        document.save(temporary, garbage=4, deflate=True)
        document.close()
        temporary.replace(pdf_path)
        return len(patches)
    finally:
        if not document.is_closed:
            document.close()


class AcademicBingTranslator(BaseTranslator):
    """Bing text transport with deterministic academic-term restoration."""

    name = "academic-bing"
    model = "bing-web"
    USER_AGENT = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0"
    )

    def __init__(
        self,
        glossary: dict[str, str],
        corrections: dict[str, str],
        timeout: float,
    ) -> None:
        super().__init__("en", "zh", ignore_cache=False)
        self.glossary = glossary
        self.corrections = sorted(
            ((normalized(source), target) for source, target in corrections.items()),
            key=lambda item: len(item[0]),
            reverse=True,
        )
        self.timeout = timeout
        self.local = threading.local()
        quality_data = json.dumps(
            {"glossary": glossary, "corrections": corrections},
            ensure_ascii=False,
            sort_keys=True,
        )
        self.add_cache_impact_parameters(
            "academic_rules", hashlib.sha256(quality_data.encode()).hexdigest()
        )

    def get_formular_placeholder(self, placeholder_id: int | str):
        if isinstance(placeholder_id, str) and not placeholder_id.isdigit():
            token_pattern = f"ZXQFORM{placeholder_id}QXZ"
            return token_pattern, token_pattern
        token = f"ZXQFORM{int(placeholder_id):04d}QXZ"
        return token, re.escape(token)

    def do_llm_translate(self, text, rate_limit_params: dict | None = None):
        raise NotImplementedError

    def do_translate(self, text: str, rate_limit_params: dict | None = None) -> str:
        corrected = self._reviewed_correction(text)
        if corrected is not None:
            return corrected
        protected, restorations = self._protect(text)
        pieces = [self._request(piece) for piece in self._split(protected)]
        output = " ".join(piece for piece in pieces if piece).strip()
        output = self._restore(output, restorations)
        return self._source_conditioned_cleanup(text, output)

    def _reviewed_correction(self, text: str) -> str | None:
        source = normalized(text)
        for prefix, target in self.corrections:
            if not source.startswith(prefix):
                continue
            # A short correction must not replace a much longer BabelDOC paragraph.
            if len(target) < max(12, int(len(source) * 0.12)):
                continue
            return target
        return None

    def _protect(self, text: str) -> tuple[str, list[tuple[str, str]]]:
        restorations: list[tuple[str, str]] = []

        def reserve(value: str, target: str) -> str:
            token = f"ZXQB{len(restorations):04d}QXZ"
            restorations.append((token, target))
            return f" {token} "

        def apply(pattern: re.Pattern[str], target=None) -> None:
            nonlocal text
            text = pattern.sub(
                lambda match: reserve(
                    match.group(0),
                    target(match) if callable(target) else (target or match.group(0)),
                ),
                text,
            )

        apply(FORMULA_TOKEN)
        apply(URL_OR_EMAIL)
        apply(NUMERIC_CITATION)
        apply(AUTHOR_YEAR_CITATION)
        for source in sorted(self.glossary, key=len, reverse=True):
            phrase = re.compile(
                rf"(?<![A-Za-z0-9_]){re.escape(source)}(?![A-Za-z0-9_])",
                re.IGNORECASE,
            )
            apply(phrase, self.glossary[source])
        apply(ACRONYM_OR_BRAND)
        return re.sub(r"\s+", " ", text).strip(), restorations

    @staticmethod
    def _split(text: str, limit: int = 850) -> list[str]:
        if len(text) <= limit:
            return [text]
        sentences = re.split(r"(?<=[.!?])\s+(?=[A-Z0-9{])", text)
        result: list[str] = []
        current = ""
        for sentence in sentences:
            if len(sentence) > limit:
                words = sentence.split()
                for word in words:
                    if current and len(current) + len(word) + 1 > limit:
                        result.append(current)
                        current = ""
                    current = f"{current} {word}".strip()
                continue
            candidate = f"{current} {sentence}".strip()
            if current and len(candidate) > limit:
                result.append(current)
                current = sentence
            else:
                current = candidate
        if current:
            result.append(current)
        return result

    def _client(self):
        cached = getattr(self.local, "bing", None)
        if cached is not None:
            return cached
        session = requests.Session()
        headers = {"User-Agent": self.USER_AGENT}
        response = session.get(
            "https://www.bing.com/translator", headers=headers, timeout=self.timeout
        )
        response.raise_for_status()
        ig = re.findall(r'"ig":"(.*?)"', response.text)[0]
        iid = re.findall(r'data-iid="(.*?)"', response.text)[-1]
        key, token = re.findall(
            r'params_AbusePreventionHelper\s*=\s*\[(.*?),"(.*?)",', response.text
        )[0]
        cached = (session, response.url[:-10], ig, iid, key, token, headers)
        self.local.bing = cached
        return cached

    def _request(self, text: str) -> str:
        compact = re.sub(
            r"ZXQB(\d{4})QXZ", lambda match: "{B" + str(int(match.group(1))) + "}", text
        )
        last_error: Exception | None = None
        for attempt in range(4):
            try:
                session, url, ig, iid, key, token, headers = self._client()
                response = session.post(
                    f"{url}ttranslatev3?IG={ig}&IID={iid}",
                    data={
                        "fromLang": "en",
                        "to": "zh-Hans",
                        "text": compact,
                        "token": token,
                        "key": key,
                    },
                    headers=headers,
                    timeout=self.timeout,
                )
                response.raise_for_status()
                return str(response.json()[0]["translations"][0]["text"]).strip()
            except (requests.RequestException, KeyError, IndexError, ValueError) as exc:
                last_error = exc
                self.local.bing = None
                if attempt < 3:
                    time.sleep(2**attempt)
        raise RuntimeError(f"Bing translation failed after four attempts: {last_error}")

    @staticmethod
    def _restore(text: str, restorations: list[tuple[str, str]]) -> str:
        for index, (token, target) in enumerate(restorations):
            patterns = [
                re.escape(token),
                rf"[{{｛]\s*B\s*{index}\s*[}}｝]",
            ]
            combined = re.compile("|".join(patterns), re.IGNORECASE)
            text, count = combined.subn(lambda _: target, text)
            if count != 1:
                raise RuntimeError(
                    f"protected token {token} occurred {count} times after translation"
                )
        return re.sub(r"\s+([，。；：！？,.!?;:])", r"\1", text).strip()

    @staticmethod
    def _source_conditioned_cleanup(source: str, target: str) -> str:
        source_norm = normalized(source)
        if "recurrent state space model" in source_norm:
            for bad in (
                "可循环状态空间模型",
                "复制状态空间模型",
                "复发状态空间模型",
            ):
                target = target.replace(bad, "循环状态空间模型")
        if "circles represent stochastic variables" in source_norm:
            target = target.replace("圆体", "圆形节点")
        target = re.sub(r"(?<=[\u3400-\u9fff])\s+(?=[\u3400-\u9fff])", "", target)
        return target.strip()


class AcademicNLLBTranslator(AcademicBingTranslator):
    """Run a local Hugging Face seq2seq model with academic protection rules."""

    name = "academic-nllb"
    model = "facebook/nllb-200-distilled-600M"

    def __init__(
        self,
        glossary: dict[str, str],
        corrections: dict[str, str],
        model_name: str,
        device: str,
    ) -> None:
        # AcademicBingTranslator initializes the reviewed-correction, glossary,
        # formula, citation, and identifier protection pipeline. No web client is
        # created unless its _request implementation is called; this class fully
        # replaces that method with local inference.
        super().__init__(glossary, corrections, timeout=0.0)
        try:
            import torch
            from transformers import AutoModelForSeq2SeqLM
            from transformers import AutoTokenizer
        except ImportError as exc:  # pragma: no cover - optional dependency
            raise SystemExit(
                "NLLB dependencies are missing; install requirements-nllb.txt"
            ) from exc

        if device == "auto":
            device = "cuda" if torch.cuda.is_available() else "cpu"
        if device.startswith("cuda") and not torch.cuda.is_available():
            raise SystemExit(f"CUDA was requested but is unavailable: {device}")
        self._torch = torch
        self._device = torch.device(device)
        self._is_nllb = "nllb" in model_name.casefold()
        tokenizer_kwargs = {"src_lang": "eng_Latn"} if self._is_nllb else {}
        self._tokenizer = AutoTokenizer.from_pretrained(model_name, **tokenizer_kwargs)
        dtype = torch.float16 if self._device.type == "cuda" else torch.float32
        self._translation_model = AutoModelForSeq2SeqLM.from_pretrained(
            model_name,
            torch_dtype=dtype,
        ).to(self._device)
        self._translation_model.eval()
        self._forced_bos_token_id = (
            self._tokenizer.convert_tokens_to_ids("zho_Hans")
            if self._is_nllb
            else None
        )
        self._generation_lock = threading.Lock()
        self._exact_glossary = {
            normalized(source): target for source, target in glossary.items()
        }
        self.add_cache_impact_parameters("nllb_model", model_name)

    def _reviewed_correction(self, text: str) -> str | None:
        corrected = super()._reviewed_correction(text)
        if corrected is not None:
            return corrected
        return self._exact_glossary.get(normalized(text))

    @staticmethod
    def _split(text: str, limit: int = 560) -> list[str]:
        return AcademicBingTranslator._split(text, limit=limit)

    @staticmethod
    def _source_sentinel_ids(text: str) -> list[int]:
        return [int(value) for value in re.findall(r"ZXQB(\d{4})QXZ", text)]

    @staticmethod
    def _output_sentinel_ids(text: str) -> list[int]:
        pattern = re.compile(
            r"ZXQB0*(\d+)QXZ|[{{｛]\s*B\s*0*(\d+)\s*[}}｝]",
            re.IGNORECASE,
        )
        return [
            int(first or second)
            for first, second in pattern.findall(text)
        ]

    def _request(self, text: str) -> str:
        output = self._model_request(text)
        expected = Counter(self._source_sentinel_ids(text))
        observed = Counter(self._output_sentinel_ids(output))
        if expected == observed:
            return output

        # Retry shorter spans. If the model still alters a sentinel, translate
        # only the prose around it and reconstruct the sentinel deterministically.
        if len(text) > 150:
            midpoint = len(text) / 2
            boundaries = [
                match.start()
                for match in re.finditer(r"(?<=[.!?;:])\s+|\s+", text)
                if 45 <= match.start() <= len(text) - 45
            ]
            if boundaries:
                boundary = min(boundaries, key=lambda position: abs(position - midpoint))
                return " ".join(
                    (self._request(text[:boundary]), self._request(text[boundary:].strip()))
                ).strip()

        parts = re.split(r"(ZXQB\d{4}QXZ)", text)
        rebuilt: list[str] = []
        for part in parts:
            match = re.fullmatch(r"ZXQB(\d{4})QXZ", part)
            if match:
                rebuilt.append("{B" + str(int(match.group(1))) + "}")
            elif part.strip():
                rebuilt.append(self._model_request(part))
        return " ".join(item for item in rebuilt if item).strip()

    def _model_request(self, text: str) -> str:
        # Short, visible sentinels survive NLLB much more reliably than long
        # pseudo-words. Convert them back before the common restoration pass.
        compact = re.sub(
            r"ZXQB(\d{4})QXZ",
            lambda match: "{B" + str(int(match.group(1))) + "}",
            text,
        )
        inputs = self._tokenizer(
            compact,
            return_tensors="pt",
            truncation=True,
            max_length=512,
        ).to(self._device)
        input_length = int(inputs["input_ids"].shape[-1])
        generation_options = {
            "max_new_tokens": min(768, max(96, input_length * 3)),
            "num_beams": 4,
            "length_penalty": 1.0,
            "no_repeat_ngram_size": 3,
        }
        if self._forced_bos_token_id is not None:
            generation_options["forced_bos_token_id"] = self._forced_bos_token_id
        with self._generation_lock, self._torch.inference_mode():
            generated = self._translation_model.generate(
                **inputs,
                **generation_options,
            )
        return self._tokenizer.batch_decode(
            generated, skip_special_tokens=True
        )[0].strip()


class CachedAcademicTranslator(BaseTranslator):
    """Serve previously reviewed translations without uploading the PDF text."""

    name = "academic-cache"
    model = "reviewed-jsonl"

    def __init__(
        self,
        glossary: dict[str, str],
        corrections: dict[str, str],
        cache_path: Path,
    ) -> None:
        super().__init__("en", "zh", ignore_cache=True)
        self.glossary = glossary
        self.corrections = sorted(
            ((normalized(source), target) for source, target in corrections.items()),
            key=lambda item: len(item[0]),
            reverse=True,
        )
        self.by_source: dict[str, str] = {}
        for line in cache_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            record = json.loads(line)
            source = record.get("source")
            translation = record.get("translation")
            if isinstance(source, str) and isinstance(translation, str):
                self.by_source[normalized(source)] = translation
        self.candidates = list(self.by_source.items())
        self.misses: list[str] = []
        quality_data = json.dumps(glossary, ensure_ascii=False, sort_keys=True)
        self.add_cache_impact_parameters(
            "academic_rules", hashlib.sha256(quality_data.encode()).hexdigest()
        )

    def get_formular_placeholder(self, placeholder_id: int | str):
        if isinstance(placeholder_id, str) and not placeholder_id.isdigit():
            token_pattern = f"ZXQFORM{placeholder_id}QXZ"
            return token_pattern, token_pattern
        token = f"ZXQFORM{int(placeholder_id):04d}QXZ"
        return token, re.escape(token)

    def do_llm_translate(self, text, rate_limit_params: dict | None = None):
        raise NotImplementedError

    def do_translate(self, text: str, rate_limit_params: dict | None = None) -> str:
        corrected = self._reviewed_correction(text)
        if corrected is not None:
            return corrected
        outputs: list[str] = []
        for chunk in self._split_sentences(text):
            protected, restorations = self._legacy_protect(chunk)
            translated = self._lookup(protected)
            if translated is None:
                self.misses.append(chunk)
                outputs.append(chunk)
                continue
            outputs.append(self._legacy_restore(translated, restorations))
        result = " ".join(outputs).strip()
        return AcademicBingTranslator._source_conditioned_cleanup(text, result)

    def _reviewed_correction(self, text: str) -> str | None:
        source = normalized(text)
        for prefix, target in self.corrections:
            if not source.startswith(prefix):
                continue
            if len(target) < max(12, int(len(source) * 0.12)):
                continue
            return target
        return None

    @staticmethod
    def _split_sentences(text: str, max_words: int = 55) -> list[str]:
        if len(WORD.findall(text)) <= max_words:
            return [text]
        sentences = re.split(r"(?<=[.!?])\s+(?=[A-Z0-9({])", text)
        chunks: list[str] = []
        current: list[str] = []
        count = 0
        for sentence in sentences:
            sentence_count = len(WORD.findall(sentence))
            if current and count + sentence_count > max_words:
                chunks.append(" ".join(current))
                current, count = [], 0
            if sentence_count > max_words:
                tokens = sentence.split()
                for start in range(0, len(tokens), max_words):
                    if current:
                        chunks.append(" ".join(current))
                        current, count = [], 0
                    chunks.append(" ".join(tokens[start : start + max_words]))
            else:
                current.append(sentence)
                count += sentence_count
        if current:
            chunks.append(" ".join(current))
        return chunks

    def _legacy_protect(self, text: str) -> tuple[str, list[tuple[str, str]]]:
        restorations: list[tuple[str, str]] = []

        def reserve(match: re.Match[str], kind: str, target: str) -> str:
            token = f"ZXQ{kind}{len(restorations):04d}QXZ"
            restorations.append((token, target))
            return f" {token} "

        text = URL_OR_EMAIL.sub(
            lambda match: reserve(match, "URL", match.group(0)), text
        )
        text = NUMERIC_CITATION.sub(
            lambda match: reserve(match, "CITATION", match.group(0)), text
        )
        text = AUTHOR_YEAR_CITATION.sub(
            lambda match: reserve(match, "CITATION", match.group(0)), text
        )
        text = LEGACY_IDENTIFIER.sub(
            lambda match: reserve(match, "IDENTIFIER", match.group(0)), text
        )
        for source in sorted(self.glossary, key=len, reverse=True):
            phrase = re.compile(
                rf"(?<![A-Za-z0-9_]){re.escape(source)}(?![A-Za-z0-9_])",
                re.IGNORECASE,
            )
            text = phrase.sub(
                lambda match, target=self.glossary[source]: reserve(
                    match, "TERM", target
                ),
                text,
            )
        return re.sub(r"\s+", " ", text).strip(), restorations

    def _lookup(self, protected: str) -> str | None:
        key = normalized(protected)
        exact = self.by_source.get(key)
        if exact is not None:
            return exact
        best_ratio = 0.0
        best: str | None = None
        for candidate, translation in self.candidates:
            length_ratio = len(candidate) / max(1, len(key))
            if not 0.72 <= length_ratio <= 1.28:
                continue
            ratio = difflib.SequenceMatcher(None, key, candidate, autojunk=False).ratio()
            if ratio > best_ratio:
                best_ratio = ratio
                best = translation
        return best if best_ratio >= 0.94 else None

    @staticmethod
    def _legacy_restore(
        text: str, restorations: list[tuple[str, str]]
    ) -> str:
        for token, target in restorations:
            pattern = re.compile(
                r"[\s\u200b_-]*".join(re.escape(char) for char in token),
                re.IGNORECASE,
            )
            text, count = pattern.subn(lambda _: target, text)
            if count < 1:
                raise RuntimeError(f"cached translation lost protected token {token}")
        return re.sub(r"\s+([，。；：！？,.!?;:])", r"\1", text).strip()


class CaptureAcademicTranslator(BaseTranslator):
    """Capture BabelDOC's reconstructed paragraphs without translating them."""

    name = "academic-capture"
    model = "paragraph-dump"

    def __init__(self) -> None:
        super().__init__("en", "zh", ignore_cache=True)
        self.records: list[str] = []
        self._seen: set[str] = set()
        self._record_lock = threading.Lock()

    def get_formular_placeholder(self, placeholder_id: int | str):
        if isinstance(placeholder_id, str) and not placeholder_id.isdigit():
            token_pattern = f"ZXQFORM{placeholder_id}QXZ"
            return token_pattern, token_pattern
        token = f"ZXQFORM{int(placeholder_id):04d}QXZ"
        return token, re.escape(token)

    def do_llm_translate(self, text, rate_limit_params: dict | None = None):
        raise NotImplementedError

    def do_translate(self, text: str, rate_limit_params: dict | None = None) -> str:
        key = normalized(text)
        with self._record_lock:
            if key not in self._seen:
                self._seen.add(key)
                self.records.append(text)
        return text


class ReviewedAcademicTranslator(BaseTranslator):
    """Use human-reviewed translations keyed to a captured BabelDOC segment set."""

    name = "academic-reviewed"
    model = "indexed-human-review"

    def __init__(self, segments_path: Path, reviews_path: Path) -> None:
        super().__init__("en", "zh", ignore_cache=True)
        segment_document = json.loads(segments_path.read_text(encoding="utf-8"))
        reviews = json.loads(reviews_path.read_text(encoding="utf-8"))
        segments = segment_document.get("segments")
        if not isinstance(segments, list) or not all(
            isinstance(item, str) for item in segments
        ):
            raise ValueError(f"invalid captured segment document: {segments_path}")
        if not isinstance(reviews, dict):
            raise ValueError(f"expected an index-to-translation object: {reviews_path}")
        expected_indexes = {str(index) for index in range(len(segments))}
        missing_indexes = expected_indexes.difference(reviews)
        extra_indexes = reviews.keys() - expected_indexes
        if missing_indexes or extra_indexes:
            raise ValueError(
                f"review coverage mismatch: {len(missing_indexes)} missing, "
                f"{len(extra_indexes)} unexpected"
            )
        self.translations: dict[str, str] = {}
        for raw_index, target in reviews.items():
            if not isinstance(raw_index, str) or not raw_index.isdigit():
                raise ValueError(f"review index must be a decimal string: {raw_index!r}")
            index = int(raw_index)
            if not 0 <= index < len(segments) or not isinstance(target, str) or not target.strip():
                raise ValueError(f"invalid review entry at index {raw_index}")
            source = segments[index]
            target = re.sub(
                r"{{F(\d+)}}",
                lambda match: f"ZXQFORM{int(match.group(1)):04d}QXZ",
                target,
            )
            source_formulas = Counter(FORMULA_TOKEN.findall(source))
            target_formulas = Counter(FORMULA_TOKEN.findall(target))
            if source_formulas != target_formulas:
                raise ValueError(
                    f"review {index} changed formula placeholders: "
                    f"{source_formulas} != {target_formulas}"
                )
            self.translations[normalized(source)] = target.strip()
        self.misses: list[str] = []

    def get_formular_placeholder(self, placeholder_id: int | str):
        if isinstance(placeholder_id, str) and not placeholder_id.isdigit():
            token_pattern = f"ZXQFORM{placeholder_id}QXZ"
            return token_pattern, token_pattern
        token = f"ZXQFORM{int(placeholder_id):04d}QXZ"
        return token, re.escape(token)

    def do_llm_translate(self, text, rate_limit_params: dict | None = None):
        raise NotImplementedError

    def do_translate(self, text: str, rate_limit_params: dict | None = None) -> str:
        translated = self.translations.get(normalized(text))
        if translated is not None:
            return translated
        self.misses.append(text)
        return text


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(
        description="Replace English academic prose in place with BabelDOC."
    )
    result.add_argument("input", type=Path)
    result.add_argument("--output", type=Path, required=True)
    result.add_argument("--glossary", type=Path)
    result.add_argument("--corrections", type=Path)
    result.add_argument(
        "--backend",
        choices=("capture", "reviewed", "cache", "nllb", "openai", "bing"),
        default="cache",
    )
    result.add_argument(
        "--translation-cache",
        type=Path,
        help="Reviewed JSONL translation cache; required by --backend cache.",
    )
    result.add_argument(
        "--segments-output",
        type=Path,
        help="Write BabelDOC paragraph segments; required by --backend capture.",
    )
    result.add_argument(
        "--segments-input",
        type=Path,
        help="Captured segment JSON; required by --backend reviewed.",
    )
    result.add_argument(
        "--reviews",
        type=Path,
        help="Index-to-translation JSON; required by --backend reviewed.",
    )
    result.add_argument(
        "--literal-overlays",
        type=Path,
        help="Exact short-label replacements for text classified as formulas.",
    )
    result.add_argument(
        "--manual-text-patches",
        type=Path,
        help=(
            "Reviewed coordinate-level text fixes for isolated labels that cannot "
            "be reflowed safely."
        ),
    )
    result.add_argument(
        "--overlay-font",
        type=Path,
        default=Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
    )
    result.add_argument("--pages", help="BabelDOC page expression, such as 1-4")
    result.add_argument("--workers", type=int, default=4)
    result.add_argument("--timeout", type=float, default=60.0)
    result.add_argument("--openai-model")
    result.add_argument("--openai-base-url")
    result.add_argument(
        "--nllb-model",
        default="facebook/nllb-200-distilled-600M",
        help="Local Hugging Face seq2seq model (NLLB or Marian-compatible).",
    )
    result.add_argument(
        "--device",
        default="auto",
        help="Local NLLB device: auto, cpu, cuda, or cuda:N.",
    )
    result.add_argument("--qc-render-scale", type=float, default=1.25)
    result.add_argument("--max-outside-change-ratio", type=float, default=0.035)
    result.add_argument(
        "--allow-network-translation",
        action="store_true",
        help="Confirm that extracted PDF text may be sent to the selected service.",
    )
    result.add_argument(
        "--allow-cache-misses",
        action="store_true",
        help="Allow untranslated English when the reviewed local cache is incomplete.",
    )
    result.add_argument(
        "--keep-failed-output",
        type=Path,
        help="Copy a QC-failed PDF here for diagnosis; never use it as a deliverable.",
    )
    result.add_argument("--debug", action="store_true")
    return result


def main() -> int:
    args = parser().parse_args()
    logging.basicConfig(level=logging.DEBUG if args.debug else logging.INFO)
    input_path = args.input.resolve()
    output_path = args.output.resolve()
    glossary_data = load_mapping(args.glossary)
    corrections_data = load_mapping(args.corrections)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    if args.backend == "capture":
        if args.segments_output is None:
            raise SystemExit("--segments-output is required by --backend capture")
        translator = CaptureAcademicTranslator()
    elif args.backend == "reviewed":
        if args.segments_input is None or args.reviews is None:
            raise SystemExit(
                "--segments-input and --reviews are required by --backend reviewed"
            )
        translator = ReviewedAcademicTranslator(args.segments_input, args.reviews)
    elif args.backend == "cache":
        if args.translation_cache is None:
            raise SystemExit("--translation-cache is required by --backend cache")
        translator = CachedAcademicTranslator(
            glossary_data, corrections_data, args.translation_cache
        )
    elif args.backend == "nllb":
        translator = AcademicNLLBTranslator(
            glossary_data,
            corrections_data,
            model_name=args.nllb_model,
            device=args.device,
        )
    elif args.backend == "openai":
        if not args.allow_network_translation:
            raise SystemExit(
                "--allow-network-translation is required before PDF text is sent "
                "to an external translation service"
            )
        model = args.openai_model or os.environ.get("OPENAI_MODEL")
        api_key = os.environ.get("OPENAI_API_KEY")
        if not model or not api_key:
            raise SystemExit("OPENAI_MODEL and OPENAI_API_KEY are required")
        translator = OpenAITranslator(
            lang_in="en",
            lang_out="zh",
            model=model,
            base_url=args.openai_base_url,
            api_key=api_key,
            ignore_cache=False,
        )
    else:
        if not args.allow_network_translation:
            raise SystemExit(
                "--allow-network-translation is required before PDF text is sent "
                "to an external translation service"
            )
        translator = AcademicBingTranslator(
            glossary_data, corrections_data, timeout=args.timeout
        )
    local_backends = {"capture", "reviewed", "nllb"}
    workers = 1 if args.backend in local_backends else max(1, args.workers)
    qps = 1000 if args.backend in local_backends else max(1, min(workers, 5))
    set_translate_rate_limiter(qps)
    glossary = Glossary(
        "paper-reviewed",
        [GlossaryEntry(source, target, "zh") for source, target in glossary_data.items()],
    )
    layout_model = DocLayoutModel.load_onnx()
    config = TranslationConfig(
        translator=translator,
        input_file=input_path,
        lang_in="en",
        lang_out="zh",
        doc_layout_model=layout_model,
        pages=args.pages,
        output_dir=output_path.parent,
        debug=args.debug,
        no_dual=True,
        no_mono=False,
        qps=qps,
        pool_max_workers=workers,
        skip_scanned_detection=True,
        disable_rich_text_translate=args.backend != "openai",
        watermark_output_mode=WatermarkOutputMode.NoWatermark,
        glossaries=[glossary],
        auto_extract_glossary=False,
        save_auto_extracted_glossary=False,
        only_include_translated_page=True,
        enable_graphic_element_process=True,
        remove_non_formula_lines=False,
        figure_table_protection_threshold=0.9,
        primary_font_family="serif",
        custom_system_prompt=ACADEMIC_SYSTEM_PROMPT,
    )
    translated = translate(config)
    generated = translated.no_watermark_mono_pdf_path or translated.mono_pdf_path
    if generated is None or not Path(generated).exists():
        raise RuntimeError("BabelDOC did not produce a monolingual translated PDF")
    if isinstance(translator, CaptureAcademicTranslator):
        segments_path = args.segments_output.resolve()
        segments_path.parent.mkdir(parents=True, exist_ok=True)
        write_json(
            segments_path,
            {"source": str(input_path), "segments": translator.records},
        )
        Path(generated).unlink(missing_ok=True)
        print(f"captured {len(translator.records)} segments: {segments_path}")
        return 0
    if isinstance(translator, ReviewedAcademicTranslator) and translator.misses:
        Path(generated).unlink(missing_ok=True)
        raise RuntimeError(
            f"BabelDOC requested {len(translator.misses)} uncaptured segments; "
            "recapture with the same input and layout settings"
        )
    literal_overlay_hits = replace_literal_labels(
        Path(generated),
        load_mapping(args.literal_overlays),
        args.overlay_font,
    )
    manual_text_patch_count = apply_manual_text_patches(
        Path(generated),
        args.manual_text_patches,
        args.overlay_font,
    )
    if (
        isinstance(translator, CachedAcademicTranslator)
        and translator.misses
        and not args.allow_cache_misses
    ):
        Path(generated).unlink(missing_ok=True)
        previews = "\n".join(f"- {item[:180]}" for item in translator.misses[:10])
        raise RuntimeError(
            f"reviewed cache is incomplete ({len(translator.misses)} misses); "
            "refusing to emit a mixed-language PDF\n" + previews
        )
    report = validate_pdf(
        input_path,
        Path(generated),
        glossary_data,
        render_scale=args.qc_render_scale,
        max_outside_change_ratio=args.max_outside_change_ratio,
        pages=args.pages,
    )
    qc_path = output_path.with_suffix(".qc.json")
    report["output"] = str(output_path)
    report["literal_overlay_hits"] = literal_overlay_hits
    report["manual_text_patch_count"] = manual_text_patch_count
    write_json(qc_path, report)
    if report["status"] != "PASS":
        if args.keep_failed_output is not None:
            failed_path = args.keep_failed_output.resolve()
            failed_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(generated, failed_path)
        Path(generated).unlink(missing_ok=True)
        raise RuntimeError(
            f"strict PDF validation failed; inspect {qc_path} before retrying"
        )
    part = output_path.with_suffix(output_path.suffix + ".part")
    shutil.copy2(generated, part)
    part.replace(output_path)
    if isinstance(translator, CachedAcademicTranslator):
        print(f"cache misses: {len(translator.misses)}", file=sys.stderr)
        for miss in translator.misses[:20]:
            print(f"  untranslated: {miss[:180]}", file=sys.stderr)
    print(output_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
