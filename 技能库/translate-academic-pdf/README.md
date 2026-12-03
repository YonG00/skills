# Translate Academic PDF

> Translate academic papers without throwing away the paper.

![Codex Skill](https://img.shields.io/badge/Codex-Skill-1769AA)
![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB)
![License](https://img.shields.io/badge/License-MIT-green)
[![tests](https://github.com/FertayLageeze/translate-academic-pdf/actions/workflows/tests.yml/badge.svg)](https://github.com/FertayLageeze/translate-academic-pdf/actions/workflows/tests.yml)
[![GitHub release](https://img.shields.io/github/v/release/FertayLageeze/translate-academic-pdf)](https://github.com/FertayLageeze/translate-academic-pdf/releases)

`translate-academic-pdf` is a Codex skill and Python workflow for replacing English academic prose with precise Chinese in the original PDF layout. The default path uses BabelDOC to preserve page size, columns, figures, tables, equations, citations, and graphics while rebuilding only the text layer. A reviewed glossary keeps terminology and acronyms consistent.

Unlike screenshot or side-by-side workflows, the primary output is a Chinese-only PDF with the same number and size of pages as the source. Translated text remains selectable, and formulas and graphics are protected by the layout engine's intermediate representation. Lightweight PyMuPDF overlay, facing-page, and bilingual outputs remain available as fallbacks or review aids.

## Why this exists

Academic PDFs are not ordinary documents. Text, figures, and formulas may share the same internal PDF object. Destructive redaction can silently delete a diagram while appearing to remove only English text.

The default pipeline changes only translatable text:

```text
source PDF → BabelDOC IR/layout → paragraph order → formula + term placeholders
                                                      ↓
Chinese PDF ← adaptive typesetting ← exact restore ← contextual translation + glossary
      └──────── rendered-page, placeholder, English-residue, and terminology QC ────────┘
```

## Highlights

- Replaces prose in the original page layout instead of creating a separate translation document.
- Uses BabelDOC/PDFMathTranslate's proven layout architecture for paragraph reconstruction, formula protection, adaptive typesetting, font mapping, and graphics reconstruction.
- Preserves every original figure, table, equation, vector drawing, page size, and column structure.
- Keeps author names, URLs, emails, citations, identifiers, variables, and units intact.
- Hard-locks paper-specific terminology instead of trusting a model to remember a glossary.
- Detects acronym definitions and rejects known term drift such as four inconsistent translations of RSSM.
- Supports a captured-segment review path so every translated paragraph can be checked against its exact source before layout reconstruction.
- Preserves bibliography entries verbatim by default.
- Splits mixed publisher blocks such as `Article + DOI + title` using typography and geometry.
- Caches translations, so layout-only retries do not rerun the model.
- Supports quality-first OpenAI-compatible LLMs plus Bing, Google, and offline NLLB draft backends.
- Accepts reviewed paragraph overrides through `--corrections`; human edits are applied after cache lookup and audited again.
- Rejects incomplete local caches instead of silently emitting a mixed English/Chinese PDF.
- Requires explicit authorization before extracted PDF text is sent to any network translation service.
- Writes machine-readable layout and terminology reports for the legacy path and requires rendered-page inspection for the BabelDOC path.
- Runs as a Codex skill or as a standalone command-line program.

## Install

Python 3.10 or newer is recommended.

```bash
git clone https://github.com/FertayLageeze/translate-academic-pdf.git
cd translate-academic-pdf
python -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

Install the optional original-layout engine in an isolated Python 3.12 environment:

```bash
python -m pip install -r requirements-babeldoc.txt
```

The quality-first translation backend uses an OpenAI-compatible API. Set `OPENAI_API_KEY` and `OPENAI_MODEL` for your provider. Sending extracted PDF text to a network service requires explicit user authorization at execution time.

Network backends are inputs to review, not substitutes for review. For publication-sensitive work, use the captured-segment workflow below and make the final wording explicit in a reviewed JSON file.

For the optional offline NLLB draft backend:

```bash
python -m pip install -r requirements-nllb.txt
```

## Quick start

Translate one English paper into Simplified Chinese:

```bash
export OPENAI_API_KEY="..."
export OPENAI_MODEL="your-capable-translation-model"

python scripts/translate_inplace_babeldoc.py paper.pdf \
  --output translated/paper_zh.pdf \
  --backend openai \
  --glossary glossary.json \
  --allow-network-translation
```

For an unfamiliar paper, generate the terminology/acronym preflight first. This does not call a translation API:

```bash
python scripts/translate_academic_pdf.py paper.pdf \
  --output-dir translated \
  --terms-only \
  --glossary glossary.json
```

Review `paper_zh.terms.json`, resolve unfamiliar domain terms, then run the full command.

The default deliverable is the Chinese-only original-layout PDF produced by `translate_inplace_babeldoc.py`. Use `translate_academic_pdf.py --layout overlay` only as a lightweight fallback. Its `facing` and `bilingual` modes are review aids rather than the default deliverable.

## Auditable reviewed workflow

First let BabelDOC reconstruct and freeze the ordered translation units without translating them:

```bash
python scripts/translate_inplace_babeldoc.py paper.pdf \
  --output translated/layout_probe.pdf \
  --backend capture \
  --segments-output translated/paper.segments.json
```

Review every translatable segment against the full paper and glossary, then store final Chinese by segment index:

```json
{
  "0": "我们提出一种基于学习到的潜在动力学进行规划的方法。",
  "1": "循环状态空间模型（RSSM）同时包含确定性状态与随机状态。"
}
```

Rebuild the paper using only those reviewed translations:

```bash
python scripts/translate_inplace_babeldoc.py paper.pdf \
  --output translated/paper_zh.pdf \
  --backend reviewed \
  --segments-input translated/paper.segments.json \
  --reviews translated/paper.reviews.json \
  --glossary glossary.json \
  --literal-overlays literal-overlays.json \
  --manual-text-patches manual-text-patches.json
```

Formula placeholders must be preserved exactly. Compact labels that BabelDOC classifies as formulas can be translated with an exact overlay map; prefix a key with `PAGE::` to scope it:

```json
{
  "Transition model:": "状态转移模型：",
  "7::Swing Up": "起摆"
}
```

If rendered inspection finds one irreducible local collision, use a small coordinate patch after measuring the generated page. This is for isolated text-only labels, not paragraphs or whole-page repainting:

```json
[
  {
    "page": 7,
    "redact": [145.0, 298.5, 215.0, 322.3],
    "text": "PlaNet（RSSM）",
    "position": [147.2, 307.5],
    "font_size": 6.8
  }
]
```

Translate every PDF in a directory:

```bash
python scripts/translate_academic_pdf.py papers/ \
  --output-dir translated \
  --recursive \
  --backend openai \
  --strict-qc
```

Use a project glossary. Matching terms are replaced with protected placeholders before inference and restored to these exact targets afterward:

```json
{
  "world model": "世界模型",
  "model predictive control": "模型预测控制",
  "recurrent state space model": "循环状态空间模型",
  "circular in-plane magnet": "圆形面内磁体"
}
```

```bash
python scripts/translate_academic_pdf.py papers/ \
  --output-dir translated \
  --glossary glossary.json
```

After a terminology or subject-matter review, lock paragraph-level edits without changing cached model output. Keys are unique prefixes of the extracted source block:

```json
{
  "For planning, we need to evaluate thousands": "进行规划时，需要在智能体的每个时间步评估数千个动作序列。"
}
```

```bash
python scripts/translate_academic_pdf.py paper.pdf \
  --output-dir translated \
  --glossary glossary.json \
  --corrections corrections.json
```

Draft modes are available when cost, privacy, or connectivity matters more than final prose quality:

```bash
python scripts/translate_academic_pdf.py paper.pdf \
  --output-dir translated \
  --backend nllb
```

Do not present output from a draft backend as publication-quality translation without expert revision.

Run `python scripts/translate_academic_pdf.py --help` for model, device, cache, overwrite, figure-label, and QC options.

## Install as a Codex skill

Copy or symlink this directory into your Codex skills directory:

```bash
mkdir -p ~/.codex/skills
ln -s "$(pwd)" ~/.codex/skills/translate-academic-pdf
```

Then invoke it with `$translate-academic-pdf`, or ask Codex to translate academic PDFs while retaining their original figures and layout.

## Output

For each input PDF, the tool creates:

```text
translated/
├── paper_zh.pdf
├── paper_zh.qc.json
├── paper_zh.terms.json
└── .translation-cache/
```

The QC report records layout, page counts, translated block counts, fit failures, minimum text scale, rendered translation-line collisions, cache usage, reviewed-correction counts, and terminology status. The term report lists active glossary entries, acronym definitions, and exact violation excerpts.

## Quality design

The default layout adapter calls [BabelDOC](https://github.com/funstory-ai/BabelDOC), the engine behind [PDFMathTranslate-next](https://github.com/PDFMathTranslate-next/PDFMathTranslate-next). The design follows their intermediate-representation, formula-placeholder, glossary, adaptive-typesetting, and PDF-reconstruction pipeline. See [the method note](references/layout-preserving-methods.md) for primary sources and the acceptance criteria. BabelDOC is an optional AGPL-3.0 dependency and is not vendored into this repository.

See [references/translation-quality.md](references/translation-quality.md) for the resulting acceptance protocol and the specific RSSM/circle regression cases.

## Important limitations

- Image-only scans need OCR before translation.
- A capable LLM substantially improves prose but does not remove the need for domain-expert review of claims and unfamiliar terms.
- Highly graphical magazines, gradients behind text, and unusual encodings may need publisher-specific tuning.
- Figure labels are translated only when the layout engine exposes them safely or an exact reviewed label overlay is supplied. Pixel-only labels inside a raster image require image editing and are outside the default path.
- Bibliography entries are preserved by default. `--translate-references` is opt-in.
- Users are responsible for respecting the copyright and distribution terms of the source papers and model weights.

## Project structure

```text
translate-academic-pdf/
├── SKILL.md
├── agents/openai.yaml
├── .github/workflows/tests.yml
├── scripts/translate_academic_pdf.py
├── references/quality-guide.md
├── references/translation-quality.md
├── references/glossary-example.json
├── references/corrections-example.json
├── references/reviews-example.json
├── references/literal-overlays-example.json
├── references/manual-text-patches-example.json
├── assets/
├── requirements.txt
├── requirements-nllb.txt
├── requirements-test.txt
├── CITATION.cff
├── tests/
└── LICENSE
```

## Contributing

Reproducible issue reports are welcome. Include the smallest lawful test PDF, page number, command, QC report, and a screenshot of the failure. Do not upload copyrighted papers without permission.

Run the regression tests with:

```bash
python -m unittest discover -s tests -v
```

## 中文说明

这是一个“只替换英文、保留原论文版式”的学术 PDF 翻译技能。默认通过 BabelDOC 在原页面中重建中文文字层，页数、页面尺寸、分栏、图片、表格、公式和引用保持不变；论文专用术语表负责统一专业译名，PlaNet、RSSM 等可识别缩写保持原样。左右对照版仅作为审阅辅助，不再作为默认交付物。

质量优先模式先捕获 BabelDOC 实际重建出的有序段落，再由智能体或人工逐段翻译、复核并写入索引化 reviews 文件，最后回填到原版式。外部翻译服务只能提供草稿，不能替代最终审校。比如 `Recurrent State Space Model (RSSM)` 必须始终译为“循环状态空间模型（RSSM）”；`circle` 则按“图中节点、几何圆、圆形磁体”等具体语境处理，禁止全局机械替换。

## License

MIT © 2026 YongjianWang
