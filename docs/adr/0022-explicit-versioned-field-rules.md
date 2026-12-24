# 显式、固定版本的字段规则（最小首版）

Status: accepted for this bounded local implementation, 2026-10-31, per owner confirmation: caller fields remain free by default; standard rules apply only when explicitly selected.

This supersedes ADR-0017 automatic same-key inheritance for the currently implemented caller path, and narrowly amends ADR-0016 label-only descriptions for explicit references. ADR-0017's database library, derived revisions, accumulation and background authoring are not implemented by this change. Current immutable Job execution_spec remains the execution anchor.

A **Field Rule** is a built-in immutable, content-addressed instruction version selected explicitly by a caller field. It does not select field meaning by name and does not write back to configurations. There is no database migration, administration UI or automatic upgrade.

## Wire example

```json
{"fields":[{"key":"terms","label":"相关条款","type":"string","rule_ref":{"id":"text.full_content","version":"1"}}]}
```

Only top-level `string` fields support `rule_ref` in this release. Omit it for byte-for-byte legacy compilation. Unknown ids/versions, missing version, numeric versions, extra reference keys, unsupported types and nested references fail admission with 422 before ingestion or Job creation. No `latest` alias and no same-name matching.

`text.full_content@1` instructs complete preservation of the selected content, including conditions, exceptions, thresholds, units and parentheses. It is prompt guidance, not a completeness validator, verbatim slicer or accuracy guarantee. It does not supply omitted content, normalize dates/versions/groups or infer field meanings.

Precedence is narrow: field meaning/scope still comes from the label and Root Instruction; the selected rule wins only over conflicting summarization/deletion instructions. Schema/type and platform no-fabrication/null rules remain authoritative. Natural-language obedience cannot be guaranteed by compiler tests.

The full instruction is baked into field description at admission. `x-neoflow-field-rule` records id/version/content digest and the original source_description and participates in schema_hash. Internal annotations are removed from the model schema, while the instruction stays. The full schema is frozen in the existing execution_spec. Retrying a stored snapshot never resolves a live rule registry. Existing versions must not be edited: publish another explicit version. A pinned digest regression protects version 1.

Runtime execution_profile and actual prompt fingerprints from the previous architecture round remain in effect. No credentials or document text enter rule metadata. Directly authored schema annotations are provenance claims, not cryptographic attestations; this registry resolves caller references only.

## Verification and rollback

Run the project verify_extract_isolated.py plus field/compiler/schema/route tests. Compare legacy compilation and replay the previously captured 36 responses offline; these prove compatibility, not improved accuracy of the new prompt. A real paired test needs separate data-transfer authorization.

Rollback restores the backed-up source files. Drain/avoid replaying Jobs carrying the new annotation before downgrading to code that does not recognize it; do not rewrite/delete Job snapshots. No live configuration or persisted Job is modified during this local implementation.

Semantic retrieval queries and gap-field hints use source_description, not the appended rule text. Instructions consume prompt context budget, so near-budget source capacity may still change; identical page selection is not guaranteed.

## Confirmed business drafts (ADR-0028)

Owner-confirmed conservative meanings are recorded separately as inactive fixed-version drafts. They are not additions to RULES and cannot be selected at runtime; explicit-reference behavior and released text.full_content@1 remain unchanged. Business confirmation is not publication/quality approval.
