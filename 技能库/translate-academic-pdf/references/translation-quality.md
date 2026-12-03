# Academic translation quality protocol

Use this protocol for every final-quality translation. Layout preservation and translation quality are separate acceptance gates; passing one does not imply passing the other.

## What established projects do

The design was reviewed against active open-source implementations on 2026-09-03:

- [PDFMathTranslate](https://github.com/PDFMathTranslate/PDFMathTranslate) preserves scientific-document layout, protects formula placeholders, supports several translation services, and offers an LLM-oriented precise mode.
- [BabelDOC](https://github.com/funstory-ai/BabelDOC) uses document and section-title context, formula and rich-text placeholders, CSV glossaries, per-segment active-term injection, automatic term extraction, translation tracking, and LLM translation. These are the strongest directly reusable quality patterns.
- [wshuyi/translate-pdf-skill](https://github.com/wshuyi/translate-pdf-skill) demonstrates a compact agent-skill workflow for in-place PDF translation, but its redaction approach is unsafe for PDFs whose text and figures share a Form XObject.
- [chrislee121/pdf-translate-skill](https://github.com/chrislee121/pdf-translate-skill) uses a Markdown-first, multi-pass editorial workflow. Its useful lesson is that a fluent final translation needs review and rewriting, not a single literal pass; prompt-only terminology rules are still weaker than deterministic term locking.

Repository popularity is not evidence that every translation is correct. Adopt implementation mechanisms, then verify them with paper-specific regression cases.

## Required pipeline

1. **Read context first.** Extract the paper title, abstract, section headings, captions, and every `long form (ACRONYM)` definition before translating isolated paragraphs.
2. **Build a canonical glossary.** Prefer standard Chinese terms used by the relevant research community. Add source spelling, whitespace, hyphen, and plural variants to one canonical target.
3. **Lock, do not merely suggest.** Replace protected terminology, citations, URLs, emails, and acronyms with opaque placeholders before model inference. Restore canonical targets deterministically afterward.
4. **Translate, then review.** Use a capable LLM backend for final output. The first pass translates meaning; the second pass compares the draft against the source and repairs mistranslation, omission, added claims, broken logic, and unnatural Chinese. Preserve claims, negation, modality, variables, units, and citations in both passes.
5. **Keep bibliography entries verbatim.** Author names, paper titles, venues, years, and identifiers are source records, not prose to paraphrase. Translate the `References` heading only unless explicitly requested otherwise.
6. **Run two audits.** The visual audit checks pages, figures, geometry, overflow, and unexpected pixel changes. The terminology audit checks required targets, corrupted placeholders, acronyms, and known forbidden translations.
7. **Inspect representative pages.** Review the title/abstract, the first occurrence of every core acronym, one dense methods page, one figure-heavy page, and every terminology violation. A `REVIEW` report is not releasable output.

## What to translate

Translate every natural-language element that contributes to reading the paper:

- title, abstract, keywords, section and subsection headings;
- body paragraphs, contribution bullets, notes, acknowledgements, and footnotes;
- figure and table captions;
- natural-language table headers and cells;
- algorithm titles, input/output descriptions, and natural-language comments;
- editable natural-language labels, legends, and annotations inside figures when
  they can be replaced without damaging the graphic.

Preserve rather than translate:

- author names, citation keys, bibliography records, DOI, URLs, and email addresses;
- equations, variables, mathematical operators, units, tensor shapes, and numeric data;
- source code, function/class names, command lines, and file paths;
- recognizable model, method, benchmark, and dataset names or acronyms such as
  `PlaNet`, `RSSM`, `MPC`, `CEM`, `POMDP`, `RNN`, `SSM`, and `VAE`.

Affiliations may be translated only when the surrounding publisher layout can
retain them cleanly; names and institutional brands remain unchanged. When an
in-figure label is rasterized or inseparable from artwork, preserve the graphic
and record the label for manual review instead of painting over the figure.

“Layout unchanged” means that page count, media boxes, columns, paragraph
regions, figures, tables, formulas, and their anchors remain fixed. Chinese
glyphs necessarily differ from English glyphs, so line breaks and font size may
adjust locally inside the original paragraph region; they must not invade an
adjacent heading, column, formula, table, caption, or figure.

## Chinese terminology policy

- `Recurrent State Space Model` and `recurrent state-space model` → `循环状态空间模型`
- `state-space model` → `状态空间模型`
- `latent dynamics model` → `潜在动力学模型`
- `Circles represent stochastic variables and squares deterministic variables.` → `圆形节点表示随机变量，方形节点表示确定性变量。`
- `circular in-plane magnet` → `圆形面内磁体`

Do not use a generic replacement for `circle` or `circular`: a diagram node, geometric circle, circular magnet, circular buffer, and circular dependency require different Chinese expressions.

The following output is a hard failure when the source concept is RSSM: `复制国家空间模型`, `复制状态空间模型`, `复发状态空间模型`, or `可循环状态空间模型`.

## Backend policy

Use `--backend openai` with a capable OpenAI-compatible LLM for final-quality work. Bing, Google, and offline NLLB are explicitly draft/fallback paths; do not present their unreviewed output as publication quality. Regardless of backend, the deterministic glossary, reviewed corrections, and audits remain enabled.
