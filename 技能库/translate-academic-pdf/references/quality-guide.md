# Quality guide

Read this file when a PDF is scanned, QC fails, or the page design is more complex than a conventional white-background paper.

## Input routing

- **Text-based PDF:** proceed directly when ordinary body text can be extracted from most pages.
- **Scanned or image-only PDF:** create a searchable OCR copy first, then translate that copy. Keep the scan as the visual source and spot-check OCR before translation.
- **Password-protected PDF:** stop and ask the user for an accessible copy or password. Do not bypass access controls.
- **Colored magazine-style layout:** test two representative pages before running a batch. Background sampling may not reconstruct gradients or photographs behind prose.

## What the QC report means

- For the default BabelDOC in-place output, the page count and every page media box must match the source. Facing mode intentionally has twice as many pages and bilingual mode uses A3 landscape, but both are review aids rather than the primary deliverable.
- `fit_failures` should be zero. A nonzero value means the fallback font path was used and needs visual inspection.
- In overlay mode, `outside_change_ratio` measures rendered pixels changed outside translated text rectangles. Small antialiasing differences can occur; a large value requires page-level inspection.
- In BabelDOC in-place output, search extracted text for unresolved formula/style/term placeholders and ordinary untranslated English paragraphs. Either condition fails the deliverable.
- In facing and bilingual review modes, `source_pages_embedded_as_vector_content` must be true and `translation_line_overlap_count` must be zero.
- `image_objects_source` and `image_objects_output` are diagnostic only. PDF cleanup, masks, duplicated resources, and Form XObjects make raw object counts unreliable.
- `translated_characters` must be nonzero. For Chinese output, `target_script_characters` should also be nonzero.

## Acceptance checklist

1. Open the first page and verify the title, author names, abstract, and publisher header do not overlap.
2. Open at least one page containing photographs, plots, and vector diagrams.
3. Confirm tables, equations, citations, variable names, units, URLs, and email addresses remain legible.
4. Confirm translated text is selectable and searchable.
5. Render a contact sheet covering every output page; inspect patched, formula-heavy, figure-heavy, and dense pages again at readable resolution.
6. For `--backend reviewed`, confirm every formula placeholder in a source segment occurs exactly once in its reviewed target.
7. Compare every publisher/layout family in a batch, not merely one convenient paper.
8. Preserve the original PDFs, captured segments, reviews, and translation cache until review is complete.

## Common remediations

- **A figure disappears:** use the BabelDOC path with graphic-element processing enabled and broad PDF redaction disabled. Inspect the same page in the source and translated render.
- **A title absorbs a DOI or section label:** use semantic line grouping; do not translate URL-only groups.
- **Text becomes extremely small or collides:** inspect BabelDOC paragraph grouping and adaptive typesetting. Use the facing-page layout only as a diagnostic aid; do not substitute it for an explicitly requested original-layout PDF.
- **A short graph legend still collides:** prefer a page-scoped `--literal-overlays` entry. If the engine has already fragmented the label, use one small `--manual-text-patches` rectangle that covers only the label text, then inspect the patched page at readable resolution.
- **Diagram labels cover graphics:** rerun without `--translate-figure-labels`.
- **Terminology is inconsistent:** provide a glossary JSON and rerun; cached model outputs remain reusable because glossary-aware cache keys are distinct.
- **A paragraph remains awkward after terminology is fixed:** add a reviewed `--corrections` override keyed by a unique source prefix, then rerun the audit without retranslating cached segments.
