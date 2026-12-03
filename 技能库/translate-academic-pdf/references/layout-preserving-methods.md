# Layout-preserving translation methods

Read this reference when the requested PDF should look like the source except
that translatable prose is Chinese.

## Chosen architecture

Use a layout engine and a translation engine as separate components:

1. Parse characters, lines, paragraphs, figures, tables, formulas, styles,
   bounding boxes, and PDF graphics state into an intermediate representation.
2. Reconstruct reading order and paragraphs across lines and columns.
3. Replace formulas, immutable identifiers, citations, URLs, and rich-text spans
   with exact placeholders.
4. Translate semantic paragraphs with document/section context and an active
   paper-specific glossary.
5. Restore placeholders and reject missing, duplicated, or mutated tokens.
6. Adaptively fit each translation into its original region, preserving heading
   hierarchy and using real CJK fonts.
7. Rebuild a Chinese-only PDF with the original page dimensions and graphics.
8. Render representative pages and reject untranslated prose, collisions,
   missing figures, formula changes, or terminology drift.

This is the architecture implemented by the optional
`scripts/translate_inplace_babeldoc.py` adapter. The legacy PyMuPDF overlay is a
fallback, not the quality default.

## Evidence used

- [PDFMathTranslate's EMNLP 2025 system paper](https://aclanthology.org/2025.emnlp-demos.71/)
  describes the layout-detection → translation-middleware → re-rendering
  pipeline and the separation of layout and translation flows.
- [PDFMathTranslate-next](https://github.com/PDFMathTranslate-next/PDFMathTranslate-next)
  uses BabelDOC as its backend and is the official reference integration. It
  combines PDFMiner/PyMuPDF, DocLayout-YOLO, multilingual fonts, and separate
  translation providers.
- [BabelDOC](https://github.com/funstory-ai/BabelDOC) exposes the reusable layout
  library used here. Its pipeline includes an intermediate representation,
  paragraph reconstruction, formula/rich-text placeholders, glossary-aware
  document translation, adaptive typesetting, font mapping, and PDF creation.
- [BabelDOC's ACL 2026 paper](https://aclanthology.org/2026.acl-demo.25/)
  explains why the bidirectional intermediate representation is needed for
  cross-column context, terminology control, formula safety, and closed-loop
  reconstruction.
- The public
  [security-paper-translate skill](https://github.com/Telecaster2147/security-paper-translate)
  independently reaches the same practical conclusion: use local `pdf2zh` as
  the layout engine, keep translation ownership separate, use real CJK font
  weights, and validate rendered pages.

## Release criteria

- Output page count and every page media box match the source.
- Every source figure/table region remains visible and in the same position.
- Formulas, variables, citations, author names, URLs, and model acronyms remain
  unchanged unless the user explicitly requests otherwise.
- No BabelDOC or translator placeholder remains in extracted output text.
- No ordinary English paragraph remains outside references, code, or approved
  figure labels.
- Every active source glossary term maps to its single canonical target; banned
  variants are absent.
- Rendered title, method, formula, figure, and final pages pass visual review.

Do not infer release readiness from image-object counts alone: PDF Form XObjects,
masks, and resource deduplication make those counts unreliable.
