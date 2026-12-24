# NeoFlow Document Processing

NeoFlow turns source documents into structured extraction records via reusable Configurations. The domain model keeps document processing generic while allowing project-specific Configurations and policies to vary behind stable Interfaces.

## Tenancy and projects

**Tenant**:
The ownership and data-isolation boundary for one organization using NeoFlow. The operator creates it when provisioning users. NeoFlow isolates by `tenant_id` and does not onboard, register, or manage organizations itself. A Tenant owns one or more Projects.
_Avoid_: account, customer workspace, department (internal org units are not Tenants)

NeoFlow does not expose department selection or tenant switching to capability callers; `tenant_id` remains an internal isolation key.

**Integrating Application**:
An application that consumes NeoFlow capabilities on behalf of one Tenant. NeoFlow does not manage its registration or credentials.
_Avoid_: client, API consumer, customer

**Project**:
A workspace within one Tenant that owns Configurations, Processing Jobs, and Extraction Results.
_Avoid_: application, global workspace

## Documents and extraction

**Document**:
One source material as seen by Parsing and Extraction: a single uploaded file, or the assembly of one multi-file submission (ADR-0012). One Document is the sole source of one Extraction; Composite Extraction across Documents is not part of the NeoFlow 2.0 contract.
_Avoid_: upload, file record, per-file fragment

**Document Kind**:
The stable semantic kind of a source document used to select an extraction policy. It is chosen by the operator, not inferred from sample content. It is not a database table name or an external output name.
_Avoid_: raw `document_type` string, result table, AI-predicted type

**Physical Format**:
The detected file format of an upload — PDF, image, office — determined from file content at Document Ingestion, never from the declared extension. It gates acceptance and mergeability; it never becomes the Document Kind, which the operator chooses.
_Avoid_: document_type, MIME declaration, Document Kind

**Document Ingestion**:
The act of accepting source documents into a Project. Extraction is initiated separately; ingestion no longer implies a Processing Job.
_Avoid_: upload flow

**Document Assembly**:
The merge of all files of one multi-file submission into a single Document at Document Ingestion, in submission order; images and PDFs merge, office documents do not (ADR-0012).
_Avoid_: composite extraction, batch merge, stitching task

**Root Instruction**:
The scene-level extraction instruction of an Extract Configuration — the per-configuration whole-task guidance (what the material is, how to treat unsupported fields and enums). It is authored on the Configuration as `root_instruction`, the single write source; the schema's root description is baked from it when a Revision is published, and it steers override runs exactly as it steers the Configuration's own field set. It is extraction instruction, never caller input and never UI metadata (ADR-0015).
_Avoid_: system prompt, scene constant, root description authored directly

**Extraction**:
The derivation of structured values from one source document under a Field Schema and Extraction Target — authored on a Configuration, or a caller declaration admitted under a Configuration's per-call override switch (ADR-0013, ADR-0015).
_Avoid_: OCR result, LLM response

**Extraction Result**:
The structured values produced for one Document by Extraction, in the shape selected by the Extraction Target: one object or an array of objects. NeoFlow 2.0 does not define business-level sample semantics in this contract.
_Avoid_: raw JSON, business table row, per-page sample

**Parse Result**:
The page- and block-structured markdown produced for one Document by Parsing, and the sole input to one Extract Job. It is stored as a Job-owned `sample_key=parse` Result for audit and retry; a new Configuration or Extract Job does not reuse another Job's ParseResult.
_Avoid_: OCR text, raw text

**Document Page Index**:
A Job-local derived page-level retrieval artifact that maps an Extract Job's questions to candidate physical pages. It helps route work to Parse pages, but it is not a Parse Result, field value, or authoritative extraction evidence.
_Avoid_: canonical ParseResult, Extraction Result, business answer

**Platform Invocation**:
The opaque parent invocation reference saved on each processing Job at admission time (`platform_invocation_id`). A worker may use it as a model-attribution handle when a private gateway is configured. Retries restore it from the database rather than from request context. It is not a tenant, credential, or caller identity, and job status queries never overwrite it. Community's public ingress clears gateway headers, so this reference stays empty unless the operator wires a gateway on the private network.
_Avoid_: invocation context, caller identity, model key

**Parse Mode**:
The parsing pipeline a Parse job runs — fast (`pipeline`) or high-precision (`vlm`). It is never inferred from document content; it may be supplied by the caller or defaulted by tenant policy.
_Avoid_: tier, model version, OCR mode

