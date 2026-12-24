# MinerU task API backend

MinerU runs as its own HTTP service. NeoFlow calls that service; it does not import MinerU. Which components run inside the MinerU process is up to the operator. The base URL is deployment configuration (`MINERU_TASK_BASE_URL`), not a library pinned in this repository.

`mineru-task-api` is the only parse backend. It implements the observed
`/v1/tasks` API and `docvortex.middle` 2.0 output (service version 4.1.3), not
mineru.net's cloud v4. The retired `mineru-api` backend (mineru.net hosted API)
no longer exists: a missing `backend`, or the name `mineru-api`, in an old
Revision or frozen execution snapshot is resolved to `mineru-task-api`
(`model_version: vlm` maps to the `standard` tier).

Server configuration (credentials only in restricted runtime configuration):

```text
DEFAULT_PARSER_BACKEND=mineru-task-api
MINERU_TASK_BASE_URL=<operator-approved service base URL>
MINERU_TASK_API_KEY=<securely configured existing credential>
MINERU_TASK_TIER=standard
```

New default requests freeze the effective backend, tier, method, service identity,
and `source_policy=native_pdf_first_v4`. MinerU's `ocr_mode=auto` chooses text or
OCR but never changes the tier, so the adapter chooses the tier before submission:

| PDF pages | Submitted |
|---|---|
| Some native text; no page with under 40 text characters is at least half covered by images or drawings | `flash` + `auto`, whole document |
| A text-free page with that visual coverage | Page split: runs of those pages `standard` + `ocr`, runs of all other pages `flash` + `auto` (one task per run) |
| No page with 40 text characters | `standard` + `ocr`, whole document |

Blank and short pages stay on the Flash route. Images use `standard` + `ocr`. A
failed probe keeps `standard` + `ocr`. If MinerU classifies a Flash-route PDF as
OCR, the task stays on Flash OCR and `observed_parse_mode` records it.

The mixed-PDF route is a page split because no single task suits both kinds of page.
On a self-hosted MinerU 4.1.3 service, `standard` + `auto` lost 11 of 26
`mg/m<sup>2</sup>` superscripts on an 89-page native-text PDF, where `flash` + `auto`
and `standard` + `ocr` lost none. `flash` + `auto` on a whole 38-page PDF with 7
image-only pages skipped those pages (231 more characters than the text pages alone).
`standard` + `ocr` on the whole document took 219-254 s under load (`standard` +
`auto`: 38 s). Split by page, the 31 native pages took 2.1 s as one task (`page_ranges=1-30,34`,
`flash` + `auto`) and the 7 image-only pages 11.1 s as another (`page_ranges=31-33,35-38`,
`standard` + `ocr`). `native_pdf_first_v3` submitted `standard` + `ocr` for the whole
document.

The split cuts the requested pages into maximal runs of consecutive pages of one
kind, in physical order: image-only pages are visual, every other page is native. A
document with image-only pages 31-33 and 35-38 and native pages 1-30 and 34 becomes four
tasks, `1-30`, `31-33`, `34` and `35-38`; a scanned signature page 2 in a native
document becomes `1`, `2` and `3-N`. A page the caller's `page_ranges` skipped also
ends a run, so a run's `page_range` is always exact. The tasks are submitted together and
waited on together, each through the ordinary single-task path: its own page-scaled timeout
and all integrity checks; the merge below is in page order whatever order they finish in. If
any task fails, so does the parse: the other tasks are cancelled at the provider and awaited,
and no partial result is returned; a cancelled parse still cancels every task in flight. A split
of more than 8 runs is not attempted: the whole selection goes to one `standard` +
`ocr` task, as `native_pdf_first_v3` did, and `source_selection.split_fallback` is
`too_many_runs`. The result is one `ParseResult`:

- Pages are merged by page number; block ids are page-scoped, so they stay unique.
- The runs are in page order, so MinerU's `markdown.md` files (which have no page
  markers) concatenate in physical page order.
- Coverage is recomputed over the union: the page inventory is complete when the
  union is every page of the PDF and every page is `parsed`; uninterpreted image
  pages and page states are merged.
- Engine fields that each task reports once (`submitted_tier`, `submitted_method`,
  `effective_tier`, `observed_parse_mode`, `provider_task_id`, `provider_file_id`,
  `provider_parser_version`) are joined with `+`, repeated values once, in task order,
  for example `flash+standard` and `auto+ocr`; counters and durations are summed.
  `engine["segments"]` lists every task's role (`native` or `visual`), page ranges,
  tier, method, task ids and durations, and exists only for split results.

```json
{"backend":"mineru-task-api","tier":"standard","method":"auto","source_policy":"native_pdf_first_v4"}
```

Explicit tiers and `txt` or `ocr` choices skip this selection. The console's
high-precision mode (`model_version=vlm`) is an explicit `standard` tier; the task API has no
`vlm` parameter and never receives one. Frozen snapshots
keep their original behavior for replay, including `native_pdf_first_v1`,
`native_pdf_first_v2`, `native_pdf_first_v3`, and Standard/auto snapshots without a
policy.

Native DOC/DOCX use the provider's Flash path, including when Standard was
requested. The adapter records requested, submitted, and effective tiers and
methods, then checks them against provider metadata.

