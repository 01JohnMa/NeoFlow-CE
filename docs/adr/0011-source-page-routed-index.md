# Route source pages before Job-owned Parse

**Status: accepted — partially superseded by [ADR-0016](0016-extract-auto-tier-evidence-first-contract.md), then partially amended by ADR-0018** (ADR-0016 replaced the three-strategy menu, interface names, step-8 degrade path, and full-document-default caveat with the automatic routing tier; ADR-0018 redefined tiers as configuration profiles over one pipeline, reinstating the Agentic naming in redefined form and dropping the structural candidate path; the hybrid index itself remains the only router, unchanged)

## Interface names

All three extraction strategies remain selectable:

| Interface name | API identifier | Execution |
|---|---|---|
| Normal | `full_document` | Parse the complete source, then extract. |
| Agentic | `source_page_routed` | Retrieve source pages, parse the selected pages, then extract. |
| Agentic Plus | `agentic_source_page_routed` | Use at most one follow-up search and Parse region, then extract. |

These are display names only. API identifiers, execution algorithms, and the `full_document` default remain unchanged. Agentic names the fixed source-page routing strategy; Agentic Plus names the tool-driven routing strategy.

## Decision

NeoFlow's `source_page_routed` extraction strategy starts from the uploaded source file, classifies each physical PDF page by usable text-layer availability, and builds a Job-local retrieval index before creating a ParseResult owned by the current Extract Job. The index may contain heading, section, table, or paragraph chunks, with a page chunk as the fallback. Born-digital chunks use native page text for a text embedding. Scanned or unusable-text pages are rendered as images for a cross-modal image embedding. A field name and description query the matching chunk modality; the top two chunks per field are unioned, de-duplicated, and mapped back to physical pages. There is no full-document fallback when no page is retrieved.

The router is generic. Its core understands physical page identity, page modality, text/image index records, field queries, candidate ranking, page-range construction, and bounded Parse/Extract execution. Document-specific structure is optional metadata supplied by a strategy profile: a profile may identify a summary region, directory anchors, section ranges, table expectations, or validation rules, but the core does not contain clinical-protocol field names or chapter numbers.

The selected page ranges are sent to one bounded Parse request within the current Extract Job. Agentic Plus may make one additional search and Parse region, within the same Job budget. The resulting partial Parse artifact is stored as `sample_key=parse` with the current Extract Job's `job_id` and records the source-document hash, requested physical pages, modality/index profile, Parse profile, and coverage. It is retained for audit and retry, but is never silently reused by another Configuration as input. `full_document` follows the same Job-owned binding while parsing the full source.

## Execution contract

1. Read the uploaded source and compute an immutable source hash.
2. Inspect every physical page. Use native text when it is present and usable; otherwise render that page as an image. A mixed document may contain both modalities.
3. Create a Job-local retrieval index keyed in memory by source hash, chunk/page identity, physical page, modality, actual input hash, embedding model/profile, and renderer/text-extractor version. Persistent vector-cache reuse is deferred until the source-first measurements justify it; it must not change ParseResult ownership.
4. Build one query from each field path, field name, and description. Retrieve at most two chunks per field using lexical/heading/table signals fused with embedding similarity. Union and de-duplicate the mapped physical page numbers. Structural candidates may outrank dense hits; page chunks remain the fallback when no finer structure is available.
5. If the union is empty, the Extract Job fails explicitly with `source_page_no_candidates`. Do not infer absence and do not silently run a full Parse fallback. (Revision 2026-09: the original wording said "leave fields unresolved"; emitting an unresolved result would require relaxing required-field validation and a new result contract, so the shipped behavior is a visible explicit failure instead.)
6. Submit one `page_ranges` Parse request for the union. Bind the resulting partial artifact to this Extract Job, then run the existing schema/evidence extraction logic over the parsed pages.
7. Record candidate pages, parsed pages, partial ParseResult identity, embedding requests, Parse requests, Extract requests, unresolved fields, and terminal outcome for comparison with `full_document`.
8. Agentic Plus degrades to the deterministic initial retrieval selection when the agent run itself fails for a degradable reason (agent runtime failure, an agent that never parses, or the optional LlamaIndex dependency being absent), including after its one gated transport retry. The degraded run still performs one bounded partial Parse owned by the current Job — it is never a full-document fallback — and records `degraded` plus `degrade_reason` in the route trace and engine metadata. Deadline exhaustion and the search/parse/page/turn budget guards remain hard failures.

The source-page implementation may add conservative lexical candidates from chunk headings, numbered sections, directory-like lines, and table cues already present in the page text. These candidates are fused with the embedding top-two baseline and are recorded as `structural`, `lexical`, `embedding`, `parent`, or `neighbor` sources. List/table/product-like field descriptions may add immediate neighbor pages; this is a generic description-driven heuristic, not a clinical-protocol field-name rule. Chunks only control retrieval; Parse and evidence still use physical page numbers.

The Extract validation seam performs the same generic checks for the canonical 40-field template used by the training package: empty values are unresolved, enum/date/number values remain schema-checked, numbered lists are checked for structural gaps, product rows require a name and valid nested enums, and evidence pages must belong to the Job input. No field-specific rule is added for `trial_phase`, NMPA, or the Apple case.

## Consequences

- Born-digital documents avoid full MinerU Parse before routing; source-page text extraction and embedding become the index cost.
- Scanned documents pay for page rendering and image embedding only for the source-page index; MinerU still provides the structured Parse for selected pages.
- Image retrieval locates candidate pages but does not prove exact field values or document absence. Evidence and final Schema validation remain the authority.
- The formal source-page path uses top-two retrieval without full fallback so that page recall and false negatives remain visible.
- The source-page path is independent from the retired complete-Parse `page_routed` experiment and from the separate Agentic Plus (`agentic_source_page_routed`) strategy; those names are not interchangeable.

## Out of scope for the first formal version

- Full-document fallback, automatic VLM upgrades, or silent reparse.
- Treating a Document-level latest ParseResult as an Extract input.
- Hard-coded clinical protocol field names in the generic router.
- A new public Page Index Job or Configuration Type.
- LLM vision extraction of the entire document in one request.
- Making `source_page_routed` the global default; `full_document` remains the default while paired quality and cost measurements are collected.