**Extraction Target**:
The result unit of one Extraction run — the whole document (`per_doc`) or each page (`per_page`); `per_table_row` is reserved by the contract but not yet delivered (executions reject it explicitly). It selects the outer shape of the Extraction Result, never the schema of one instance. Chosen in the Configuration, never inferred from content.
_Avoid_: granularity, chunking strategy, field scope

**Extraction Strategy**:
The profile an Extract run executes, with three selectable interface names: **Normal** (`full_document`), **Agentic** (`source_page_routed`) and **Agentic Plus** (`agentic_source_page_routed`). All three run one pipeline. How much of the source reaches the model is decided by the system per run, not by the strategy: the whole document when it fits the source budget B, otherwise the pages chosen by the page agent (ADR-0036), or pages kept in relevance order until B is spent when that agent cannot choose. Normal is a fixed workflow without search tools, and its thinking follows `EXTRACT_THINKING`. Agentic has a per-document budget (ADR-0045, `EXTRACT_AGENTIC_BUDGET_ENABLED` on by default): its first pass can use the document tools even on a whole source, up to 3 tool turns, 8 model calls and 200,000 input+output tokens per-document attempt, and its thinking is frozen as disabled by default (`EXTRACT_AGENTIC_THINKING`). The budget stops only the tool loop. A caller catalog only adds the `lookup` tool (ADR-0043); it does not change the mode's limits or thinking. Agentic Plus stays on its ADR-0040 path (including the ADR-0043 catalog lookup): it thinks, and gets the ADR-0038 search tools only when the source does not fit one call. `EXTRACT_AGENT_TOOLS`, on by default, gates the tools, and the thinking level is frozen at admission. Each run uses a Job-owned ParseResult. These names leave API identifiers and the Normal default unchanged. A strategy changes orchestration, not the Field Schema, Extraction Target, or Parse Mode, and is frozen with the Revision or Job snapshot. The retired `page_routed` name is not supported.
_Avoid_: Parse Mode, Extraction Target, Configuration Type

## Configurations and fields

**Configuration**:
A project-owned, reusable definition of one document-processing operation. Its Configuration Type selects the allowed parameters, including the relevant schema and Extraction Target; an Extract Configuration additionally carries the Root Instruction and the per-call override switch (ADR-0015).
_Avoid_: Template, department-specific application

**Configuration Type**:
The operation family defined by a Configuration, such as Extract, Classify, Split, Review, or Composite Extraction. Each type has its own parameter contract while sharing ownership and revision rules. Parse is a parameterized capability rather than a Configuration Type (ADR-0007); historical parse configurations remain readable.
_Avoid_: application type, route type

**Classify**:
The Job that assigns a whole Document to one category of a list (`categories: [{name, description}]`), given in the request or by a published template. It reads a complete Parse Result from the first page and reports the category, a self-reported confidence (high, medium, low), a reason and the pages it relied on (ADR-0047).
_Avoid_: Document Kind (chosen by the operator, not inferred), routing

**Split**:
The Job that cuts one Document holding several materials into page segments, each assigned to a category; adjacent materials of the same category stay separate segments. The model answers page by page and the program joins pages into segments. A segment of a PDF can be saved as a new Document, which is then parsed or extracted by a separate request (ADR-0047).
_Avoid_: parse paging, chunking, automatic pipeline

**Review**:
The Job that checks 1–10 Documents against a list of Checks, given in the request or by a published template, and reports for each Check a status (pass, fail, not_found, not_applicable, undetermined), quoted evidence, and the issues found. A scene such as contract review or three-way match is only a list of Checks; nothing in the code knows about scenes. Each file is its own Document, never assembled.
_Avoid_: human review of an Extraction, approval flow, Composite Extraction

**Check (审核点)**:
One requirement in a Review's list: a unique name, an optional requirement text (the name is the requirement when empty) and a severity (high, medium, low).
_Avoid_: rule engine rule, field, validation

**Review decision (人工结论)**:
A person's verdict (pass, fail, not_applicable, with an optional note) on one Check of a finished Review Job. It is stored beside the Result and never rewrites it.
_Avoid_: approval, correction of the Result

**Compare (比对)**:
The Job that takes exactly two Documents, before and after, and reports what changed between them: changed, added, removed and moved text with both sides' page positions, and punctuation-only differences listed separately. A program computes it word by word; no model is called and there are no rules or templates (ADR-0051).
_Avoid_: Review (judges Documents against Checks), diff of Parse Results, revision history of a Configuration

