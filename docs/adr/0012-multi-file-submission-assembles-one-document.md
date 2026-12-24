# Multi-file submissions assemble into one Document at ingestion

**Status: accepted**

A submission may carry several files for one source material (photographed pages, a split PDF), and an Extraction's source must cover all of them — while MinerU parses each file independently and never merges. We therefore assemble at Document Ingestion: the files of one submission are verified per file and merged into a single Document before any Job exists, in submission order — images become PDF pages, PDFs concatenate. ADR-0007's invariant (one Job parses exactly one Document) is preserved, and Composite Extraction across Documents stays out of the NeoFlow 2.0 contract: extraction draws from the assembled Document. Office documents parse natively in MinerU and never convert to PDF pages, so an office document cannot join an assembly and must be submitted alone. Independent multi-document batch processing (each Document its own Job) is deferred — the ADR-0007 request-ledger shape remains the design when it returns; until then an Extract Job accepts exactly one Document.

## Considered Options

- **Merge at Job submission** (keep N Documents, declare "treat as one" when creating the Job): rejected — moves assembly into the Job model, breaking the one-Document-per-Job invariant and reopening exactly the shared-definition races the admission ledger was built to close.
- **Composite Extraction across Documents**: rejected — explicitly excluded from the NeoFlow 2.0 contract (GLOSSARY.md, formerly CONTEXT.md); the assembled Document meets the need without reintroducing it.
- **Let the parse engine merge** (send all files in one MinerU batch): rejected — MinerU returns per-file results for a batch; merging is the caller's job, not the engine's.

## Consequences

- Document Ingestion and the direct parse/extract capability calls accept a file list and return one Document; a multi-file submission failing per-file verification is rejected as a whole, naming the offending file.
- The extraction source of a multi-file material is complete only when the files arrive in one submission; files uploaded separately remain separate Documents. An explicit "combine existing Documents" operation can be added later if supplementary upload becomes a real need.
- The assembled Document for an image/PDF set is stored as a single merged PDF; its page count is the sum of the parts in submission order.

## Update 2026-11-19: opt-in separate documents

Independent multi-document processing returned for direct parse. `POST /api/parse` keeps assembly as the default; `split_files=true` ingests each file as its own Document (every file verified before any is stored, so one bad file still rejects the submission) and admits them through the ADR-0007 request ledger, one Job per Document. The one-Document-per-Job invariant and one MinerU task per Job stay unchanged; MinerU's own multi-file tasks are not used. `GET /api/parse/requests/{request_id}` reports the batch status and each Job's status from that ledger.