The fixed CA scan was automatically classified as OCR under Flash/auto but
contained an incorrect trial phase. A Standard parse recovered III. Automatic
OCR detection and OCR quality are evaluated separately. The existing tier
setting controls quality, while `ocr_mode=auto` delegates detection to MinerU.
See the [tier reference](https://opendatalab.github.io/MinerU/usage/tiers/) and
[Tasks API](https://opendatalab.github.io/MinerU/usage/tasks/).

The task deadline grows with the document. `timeout_seconds` in the frozen parse
params (300 by default) is a floor. For a PDF the adapter raises it to
`pages * MINERU_PARSE_SECONDS_PER_PAGE` (default 5), up to
`MINERU_PARSE_TIMEOUT_MAX_SECONDS` (default 900); it counts the requested pages when
`page_ranges` is set, and keeps the floor for Office files and unreadable PDFs. An
explicit timeout above the cap is not shortened. The value is computed when the parse
runs and is never written back, so frozen snapshots do not change and older ones get
the same limit. An Extract job's own deadline still cancels the task when less time
is left.

One parse invocation owns one remote task. A source-hash cache hit may omit
`upload`; the client then polls the returned task. A disconnected upload first
queries that same task. Ambiguous creation is not automatically resubmitted.
Timeout/cancellation attempts a bounded cancellation of the owned task; external
cancellation is re-raised. Retries cannot promise exactly-once provider execution.

ZIP extraction is bounded and rejects traversal, symlinks and duplicate members.
Artifacts must contain one `middle_json.json` and one `markdown.md`. Observed
fractional boxes are converted using PDF-point dimensions to CSS pixels at
96 px/in; absent dimensions retain normalized-1000 coordinates. Unsupported box
forms fail rather than being guessed. Physical selected-page indices must match
the requested pages; rebased indices are not silently relabeled.

Normalizer v9 marks text as native only when the adapter confirms a PDF input
submitted as Flash/auto or Flash/txt and the provider reports txt. Other txt content has
unknown provenance and null confidence. OCR content carries `ocr` and null
confidence. Available unknown-provenance text remains eligible for extraction
context. Empty pages require separate coverage evidence.
The normalizer supports the title, index, nested inline text,
table-body HTML and nested captions observed in the completed 42-page benchmark
artifact. Inline runs retain provider spaces; HTML bodies are kept unchanged.
For observed native DOCX output, nested `index` and `paragraph_title` entries
are kept in order, and inline `hyperlink` labels are retained as text without
following their targets.
Image bodies become explicit unknown-source placeholders; every archive-local
asset reference is retained in engine metadata. These assets are not persisted
as displayable files and this does not provide image understanding. Original
heading levels are retained as metadata.
Block types are stored exactly as the provider sends them (for example
`doc_title`, `paragraph_title`, `image`, `chart`, `equation`, `page_number`,
`aside_text`); there is no internal type vocabulary and no type whitelist. The
downstream modules only use a few semantic groups defined in
`services/parse_result.py` (title, visual, footer/decoration); a type that is
not listed there is treated as body text. A block type or child structure the
normalizer does not recognise is kept under its own name with the provider's
text, a warning names it, and the page is marked unknown/incomplete so it cannot
certify absent-field evidence. Structural corruption (bad boxes, unsafe asset
paths, duplicate page or block indices, non-array content) still fails the parse.
Page inventory completeness is separate from interpreted content coverage: a
page with any unresolved image placeholder remains unknown/incomplete even if
it also contains a textual header, so it cannot certify absent-field evidence.
Page footnotes remain ordinary source text (not disposable footers); printed
page numbers stay `page_number` blocks and, like `footer` and `aside_text`, are
treated as footers downstream. Table/image footnotes retain their text.
An equation supplied only as an image becomes an explicit unknown-source
formula placeholder, never invented LaTeX or interpreted math.
Observed `equation_inline` nodes preserve their LaTeX, ordering and provider
spacing. Source rendering converts known simple unit and threshold expressions,
while preserving formulas containing unsupported commands or compound scripts.
HTML superscripts and subscripts retain their expression boundaries.

Native DOC/DOCX may omit layout geometry. Those blocks retain empty bounding
boxes, logical references, and an unavailable coordinate-space marker. Invalid
coordinates still fail validation. PDF and image blocks require geometry.

MinerU 4.1.3 converts image input to a PDF representation before analysis.
For content-identified images, the adapter accepts that PDF export suffix and
records `source_physical_format`, `provider_file_suffix`, and
`provider_format_conversion=image_to_pdf`. Source hashes continue to identify
the uploaded image. Tier, mode, page inventory, and provenance checks still
apply. The observed PNG response follows this conversion path.
[MinerU 4.1.3 input preparation](https://github.com/opendatalab/MinerU/blob/mineru-4.1.3-released/mineru/parser/mineru_parser.py)

Offline verification:

```sh
python -m pytest -q tests/services/test_mineru_task.py tests/services/test_parser_adapter.py tests/services/test_mineru_task_passthrough.py tests/services/test_parse_service.py
python -m pytest -q tests
python -B scripts/verify_extract_isolated.py --evidence /tmp/neoflow-task-api-unique
npm --prefix web test
npm --prefix web run build
```

The fixtures are derived from real **synthetic** service artifacts. Offline
HTTP tests prove integration behavior, not clinical extraction accuracy. A new
recipient needs document-specific disclosure authorization before clinical
benchmark PDFs are submitted. No old gold/scorer is changed by this backend.

Rollback: select the original backend/default and original application image;
there is no database migration. Retain new task records as audit evidence.