**Configuration Revision**:
An immutable historical form of a Configuration. A template-based Processing Job runs exactly one Configuration Revision; a parameterized capability records an execution spec instead (ADR-0007); a per-call override Job hangs off a Configuration but records only an execution spec, pinning no Revision (ADR-0015).
_Avoid_: mutable configuration snapshot, current template

**Configuration Drafting**:
The interactive flow that proposes a draft extraction schema from a sample Document's Parse Result, for an operator to confirm before the Configuration is created. The Document Kind and Tenant are chosen by the operator up front; drafting never invents example values — few-shot examples live in field descriptions and are edited by the operator (ADR-0003).
_Avoid_: AI wizard, auto template, SDK session

**Processing Job**:
An execution request that applies one immutable execution definition — a Configuration Revision for published runs, or a recorded execution snapshot/spec for parameterized capabilities, draft runs, and per-call override runs (the latter anchored to its Configuration by audit reference only, ADR-0015) — to a defined set of input Documents.
_Avoid_: background task, batch record

**Field Schema**:
The schema of one instance extracted by an Extract run. In NeoFlow 2.0 it is a JSON Schema subset; each field's `description` is the natural-language guidance that steers the extractor and the home for few-shot examples, and the schema's root description is the publish-time derivative of the Configuration's Root Instruction. It lives on an Extract Configuration's definition or is compiled from a Per-call Field Set at admission (ADR-0015).
_Avoid_: dynamic database column, ad hoc field mapping

**Per-call Field Set**:
The field declaration a capability caller submits with one direct Extract request, in the caller wire format (`fields` of key/label/type with type-specific `options`/`format`/`itemFields`). It is admitted only against a published Configuration whose override switch is on, replaces that Configuration's own field set for the run only, and is compiled together with the Configuration's Root Instruction into a Field Schema frozen as the Job's execution spec. It never becomes a Configuration Revision, and a declaration that proves stable may be promoted to one later (ADR-0015).
_Avoid_: field override (it is replacement, not patching), dynamic template, ad hoc schema

**Field Value**:
A value for one schema field in an Extraction Result.
_Avoid_: untyped dictionary entry

**Extraction Evidence**:
A page or extraction-attempt reference stored beside an Extraction Result to explain a Field Value. It is operational metadata and never part of schema-shaped values.
_Avoid_: value wrapper, schema property

## Composite processing

**Composite Extraction**:
A future, explicitly scoped operation for combining multiple source documents. It is not part of the NeoFlow 2.0 document-processing contract.
_Avoid_: generic merge mode, paired batch, sample alignment

**Logical Sample**:
A deferred business concept. NeoFlow 2.0 does not use it as a Result, review, or routing contract; a future business context must define it separately before implementation.
_Avoid_: per-page sample, implicit sample key

**Provenance**:
The source document, page, or extraction attempt that explains where a Field Value came from. Field-level provenance attaches beside the result, never inside its schema-shaped values.
_Avoid_: debug metadata

## Editions and releases

**Edition**:
The product tier NeoFlow is published as — one of NeoFlow Community (社区版, `community`), NeoFlow Pro (专业版, `pro`) or NeoFlow Internal (内部版, `internal`). An edition is a fixed pairing of build source and Release Flavor: Internal is trunk built `FLAVOR=enterprise`, Community is an exported trunk tag built `FLAVOR=open`, Pro is the Community images plus the separate `neoflow-pro` service. Edition membership is decided by which repository a capability lives in, never by a license key, feature flag, or code path inside the product (ADR-0019). In Chinese, editions are 版 and flavors are 档.
_Avoid_: enterprise edition, 企业版, commercial version ("enterprise" names a Release Flavor value, never a tier)

**Release Flavor**:
The build-time dependency axis of ADR-0014: `enterprise` can install an optional company model SDK; `open` installs no company SDK and calls any OpenAI-compatible endpoint directly. Selected by `ARG FLAVOR` with the `NEOFLOW_FLAVOR` override, and unchanged by ADR-0019's edition axis — a flavor decides which model-access code paths are live, never a product tier or feature ownership. Community exports use `open`.
_Avoid_: edition, tier, 版 (flavors are 档; Edition is the other axis)

**Identity Owner**:
The party upstream of core that creates and manages users. Core never owns identity, but something always does. In this community tree the identity owner is the operator using `scripts/create_user.py`. That CLI writes `auth.users` through the GoTrue Admin API and writes `profiles` role, tenant, and display name. Core reads those rows and does not onboard organizations itself.
_Avoid_: identity provider (an SSO source), user-management module inside core, AI middle platform as a synonym (that is Internal's owner, one instance of the role)
