# Decisions

Format: context → options → decision → why → consequences. Add new entries; don't rewrite old ones.

## D0. Interpretation of "no storage"
- **Decision:** strictest workable. Document content only in process memory. External processors
  limited to Azure services under the BAA (Azure OpenAI required; Document Intelligence optional).
- **Why:** safest default; relaxing later is a config change, tightening later would be a redesign.
- **Open:** legal confirmation (see `open-questions.md`).

## D1. PDF parsing
- Options: local library · Azure Document Intelligence · LLM reading page images.
- **Decision:** `DocumentParser` interface; local PyMuPDF for digital pages; scans go to a
  configurable OCR backend (local OCR default, Document Intelligence optional).
- **Why:** deterministic, no external retention by default, not blocked by pending legal answers
  or missing sample documents.
- **Consequence:** backend choice changes extracted text → `parser_id` is in the fingerprint and the
  backend is fixed per configuration.

## D2. How document content reaches the agent
- Options: whole document in context · in-memory vector index · schema-driven extraction.
- **Decision:** schema-driven extraction from tenant field metadata into session DuckDB;
  whole text (or in-memory BM25 for large docs) as fallback for free-text questions.
- **Why:** uses the metadata the tenant already has, turns unstructured data into verifiable
  facts, makes answers reproducible, no embeddings to store.

## D3. Tenant DB access
- **Decision:** parameterized tools for main paths; restricted read-only SQL for the rest
  (allow-list, enforced tenant filter, limits).
- **Why:** safety, testability, determinism; tenant isolation enforced in code.

## D4. Agent runtime
- **Decision:** code-first loop with stateless model calls (function calling).
- **Why:** Foundry Agent Service / Assistants store threads server-side, conflicting with D0.
  Foundry is still used for model deployments, evaluation and content safety.

## D5. Session state
- **Decision:** `SessionStore` interface; POC uses in-memory store, single replica, TTL + wipe.
- **Later:** encrypted blob store with crypto-shredding if scale/large files require it and legal allows.
- **Why:** simplest option that meets D0. Losing a session is cheap because results are reproducible.

## D6. Reproducibility
- **Decision:** canonical inputs (hash, stable ordering), pinned deployment, temperature 0 + seed,
  versioned prompt, strict structured outputs, code-side grounding and merge rules, facts from SQL,
  consistency test (N runs → identical facts). Optional HMAC-only drift log.
- **Why:** LLMs are not bit-for-bit deterministic even with a seed; determinism must come from
  the architecture and be measured.
- **Amendment (M2 review): rules version in the fingerprint.** The same model output can give
  different facts under different code rules (D13a, D13b, D13c each did). So the fingerprint also
  contains `RULES_VERSION` (`chatmed.extraction`). `tests/guardrails/test_rules_version.py`
  hashes `ast.dump()` of the modules holding the rules (today only `chatmed.extraction`:
  grounding, checkbox and box-label rules, merge, subject join) and fails unless the hash matches
  the one recorded for the current `RULES_VERSION`; a change means bump the version and record
  its new hash, never edit an old one. Comments, formatting and docstrings are ignored; any other
  code change in those modules needs a bump, even one that is not a rule (cheap, and safer than
  listing functions by hand). `ast.dump()` differs between Python minor versions, so the test
  requires the pinned 3.12. The fingerprint also contains `schema_hash`, which covers every field
  attribute, `checkbox` and `box_labels` included (tested).
- **Amendment (M3 review): every output-deciding module is under exactly one guard.** A module
  "decides output" if, with the same inputs (PDF bytes, tenant data, question, model output),
  changing its code can change page text, facts, `facts_used`, statuses or which answer is
  returned. Each such module is hashed by exactly one guard; `test_guard_coverage.py` walks the
  `chatmed` package and fails on a module that is unclassified or listed twice.
  - **Rules version** (`RULES_VERSION`, since `rules-3`; `test_rules_version.py`), in order:
    `chatmed.extraction` (extraction prompt and schema, grounding, checkbox rules, merge,
    subject join), `chatmed.agent.reconcile` (adae record selection, item comparison),
    `chatmed.agent.answer` (answer checker, `facts_used` closure, fallback text),
    `chatmed.agent.tools` (tool rows and ids, printed-subject-id mapping, joined `subject_id`
    fact in the reconciliation unit), `chatmed.agent.retrieval` (whole text vs BM25, page
    order), `chatmed.agent.loop` (one retry, iteration and time limits, answer fingerprint),
    `chatmed.tenant_db.repository` (which tenant rows and columns the tools see),
    `chatmed.parsing.base`, `.pdfium`, `.tesseract_ocr`, `.docintel`, `.routing` (page text).
  - **Agent prompt version** (`AGENT_PROMPT_VERSION`, `agent-v7`;
    `test_agent_prompt_version.py`): `chatmed.agent.prompt`, which holds everything the agent
    model is shown (system prompt, session context, retry note, tool and answer schemas).
    The extraction prompt stays in `chatmed.extraction`, so it is under the rules guard (and
    `PROMPT_VERSION` in the extraction fingerprint).
  - **Not output-deciding** (listed with reasons in `test_guard_coverage.py`): package
    `__init__` re-exports, `chatmed.models` (dataclasses), `chatmed.config` (settings loading),
    `chatmed.logconfig` (logging), `chatmed.api` (transport), `chatmed.parsing` (picks the
    parser from config; the choice is in `parser_id`), `chatmed.session.base` / `.memory`
    (storage; every consumer sorts documents by sha256 itself).
  - **Settings (decided after the M3 review):** code is covered by the module guards; setting
    *values* are split in `chatmed.config` into `FINGERPRINT_SETTINGS` and
    `OPERATIONAL_SETTINGS`, and `tests/test_config.py` fails unless every `Settings` field is
    in exactly one. Fingerprint settings can change facts for the same inputs and go into
    both fingerprints by value (`name=value`, sorted by name; `config.fingerprint_settings`),
    the extraction fingerprint of each document and the answer fingerprint (rules-5): model
    endpoint, deployment, API version, seed,
    `EXTRACTION_MAX_CHARS` (extraction windows), `AGENT_FULLTEXT_MAX_CHARS`,
    `AGENT_BM25_TOP_K`, the parser settings (`PARSER`, `OCR_BACKEND`, `OCR_DPI`, `OCR_LANG`,
    also in `parser_id`) and `TENANT_DB_DSN_TEMPLATE` (which databases the data comes from).
    Operational settings only decide whether a verified answer is produced, or how the service
    runs, and stay out: LLM timeout/attempts/backoff, `AGENT_MAX_ITERATIONS`,
    `AGENT_QUESTION_TIMEOUT_SECONDS`, both `*_MAX_COMPLETION_TOKENS` (a truncated reply is an
    error, never partial facts), `DUCKDB_MEMORY_LIMIT` (no spill to disk: over the limit a
    query fails, it cannot return other rows), admission limits, `TENANTS`,
    `DOCINTEL_ENDPOINT` and `TESSERACT_CMD` (the model id and binary version are in
    `parser_id`), session settings, `LOG_LEVEL`. A run an operational setting cuts short ends
    with outcome `fallback` (or an error event), which claims no reproducibility (D14).

## D7. Deployment
- **Decision:** one Azure Container App, Azure OpenAI in Foundry, PostgreSQL with synthetic tenants,
  Managed Identity, Key Vault, Application Insights with metadata only.
- **Why:** deployable within the week; no Kubernetes.

## D8. Tenant database layout
- Options: one database per tenant · one schema per tenant · shared tables with a tenant_id column.
- **Decision:** one database per tenant, same schema in each, selected by code from the session's
  tenant via `TENANT_DB_DSN_TEMPLATE`. Each tenant has its own read-only role
  (`chatmed_reader_{tenant}`) with CONNECT only on its own database; CONNECT is revoked from PUBLIC
  on every tenant database and on `postgres`.
- **Why:** matches the problem statement ("a database per tenant") and gives defense in depth:
  isolation is enforced by code (rule 5: the tenant comes from the session, never the model) **and**
  by Postgres (if code ever picked the wrong database, the connection is refused). Verified locally:
  `chatmed_reader_acme` gets "no CONNECT privilege" on `tenant_globex` and `postgres`.
- **Consequence:** one connection pool and one credential per tenant; schema changes must be applied
  to every tenant DB. In Azure, per-tenant roles map to per-tenant Entra identities (M5).
- **Local secrets:** passwords live in `db/.env` (gitignored), never in compose or SQL files.

## D9. Model and deployment
- Options: non-reasoning model (gpt-4.1-mini) · reasoning model (gpt-5.x-mini).
- **Decision:** gpt-4.1-mini, version 2025-04-14 (inference retirement 2027-04-14), deployment
  `gpt-4.1-mini-chatmed`, type GlobalStandard, 30K TPM, in Foundry resource `chatmed-ai-67800`
  (eastus2, project `chatmed`).
- **Why:** reasoning models do not accept `temperature`, which D6 relies on; gpt-4.1-mini supports
  temperature 0, seed and strict structured outputs, and is cheap and fast for extraction.
- **Limitation:** the subscription has 0 DataZoneStandard quota, so the POC uses GlobalStandard
  (requests may be processed in any Azure region). Acceptable for synthetic data only.
  Production with real patient data: DataZoneStandard or regional Standard deployment.
- **Consequence:** before 2027-04-14 the model must be replaced and re-validated with the
  reproducibility tests.

## D10. PDF text extraction and OCR
- Options: PyMuPDF · pypdfium2 · pdfplumber (text); Tesseract · RapidOCR · Document Intelligence (OCR).
- **Decision:** `pypdfium2` for the text layer and for rendering pages to images; Tesseract 5 via
  `pytesseract` for pages without a text layer; Document Intelligence stays an optional backend (D1).
- **Why (measured on a synthetic lab report, 2 vCPU / 8 GB):**
  - pypdfium2 extracted every line correctly and also renders pages, so one library covers both needs.
    License BSD-3/Apache-2.0. PyMuPDF is AGPL (strong obligations for a company product) and its
    current version pulls in onnxruntime.
  - Tesseract at 300 DPI: every line correct, ~2.2 s/page, 3 runs byte-identical, ~290 MB peak.
    License Apache-2.0.
  - RapidOCR: ~29 s/page and the process was killed for memory on the second page. Rejected.
- **Consequences:** Tesseract is a system binary: install it locally (Windows:
  `winget install -e --id UB-Mannheim.TesseractOCR`) and in the Docker image (`apt-get install
  tesseract-ocr`, M5). Its version, DPI and language go into `parser_id`. Tables come out as plain
  lines; if real samples need table structure, use the Document Intelligence backend.

## D11. Calling Tesseract without temp files (amends D10)
- Context: D10 named `pytesseract`, but `pytesseract.save()` writes each page image to a
  `NamedTemporaryFile` and Tesseract then writes its text to a temp output file: page images and
  extracted text on disk (hard rule 1).
- Options: `pytesseract` · `tesserocr` (C bindings, hard to install on Windows) · run the
  `tesseract` binary ourselves over stdin/stdout.
- **Decision:** run `tesseract stdin stdout -l <lang> --dpi <dpi> --psm 3` as a subprocess; the page
  is rendered by pypdfium2 to an 8-bit grayscale PGM in memory and written to stdin; text is read
  from stdout. No `pytesseract`, no Pillow at runtime. Approved by the project owner (M1 plan).
- **Why:** nothing touches disk, one dependency fewer, and the exact command line is explicit
  and goes into `parser_id`. Measured on the scanned fixture: every line correct, two runs
  byte-identical.
- **Consequences:** Tesseract's stderr is discarded and errors carry only the exit code (stderr
  could echo content). `TESSERACT_CMD` points to the binary when it is not on PATH. Per-page
  timeout of 120 s.

## D12. Clinical trial domain and handling of the real samples
- **Context:** the data provider's samples are a CIOMS I adverse-reaction report (scanned PDF) and
  CDISC ADaM datasets ADSL (subjects) and ADAE (adverse events), matched by subject id. Their README
  says it is real study data, to be kept internal until cleared for external sharing.
- **Decision (domain):** tenant DBs hold ADSL/ADAE-shaped tables; the document type is `cioms`, with
  per-tenant CIOMS field metadata; `subject_id` joins to `adsl.subjid`. Patient initials and date of
  birth are not extracted (data minimisation).
- **Decision (samples):** strictest reading until written clearance. Real samples stay in `samples/`
  (gitignored), are never committed, never shown to AI assistants, never sent to Azure OpenAI.
  Only fully local steps (pypdfium2, Tesseract) may be run on them, by the developer, outside tests.
  All development, tests and demos use synthetic data built from the public CIOMS I and ADaM structures.
- **Why:** the challenge is about handling regulated data correctly; relaxing later is a config and
  data swap, while a wrong "yes" can't be undone.
- **Enforced by:** hard rule 9 in `CLAUDE.md`, deny rules for `samples/**` in `.claude/settings.json`,
  `tests/guardrails/test_no_real_samples.py`, `.gitignore`.
- **If cleared:** drop the real files in `samples/`, add a local loader for the SAS datasets into the
  tenant DB, and run the same pipeline. No redesign.
- **Evidence: the real datasets' structure (2026-11-29).** The developer read the real ADSL and
  ADAE files locally with `pyreadstat` and `metadataonly=True`. That returns variable names,
  types and formats, and no records. Neither the files nor any values were shared or committed.
  - **Columns:** 26 of the schema's 27 ADSL/ADAE columns are there, with the same names.
  - **Severity:** `aesev` is missing. The data seems to grade toxicity instead, with a CTCAE
    toxicity-grade column; the ADaM name for that is `ATOXGR`. The message recording this did
    not give the exact column name, so `atoxgr` is assumed until the developer confirms it.
  - **Dates** (`trtsdt`, `trtedt`, `astdt`, `aendt`) are SAS numeric dates with format `DATE9.`.
  - **`age` and `aeseq`** are doubles (SAS has only one numeric type).
- **Decision (schema, from that evidence):** in `db/schema/tenant_schema.sql`, `adae.aesev` is
  nullable (same CHECK, NULL = not collected), and there is a new optional column
  `adae.atoxgr VARCHAR(20)`, stored as given. The synthetic seeds keep filling `aesev` and
  leave `atoxgr` NULL. Reconciliation (D14) and the tenant tools are unchanged: they read
  `aesev` and do not read `atoxgr`, so no rules bump is needed. Comparing a CIOMS severity
  against a toxicity grade would be a new decision.
- **What a SAS loader must convert** (when cleared; there is no loader yet):
  - **`DATE9.` numbers to `DATE`:** the value counts days since 1960-01-01, so the date is
    1960-01-01 plus that many days. Missing (`.`) becomes NULL. Never parse the formatted
    text.
  - **Doubles to `INT`** (`age`, `aeseq`): cast only when the value is a whole number, and
    fail the load otherwise, so a value like 34.5 is never silently rounded. Missing becomes
    NULL, which these columns reject, so the load fails loudly.
  - **Toxicity grade:** load the toxicity-grade column into `atoxgr` unchanged, and leave
    `aesev` NULL.
  - **Text:** SAS character values are padded with trailing blanks; strip them.
  - **Columns:** load by name, never by position.
  - **Where it runs:** locally, by the developer, outside tests (rule 9).

## D13. What OCR on the real CIOMS showed, and how extraction handles it
- **Evidence:** the developer ran `scripts/ocr_check.py` locally on the data provider's real scanned
  CIOMS (D12: content not shared). Text was recovered well and deterministically, with three issues:
  1. The subject id on the form carries a prefix before the SUBJID (pattern `NNN-SSSSS-SSS`, where
     the SUBJID is `SSSSS-SSS`).
  2. Checkbox states are lost: tick marks come out as nothing or as noise characters, e.g. a box
     marked with an X was not detected at all.
  3. Two-column boxes are interleaved line by line, so a label and its value can be split by text
     from the neighbouring box.
- **Decision:**
  1. **Subject join in code, not by the model.** `subject_id` is extracted as written. Code
     normalizes separators (any run of non-alphanumerics → `-`) and matches it against
     `adsl.subjid` as an exact value or as a suffix after a separator. Exactly one match → joined;
     none → `unmatched`; more than one → `ambiguous`. No fuzzy matching.
  2. **Checkbox fields** (`field_definitions.checkbox = TRUE`) are filled only from an explicit text
     statement that passes grounding (e.g. "patient was hospitalised"). Tick marks are never
     inferred from OCR text; otherwise the status is `undeterminable` and the agent says the form
     must be checked visually. Reading tick marks is a separate capability: Document Intelligence
     selection marks (optional backend, needs D12 clearance for real data) or a local checkbox
     detector (stretch).
  3. **OCR-aware prompt:** the extraction prompt states that text may be interleaved across columns
     and contain OCR noise, and that quotes must be short verbatim fragments from one place.
- **Why:** a wrong "hospitalised: no" on a safety report is worse than "not determinable"; the
  join decides which subject's data the agent combines, so it must be deterministic and testable.

## D13a. Amendment to D13: checkbox sources, join statuses, tenant allow-list
Approved by the project owner with the M2 plan.
- **Checkbox source rule (amends D13.2):** a checkbox field's quote must contain words beyond the
  field's own label/description. Code normalizes the quote (case, accents, punctuation, OCR noise
  such as stray single characters), splits it into words and drops stop words ("or", "the",
  "of", ...). If every remaining word appears in the field's `label` or `description`, the quote
  is the printed box label, not a statement, and the field is `undeterminable`. A written
  negation ("not hospitalised") is a valid statement (`ok`, value false).
  Implementation details found on the synthetic scanned form (M2): an enum field's allowed values
  count as label words (the form prints the options "yes no NA", "initial followup"); tokens of
  one or two characters that are not all digits count as OCR noise (`X]`, `XK]`, `LJ` around the
  drawn boxes); hyphenated words also match their joined form ("follow-up" = "followup").
- **Join only from a verified subject id (amends D13.1):** the join runs only when `subject_id`
  is `ok`. `conflict` (different ids on different pages) → join status `ambiguous`;
  `unverified`, `invalid` or `missing` → join status `not_attempted`, with the subject_id status
  as the reason. The agent then says the subject could not be identified reliably; it never
  falls back to a guess. Why: linking the wrong patient's study data is the worst error this
  system can make.
- **Tenant allow-list (rule 5):** before `{tenant}` is filled into `TENANT_DB_DSN_TEMPLATE`, the
  tenant must match `^[a-z0-9_]+$` and be listed in the `TENANTS` setting (e.g. `acme,globex`),
  so a malformed tenant value can never change the connection string.

## D13b. Amendment to D13: printed box labels as metadata
Approved by the project owner after the first M2 run against the real model.
- **Why:** with the real Azure deployment, one run returned `patient_died = true` quoting the
  heading "8-12. Check all appropriate to adverse reaction: patient died". The heading has words
  beyond the field's label/description, so the D13a word rule accepted it; the next run said
  null. The same document gave different facts (breaks D6).
- **Metadata:** `field_definitions.box_labels TEXT[] NOT NULL DEFAULT '{}'` holds the text
  printed next to the field's box(es) on the form, copied from the form layout (e.g.
  `patient died`; `serious` in globex has the four seriousness labels).
  `CHECK (NOT checkbox OR cardinality(box_labels) > 0)`: every checkbox field has at least one
  label. The column is `NOT NULL` because a CHECK passes when it evaluates to NULL, so a NULL
  array would slip through.
- **Rule:** a checkbox quote is the printed label, and the field is `undeterminable`, if it
  contains all meaningful words of any one of the field's `box_labels` (same normalization as
  D13a: case, accents, punctuation, OCR noise, stop words; word order and extra words do not
  matter). The D13a rule still applies as well: a quote with no words beyond the label,
  description and options is a label quote too.
- **Known limitation:** a narrative statement that repeats a printed label word for word (e.g.
  "the patient died on 2026-06-20" for `patient died`) is also rejected and the field is
  `undeterminable`. We accept this: a missed `ok` is safe (the agent says it cannot tell from
  the document), a tick read from a printed label is not.
- **Tests:** the real-model test runs the same form at least 3 times and asserts identical facts.
- **Also found in that run (metadata only, no new rule):** in 1 of 9 real-model extractions
  `suspect_drug` also listed a concomitant drug, quoting box 22. The quote is on the page, so
  grounding cannot catch it. The `suspect_drug` description in both seeds now says
  "Box 14 only: ...; never the concomitant drugs of box 22". If it happens again, the next step
  is a code rule between fields (needs its own decision).

## D13c. Amendment to D13: the evidence quote is the full page line
Approved by the project owner after repeated real-model runs.
- **Why:** with values and statuses identical across 6 runs, the model still chose how much of
  a line to quote ("2a. Age: 47 years" in one run, "2a. Age: 47 years 3. Sex: F" in the
  others), so the stored facts differed (breaks D6).
- **Rule:** after grounding, code stores as `quote` the full page line(s) that hold the first
  occurrence of the model's quote (whitespace collapsed, case kept), not the model's
  fragment. A quote spanning lines stores all of them. Matching uses the same normalization as
  before (NFKC, case, whitespace). An ungrounded quote is stored as the model gave it, with
  status `unverified`.
- **Checkbox fields:** the label rule (D13a, D13b) is applied to both the model's quote and the
  stored line. A label fragment on a line shared with other text (OCR columns) is still a label
  quote, even though the line has extra words.
- **Trade-off:** a citation can be longer than needed (a whole form line, or OCR text from
  another column on the same line).

## D14. Agent loop, reconciliation, session tenant and answer streaming (M3)
Approved by the project owner with the M3 plan.
- **Session tenant:** `POST /sessions {"tenant_id": "acme"}`; the value must match
  `^[a-z0-9_]+$` and be in `TENANTS` (D13a), else 422. It is fixed for the session's life, the
  tenant repository is bound to it, and no agent tool has a tenant argument (rule 5).
  **M5:** with Entra ID auth the tenant comes from the caller's token (an app role or group
  claim mapped to one tenant), and the request field is removed or must equal it.
- **Matching `adae` record for `reconcile_case`** (tiered, deterministic, in code):
  1. exactly one of the subject's `adae` rows has `astdt` equal to one of the document's onset
     values (`ok`, or the values of a `conflict`) → that record; onset item `match`;
  2. otherwise, the unique serious (`aeser = 'Y'`) row whose `astdt` is nearest to an onset
     value, within `AE_MATCH_WINDOW_DAYS = 7` → that record; onset item `mismatch` with the day
     difference;
  3. otherwise (no onset value, no row in the window, or a tie) → every item `not_comparable`,
     reason `no_unique_ae_record`.
  An onset `conflict` is never compared: the onset item is `not_comparable` (reason `conflict`)
  even when its values selected the record. The window is a rule: `chatmed.agent.reconcile` is
  one of the modules hashed for `RULES_VERSION` (D6), which became `rules-2`.
- **Action taken / outcome:** the CIOMS field metadata has no such fields. These items are
  `not_comparable`, reason `no_document_field`, unless the tenant defines fields with keys
  `action_taken` / `outcome`. No seed fields are added.
- **Seriousness:** the tenant's `serious` field if it has one, else the four CIOMS boxes
  (`patient_died`, `hospitalisation`, `disability`, `life_threatening`): any `ok` true → `Y`;
  all `ok` false → `N`; otherwise `not_comparable` (reason: the statuses, e.g. `undeterminable`).
- **Answers:** the model ends the loop with a strict JSON answer `{text, cited_ids, quotes}`.
  Code builds `facts_used` from the ids of tool results it holds (values never come from the
  model), grounds quotes against page text, and rejects text whose numbers/dates are not in
  `facts_used`. One retry, then a deterministic fallback text built from `facts_used`.
  Output that is not exactly one JSON object (the real model once sent two back to back) is a
  rejected answer and gets the same one retry. Every model call, rejected answers included,
  counts toward `AGENT_MAX_ITERATIONS`. A rejected output is never logged: only its length
  (`output_chars`) and the reason code.
- **Checker details (M3 review):**
  - Dates are compared as dates in any written form (ISO, `12 June 2026`, `12-JUN-2026`,
    `June 12, 2026`, `12/06/2026` read both day- and month-first; month-name dates without a
    year match on month and day). A written date that is not a real date is rejected. Before,
    "June 6, 2026" passed against 2026-06-12 because 6 and 2026 occurred in it.
  - On the source side (`facts_used` values and quotes) a date supports only its one reading
    (rules-6). An ambiguous source such as `12/06/2026` (12 June or 6 December) supports no
    resolved date: the text may repeat it as written (`12/06/2026`, `12.06.2026`) but not
    state 2026-06-12 or 2026-12-06. The text's own numeric dates may still be read either way
    against unambiguous sources.
  - Identifiers are not number sources: the `doc` sha prefix and the citation `key`/`table`
    are skipped, so digits of a sha (`7652ea457661`) cannot support "7652".
  - A status counts as stated only as a whole word (plural/`-ing` allowed; a hyphen on either
    side makes it another word, so "conflict-free" and "non-conflicting" do not count) with
    no negation anywhere before it in the same clause (rules-6; before, only the 3 words
    before it were checked, so "no evidence of any conflict" passed). Negations: `no`, `not`,
    `never`, `without`, `none`, `nothing`, `absence`, `lack`, `free`, ..., and any word ending
    in `n't`. Clauses end at punctuation, dashes and `but`/`and`/`or`/`so`/`because`/`since`/
    `while`/`whereas`/`although`/`though`/`however`. The `not` of `not comparable` /
    `not attempted` is part of the status, not a negation. This errs towards rejecting (a
    retry) rather than towards hiding a status; it is a check on top of the prompt, which
    asks for the status names verbatim.
- **Question time limit:** `AGENT_QUESTION_TIMEOUT_SECONDS` (default 25 s, under the 30 s
  verified-answer target) covers the whole question: session context, every model call,
  retries with their backoff, and tools. When it runs out, the in-flight call is cancelled and
  the deterministic fallback is returned with reason `deadline` (logged as `agent.deadline`,
  metadata only). The per-call `LLM_TIMEOUT_SECONDS` still applies inside it.
- **Reconciliation is one unit in `facts_used` (approved after AC9 runs, option A):** citing
  any `recon:<doc>:` row adds all reconciliation items of that document, the `adae` record
  they were compared with, and the document's **joined** `subject_id` fact. `reconcile_case`
  returns and registers that fact itself (same id as `query_document_facts` gives it), so it
  is added by code whether or not the model queried or cited it; an unjoined subject fact is
  not added. The real model cited varying subsets across runs, which changed `facts_used` and
  let `not_comparable` items drop out of the text; with the whole unit cited, the status check
  makes the answer state every `not_comparable`.
- **Session context (approved after AC9 runs):** a second system message lists the session's
  documents (sha prefix, type, page count; sorted by sha256) and the tenant's field keys per
  document type (sorted). Metadata only. It is part of the agent prompt: since `agent-v3`
  everything the model is shown lives in `chatmed.agent.prompt`, and
  `tests/guardrails/test_agent_prompt_version.py` hashes that whole module and fails unless
  the hash is recorded for the current `AGENT_PROMPT_VERSION` (D6, M3 review amendment). A
  recorded hash is never re-recorded: any change bumps the version.
- **Status names are checked verbatim (`agent-v2`):** the status check requires each status of
  a cited row by its name (underscore or space). With `agent-v1` the real model wrote
  "cannot be compared" for `not_comparable`, so every reconciliation answer was rejected once
  (`status_not_stated`) and only verified on the retry. The check is not loosened to accept
  paraphrases (that would weaken AC4); `agent-v2` tells the model the names are checked
  verbatim, with that example. Reconciliation questions are answered from `reconcile_case`
  only. AC9 also requires first-attempt verification.
- **Reconciliation wording, measured (M5a pre-merge, `agent-v4`..`agent-v6`,
  `rules-10`).** The container smoke test still saw first-attempt `status_not_stated` on
  reconciliation. Measured with the real model (10 scanned sessions x 3 questions, 5 initial
  and 5 follow-up reconciliation sessions, synthetic fixtures; rejected texts printed to the
  terminal only):
  - `agent-v3`: 2 of 33 first attempts rejected. Root cause: the status rule quoted the
    paraphrase it forbids ("cannot be compared"), and the model copied it. `agent-v4` removed
    it and showed the per-item form instead (`STATUS_EXAMPLE`): 0 `status_not_stated`, but
    one `unknown_cited_id` (a bare document id in `cited_ids`).
  - `agent-v5` (cited_ids holds only row ids): 0 `unknown_cited_id`, but 6 of 40 first
    attempts `status_not_stated`. Initial report: the model sometimes summarised ("action
    taken and outcome cannot be compared") instead of using the item form. Follow-up: the
    onset item is `not_comparable` with reason `conflict`, and the model described the two
    dates instead of naming `conflict` (the example's "(no document field)" reads as prose,
    not as a reason code). So a prompt example does not reliably control the model's wording.
  - `agent-v6` / `rules-10`: `reconcile_case` returns a `statement` built by code from its
    rows (item, status name, reason code; no values), and the prompt tells the model to
    start the answer with it word for word. Measured: 7 of 40 first attempts
    `status_not_stated`, all "cannot be compared" on reconciliation; the model does not
    copy the statement (it reaches the model, after the rows in the sorted tool JSON).
  - Conclusion: the prompt does not control the model's wording reliably at temperature 0.
    Every rejected answer was verified on the retry except one fallback in the v5 run.
- **Decision: reconciliation answers are rendered entirely by code (`agent-v7`,
  `rules-11`).** Options were code-rendered text, a status field per item in the answer
  schema, or accepting a fixed paraphrase list in the check (loosens AC4). Decided (reviewer):
  the answer is rendered by code from the `reconcile_case` result: one line per item with
  its status name and reason code, plus citations (`facts_used`, the whole reconciliation
  unit). No second model call and no model prose: the model only routes the question to the
  tool. `answer.render_reconciliation` writes it; the loop returns it as soon as a
  `reconcile_case` call succeeds (an error code still goes back to the model).
  - Why: statuses are facts (rule 4); the model's wording of them was the only source of
    first-attempt rejections, and the text no longer depends on the model at all.
  - The rendered text still goes through `verify` (same checker, unchanged): a unit row
    whose status the text does not state yields the fallback, never an unchecked answer.
  - `agent-v7` drops v6's statement sentence and keeps v5's cited_ids rule; `rules-11`
    removes v6's `statement` from the tool result and adds the renderer. Versions never go
    backwards. `agent-v6` and `rules-10` were never released but keep their recorded hashes:
    they were measured with the real model and are cited above, so the hash is what ties
    those measurements to the exact text, and a number reused for different text would make
    the record ambiguous.
  - Consequences: reconciliation answers carry no values in the text (the rows in
    `facts_used` do) and cannot answer a narrower question ("does the onset match?") in
    prose: they always list all four items. A question that also asks something else gets
    only the reconciliation; so that this is never silent, every rendered answer ends with
    a code-written line saying it covers only the comparison with the study database
    (`RECONCILIATION_SCOPE`, `rules-12`, review follow-up). The match/mismatch words now come from code, which closes the
    gap that the checker never verified them.
  - Tests: `tests/test_reconciliation_render.py` (each status rendered; demo documents;
    40/40 first-attempt runs per document with the fake model, one model call each; a
    combined question gets the reconciliation and the scope line, nothing else);
    opt-in `tests/test_agent_azure.py::test_reconciliation_verifies_on_the_first_attempt`
    (40 real-model runs).
- **Answer fingerprint and outcome (revised after the M3 reviews):** the fingerprint is the
  sha256 of `AGENT_PROMPT_VERSION`, `RULES_VERSION`, every `FINGERPRINT_SETTINGS` value
  (`name=value`, sorted by name), the session's tenant id, the sorted extraction
  fingerprints of the session's documents (D6), and since rules-6:
  - a sha256 of the session history sent with the question (earlier questions and answer
    texts), because earlier turns steer which tools the model calls. So the claim holds per
    conversation: the same question after the same earlier turns;
  - a sha256 per tenant DB read the tools made (`field_schema`, `subject`, `adverse_events`,
    keyed by call and arguments; for `reconcile_case`, all events of the subject it chose
    from, not only the selected record), because tenant study data can change between
    sessions while its schema hash stays the same. A tenant change the question does not
    read leaves the fingerprint unchanged.
  Only digests enter the fingerprint, never history text or tenant values. The extraction fingerprint holds the same settings values, next to the
  document sha256, `parser_id`, the tenant schema hash, `PROMPT_VERSION` and
  `RULES_VERSION`. Operational settings are not in it. The `answer` event carries
  `outcome: verified | fallback`; a fallback carries a fixed `reason` code (`max_iterations`,
  `deadline`, `value_not_in_facts_used`, ...) and no fingerprint. Only verified answers
  claim reproducibility: same fingerprint and question → same `facts_used`. That is what AC9
  measures, and the reproducibility tests compare verified answers only.
- **Printed subject id (approved after AC9 runs):** `get_subject` / `list_adverse_events`
  accept the `join_value` of a joined `subject_id` fact or that fact's id exactly as printed
  (`101-01001-004`), which maps to the same fact's `join_value` only. Nothing else matches;
  an unjoined or unknown id is refused before the tenant DB is called.
- **Streaming (`POST /sessions/{id}/ask`):** NDJSON. Progress events carry metadata only
  (`{"event": "tool", "name": ..., "iteration": ...}`); one final `answer` event carries
  `outcome`, `reason`, the text, `facts_used` and (verified only) `fingerprint`. Tokens are not streamed because text must pass the code check
  before anyone sees it. Targets (requirements): first event < 2 s, verified answer < 30 s.
- **Interface change:** `SessionStore.get(session_id)` was added: the API needs a session's
  tenant, history and lock by id. Starlette's `UploadFile` is not used (it spools uploads over
  1 MB to a temp file); multipart bodies are parsed in memory with the stdlib `email` parser.
  The upload body is read as a stream with a byte counter: a declared Content-Length over the
  limit (`MAX_UPLOAD_MB` + 64 KiB multipart overhead) is refused with 413 before any byte is
  read, and the first chunk past the limit ends the read with 413 (Content-Length may be absent
  or wrong). The file part itself is then checked against `MAX_UPLOAD_MB`.

## D15. Session lifecycle, concurrency, capacity and the pipeline module (M4)
Approved by the project owner with the M4 plan.
- **Idle TTL.** A session expires after `SESSION_TTL_SECONDS` without activity. Activity is
  `SessionStore.get`, which the pipeline calls when a request starts and when it ends; reading
  documents or facts does not count. So a request is not protected while it runs: one that
  takes longer than the TTL can be closed half-way (with the defaults, 1800 s against a 25 s
  question, this does not happen; an upload is bounded by its page count and timeouts).
  The guarantee: once the TTL has passed since the last activity, every access refuses the
  session with `session_closed` and wipes it (lazy expiry, whatever the sweep interval); a
  session nobody touches again is wiped by the sweeper (an asyncio task of the app, every
  `SESSION_SWEEP_INTERVAL_SECONDS`) at most TTL + sweep interval after its last activity.
  Why idle and not absolute: D5 only said
  "TTL + wipe"; a reviewer working through a case should not lose the session mid-review.
- **Close is immediate and cancels in-flight work.** `close(id, reason)` (reason `client` |
  `ttl` | `shutdown`) marks the session closed, cancels its in-flight tasks, closes its DuckDB
  and drops documents, facts and history. Every upload and question runs as a task registered
  on the session (`pipeline.run_in_session`); the cancellation lands at the task's next await,
  before it can write, and the request ends with `session_closed` (404 / NDJSON `error`). A
  caller's own cancellation (client gone) propagates unchanged and leaves the session open.
  The store also refuses writes for a closed session, and the facts insert plus
  `put_document` run with no await between them, so a close can never land half-way.
  Why cancel rather than wait: a wipe that waits on a 25 s question is not a wipe; and without
  the cancellation a question carried on against the closed connection (seen in a mutation
  test: `tool_failed` from the model's tools).
  A cancelled OCR call kills and reaps its Tesseract process (it holds the page image), so
  nothing outlives the request (`rules-8`, found in the M4 review). Work already handed to a
  thread (`asyncio.to_thread`: pdfium text, page rendering) cannot be cancelled: it finishes
  its one call in memory and its result is dropped.
- **Closed ids.** The store remembers closed ids (random tokens, no content), the latest
  `CLOSED_IDS_KEPT = 10_000`, so a late call gets `session_closed`; an id never created (or
  forgotten) gets `session_not_found`. Both are 404.
- **Capacity.** `MAX_SESSIONS` (default 20, operational) caps open sessions; expired sessions
  are wiped before the check. Above it `POST /sessions` is 503 `capacity`, logged as
  `session.rejected`. `DUCKDB_MEMORY_LIMIT` default lowered from 1 GB to 128 MB (the facts
  table is tiny; 20 × 1 GB was not a bound). Worst case in `architecture.md`.
- **Memory limit.** No spilling, so over `memory_limit` DuckDB fails: on upload the facts
  insert (one transaction) is rolled back and the request is 503 `session_memory_limit`; in a
  tool the question ends with the `error` code `session_memory_limit` instead of reaching the
  model as `tool_failed` (`chatmed.agent.loop`, hence `rules-7`). Either way the session stays
  open and as it was before the request: no document or facts from the failed upload, no
  history entry from the failed question, the connection usable; the client may retry or
  go on (tested with real DuckDB out-of-memory errors). Found while testing: on
  DuckDB 2.0 `enable_external_access=false` does not lock `memory_limit` (`SET memory_limit`
  still worked), so the connection now also runs `SET lock_configuration=true` last, which
  makes every setting read-only (tested).
- **Interface change.** `SessionStore` gains `expire_idle() -> int` and
  `close_all(reason) -> int` (the app runs the sweeper and the shutdown wipe without knowing
  how sessions are stored; the encrypted store will need both), and `close` takes the reason.
  `Session` gains `closed` and `inflight`.
- **Pipeline module.** `chatmed.pipeline` holds what `chatmed.api` did besides HTTP
  (`Services`, create, upload, ask, the sweeper, the shutdown wipe) plus
  `run_full_session` (create → upload → ask → close). The API is a thin transport over it, and
  the guardrail tests run the same code. It is classed as not output-deciding, like `api`
  (orchestration moved, not new rules; `test_guard_coverage.py`).
- **Lifecycle events** (metadata only): `session.created` (session, tenant),
  `session.closed` (session, tenant, `reason`), `session.rejected` (tenant, `status`
  `capacity`), `session.swept` and `session.shutdown` (`session_count`).

## D16. Container, OCR cap, local model auth, UI and telemetry (M5a)
Approved by the project owner with the M5a plan.
- **Sizing (closes open question 8).** Target 2 vCPU / 4 GiB (Container Apps Consumption
  limit). `MAX_SESSIONS` default 20 → 8; new operational setting `OCR_MAX_CONCURRENCY`
  (default 2). Worst case 3102 MB of 4096 MB (table in `architecture.md`).
- **OCR cap per page, inside `TesseractOcrParser` (`rules-9`).** A semaphore on the single
  parser instance covers rendering one page and running Tesseract on it, so at most 2 page
  images and 2 processes exist at once across all sessions; other pages queue. Per page rather
  than per document so one 30-page scan cannot hold a slot for a minute while other sessions
  wait. The module is under the rules guard, so the version was bumped although page text
  and order do not change (tested: concurrent scans give the same pages in page order as a
  run alone). Alternative rejected: a wrapper module outside the guard, per document.
- **Model auth in the local container.** `DefaultAzureCredential` in the container cannot use
  the host's `az login`, and the Azure CLI would add ~1 GB to the image. Locally the container
  uses a service principal with only `Cognitive Services OpenAI User` on the Foundry resource
  and a client secret expiring in about 2 weeks, created by the project owner; its
  `AZURE_TENANT_ID` / `AZURE_CLIENT_ID` / `AZURE_CLIENT_SECRET` live in the gitignored `.env`
  and reach the container as environment at run time (EnvironmentCredential), never in code
  or the image. In Azure (M5b) the managed identity replaces it. The SP is deleted in the
  cleanup (`docs/deploy.md`).
- **Image.** `python:3.12-slim-trixie` (Tesseract 5.5.0, Leptonica 1.84.1 from Debian).
  Multi-stage: a `builder` stage installs the locked dependencies with uv pinned by image tag
  (`uv sync --frozen --no-dev --no-editable`, bytecode compiled, no uv cache); the `runtime`
  stage is the slim image plus `tesseract-ocr tesseract-ocr-eng` (`--no-install-recommends`,
  apt lists removed) and only the copied venv: no uv, no source tree, no dev dependencies.
  Non-root uid 10001, explicit `TESSDATA_PREFIX`. `runtime` is the last stage (the default
  target) and compose names it: before, the default target was the `test` stage, so the
  image compose ran held dev dependencies and tests (932 MB). Now 424 MB: Debian + Python
  ≈ 120 MB, Tesseract and its libraries 101 MB, venv 204 MB (DuckDB 66, openai 29, uvloop 16,
  cryptography 16, psycopg 10, pypdfium2 9, aiohttp 9, azure 8; 28 MB of it compiled
  bytecode, kept because the read-only filesystem cannot cache it at run time).
  A `test` stage (`docker build --target test`) runs the OCR/parser tests inside the image;
  tests that read repository files kept out of the build context are skipped there through
  one list, `HOST_ONLY_TESTS` in `tests/conftest.py` (checked by
  `test_host_only_list_is_current`).
  `.dockerignore` is an allow-list (pyproject, lock, src, tests, fixtures, scripts), so
  `samples/` and every `.env` stay out of the build context. Compose runs the app with a
  read-only filesystem, no volumes, all capabilities dropped and the 2 CPU / 4 GiB limits.
- **UI.** Static HTML/JS/CSS in `chatmed/static`, served by FastAPI (no new dependency). The
  tenant is a free text field validated by the server (D13a/D14); there is no endpoint
  listing tenants, and tenant names appear only in `docs/demo.md`. Strict CSP, `textContent`
  only, nothing in browser storage. Every API response is `Cache-Control: no-store`.
- **Telemetry (amends M5a AC5).** Not the `azure-monitor-opentelemetry` distro: its
  `configure_azure_monitor()` enables every instrumentation it ships with global providers,
  and the FastAPI instrumentation records exception messages (span events, status
  description) and the raw URL. Instead only `azure-monitor-opentelemetry-exporter`,
  `opentelemetry-sdk` and `opentelemetry-instrumentation-fastapi`, wired by
  `chatmed.telemetry`: logs through a handler with its own metadata filter that sends only
  allow-listed fields; request spans on a non-global provider, rebuilt by an allow-list
  exporter (method, route template, status code). Offline storage and statsbeat are off.
  **Beta dependency:** `azure-monitor-opentelemetry-exporter` is only published as a beta
  (`1.0.0b59`); the exact version is pinned by `uv.lock` and only changes with a deliberate
  lock update. Re-evaluate when it reaches GA (1.0.0): move to the GA release, re-run
  `tests/test_telemetry.py`, and check its release notes for new default behaviour (offline
  storage, statsbeat, attribute mapping).
- **Model auth failures.** When no Entra token can be obtained for the model
  (`azure.core.exceptions.ClientAuthenticationError`, e.g. the local SP secret expired or the
  credential chain finds nothing), an upload ends with 503 `model_auth_failed` and a question
  with the NDJSON `error` code `model_auth_failed`, mapped in `chatmed.pipeline` (not a rules
  module). Logged as `pipeline.model_auth_failed` with session, tenant and the error type only;
  the SDK message is never logged. The session stays open. A 401/403 returned by Azure OpenAI
  itself (token valid but no role) is still classified inside extraction as `extraction_failed`
  (502) or `model_rejected`: telling those apart needs a change in `chatmed.extraction` /
  `chatmed.agent.loop` and a rules bump, left for when it is needed.
- **Request log (pre-merge review).** uvicorn's access log is replaced by our own
  `http.request` event (method, route template, status, duration_ms): the raw path carries
  the session id, which is a bearer capability for the session's content, and the client
  address is not needed. Unmatched paths are logged as `unmatched`, never with the path.
  The method is logged from a fixed list (GET, POST, DELETE, else OTHER): it is client input.
  `azure.core.pipeline.policies.http_logging_policy`, `azure.identity` and `httpx2` are held
  at WARNING (`logconfig.QUIET_LOGGERS`); they logged per-request prose at INFO.
- **Exporter logs stay on the console (review follow-up).** Records of
  `azure.monitor.opentelemetry.exporter` loggers are never sent to the telemetry handler
  (`telemetry.CONSOLE_ONLY_LOGGERS`): sent through the exporter they describe, a failing
  export would produce records to export. Tested with a failing exporter (one export only).
- **check.py:** pytest runs with `.env` and `db/.env` loaded when present (the shell wins), so
  the tenant DB tests run instead of skipping, and skips are printed by reason at the end.
  `tests/conftest.py` removes `APPLICATIONINSIGHTS_CONNECTION_STRING` so tests never export.

## D17. Azure deployment (M5b)
Approved by the project owner with the M5b plan (2026-11-27). Amends D7 (what is deployed)
and D8 (how tenant roles authenticate in Azure).

**Where and in what order.** Resource group `rg-chatmed-dev` in eastus2, next to the
Foundry resource, so model calls stay in one region. The Postgres server alone is in
centralus (`postgresLocation`), because eastus2 had no B1ms capacity; see "Postgres region
and zone" below. Bicep in `infra/`, every name is a
parameter, and nothing secret is in a template or params file. The order is: base resources
(`deploy-base.ps1`) → seed the database (`seed-db.ps1`) → build the image (`build-image.ps1`)
→ create the app (`deploy-app.ps1`) → verify (`docs/deploy.md`). The app comes last because
its first revision needs the image, the Key Vault secrets and the role assignments to exist.
The agent writes the templates, scripts and docs; the developer runs every `az` command with
their own login. `tests/test_infra.py` compiles the templates with the Bicep CLI and checks
them, and checks the scripts as text, without calling Azure.

**Resources and tiers (AC6).**

| Resource | Choice | Why |
|---|---|---|
| Container Registry | Basic, admin user disabled | Cheapest tier (10 GB included). Pulls use the managed identity, so no registry password exists. |
| Log Analytics + App Insights | Workspace-based App Insights | Classic App Insights is retired. One workspace holds the console logs and the exported telemetry, so one KQL query covers both. |
| Key Vault | Standard, RBAC mode, soft delete 7 days, no purge protection, public endpoint | RBAC gives per-role access (identity: read; developer: write), with no access policies. 7 days is the minimum. Without purge protection, cleanup can purge the vault and reuse the name. Public so the developer's machine can write the passwords (weak point below). |
| Managed identity | User-assigned, created in the base deployment | Its roles and Key Vault access exist before the app's first revision, which needs them to pull the image and resolve secrets. A system-assigned identity would only exist once the app does. |
| Container Apps environment | Consumption-only (no workload profiles) | No environment charge. 2 vCPU / 4 GiB is the largest consumption size, which is the M5a sizing (D16). |
| Container app | max 1 replica; `minReplicas` parameter, default 0; size profile `demo` (default) or `rated` | Sessions are in process memory (D5), so a second replica would not know them. Scale to zero and the smaller profile keep the cost down between demos (below). |
| PostgreSQL | Flexible Server, Burstable `Standard_B1ms`, version 17, 32 GB, 7-day backups, no HA, no geo backup, own region (`postgresLocation`, default the resource group's; centralus in `base.bicepparam`), availability zone pinned (`postgresAvailabilityZone`, default `'1'`) | Smallest tier. The synthetic tenant data is tiny. Version 17 matches the local `postgres:17`. Region and zone: see below. |
| Budget | USD 25/month, e-mail at 80 % and 100 % of actual cost | Requested by the project owner. It is an alert, not a cap. The e-mail is passed at deploy time and never committed. |

**Postgres region and zone (first deploy, 2026-11-29).** Three attempts, in order:
1. **Default zone, eastus2: `SkuNotAvailable`** for `Standard_B1ms`. The template set no
   zone, so Azure picked one. The PostgreSQL Flexible Server capabilities for eastus2 (the
   developer's subscription) list `Standard_B1ms` in zones 1, 3 and 4 only, not in zone 2, so
   the zone looked like the cause. `base.bicep` got `postgresAvailabilityZone` (default `'1'`),
   which sets the server's `availabilityZone`. Zone numbers are logical and per subscription.
2. **Zone 1 pinned, eastus2: `SkuNotAvailable` again.** So it is a capacity restriction on
   B1ms in eastus2 for this subscription, which the capabilities API does not show: it lists
   what the region offers, not what is left.
3. **Moved to centralus.** `base.bicep` got `postgresLocation` (default: `location`, so
   nothing changes when it is not set), used only by the server; its firewall rules and the
   `require_secure_transport` setting are child resources and follow it. `base.bicepparam`
   sets `postgresLocation = 'centralus'` and keeps `postgresAvailabilityZone = '1'`. B1ms
   stays the tier; everything else stays in eastus2, next to the Foundry resource.

What the move costs, and what nothing else had to change for:
- **Latency (estimated, not measured):** eastus2 to centralus is roughly 20–30 ms round trip.
  The repository opens one TLS connection per query (TCP, TLS and the Postgres startup are
  several round trips, plus the query), so each tenant DB call is estimated at roughly
  100–200 ms slower than in the same region. A question makes a few such calls, next to model
  calls that take seconds, so the demo is not affected in a way a user would notice.
- **Egress:** inter-region data transfer within North America is $0.02/GB (Retail Prices API,
  read 2026-11-29). The queries return kilobytes, so this rounds to $0.
- **Price:** B1ms in centralus is $0.01921/h (eastus2: $0.017) and storage $0.13/GB-month
  (eastus2: $0.115); the cost tables below use the centralus figures.
- **Data location:** the tenant databases sit in another region than the app. The data is
  synthetic; in production, data residency would decide the region.
- **Region-independent already:** `app.bicep` reads the server as an existing resource by name
  and builds the DSN from its FQDN; `seed-db.ps1` asks `az postgres flexible-server show` for
  the FQDN; the "Allow Azure services" firewall rule admits the app's outbound address from any
  region; the KQL in `docs/deploy.md` queries the app's logs and telemetry, not Postgres;
  stop/start and delete go by resource group and name. The Key Vault (purge `-l eastus2`)
  stays in eastus2.
- **Production** co-locates the database with the app, in a region and tier with reserved
  capacity (an Azure capacity reservation, or reserved instances for the server), so that a
  deploy cannot fail for lack of capacity.
- **Consequence:** neither the region nor the zone of an existing server can be changed in
  place. Moving it means deleting and recreating the server, then seeding it again (synthetic
  data only, so nothing is lost; `seed-db.ps1` writes new reader passwords, and the app's
  revision is restarted). A failed create can leave a server resource of the same name
  behind; it has to be deleted first. The steps are in `docs/deploy.md` (Troubleshooting).

**Least privilege (AC7).
- The app's identity has exactly `AcrPull` (registry), `Key Vault Secrets User` (vault) and
  `Cognitive Services OpenAI User` (the Foundry resource, through a module scoped to its
  resource group).
- The developer has `Key Vault Secrets Officer` on the vault, only to write the generated
  passwords and read the admin one.
- There is no registry admin, no API key and no service principal secret in Azure.
  `AZURE_CLIENT_ID` tells `DefaultAzureCredential` which user-assigned identity to use.
- Deploying needs Owner (or User Access Administrator + Contributor) on the resource group and
  on the Foundry resource, because the templates create role assignments.

**Postgres admin password.**
- Kept as a `@secure()` parameter whose default is `newGuid()`. The deployment generates it and
  writes it to Key Vault (`pg-admin`) in the same deployment, after the server has accepted it.
- It never appears on a command line, in a params file or in an output. A GUID has lowercase
  letters, digits and hyphens: 3 character classes and 122 random bits, which meets Azure's
  complexity rule.
- **Consequence:** every redeploy of `base.bicep` generates a new one and rotates the server's
  password and the secret together (`docs/deploy.md`). If the Key Vault write ever failed after
  the server update, `az postgres flexible-server update --admin-password` resets it.
- **Hardening (production):** make the developer (or a group) the Microsoft Entra admin of the
  server and seed with an Entra access token instead, then set the admin password to an unknown
  value. No admin password would exist at all.

**Per-tenant reader passwords instead of Entra auth per tenant (AC9; amends D8).**
- D8 expected per-tenant Entra identities in Azure. For this POC every tenant reader role has
  its own random password, 256 bits, generated by `seed-db.ps1`.
- The password is written straight to Key Vault as `pg-reader-<tenant>` (underscores become
  hyphens: Key Vault and Container Apps secret names allow none) and never printed.
- The app gets it as `PGPASSWORD_<TENANT>`, a Container Apps secret that references Key Vault
  through the identity. It picks the password of the session's tenant, as it picks the role and
  the database (rule 5).
- `chatmed.tenant_db.credentials` reads all of them at startup: `PGPASSWORD_<TENANT>`, else the
  shared `PGPASSWORD` (local development unchanged), else startup fails with
  `MissingTenantPassword`, naming the variables and never a value. Values are `SecretStr` and
  are passed to psycopg as the `password` keyword, never in the DSN.
- The repository gained that parameter. It is a rules module, so **`rules-13`**: same queries
  and rows, bumped because the module is hashed (D6). The new module decides no output and is
  listed as such.
- **Why not Entra now:** Entra auth per tenant needs:
  - one managed identity per tenant, mapped to a Postgres Entra principal per tenant
    (`pgaadauth_create_principal`);
  - the app holding all of them and fetching a token per tenant per connection (one-hour
    tokens as the password);
  - local development diverging, since Docker Postgres has no Entra.

  That is more than the week allows, and it is not needed to prove the three constraints.
- **Production path:** that per-tenant identity setup, then `passwordAuth: Disabled` on the
  server.

**Database networking (AC8).**
- Public endpoint and `require_secure_transport=ON`.
- Firewall: "Allow Azure services" (0.0.0.0) plus the developer's IP, a parameter needed for
  seeding.
- **Weak point:** "Allow Azure services" lets *any* Azure resource, in any subscription,
  attempt a connection, not only this app. What stops it is the per-tenant read-only roles, the
  256-bit random passwords and TLS. The admin password is also exposed to guessing from Azure,
  which is why it is random and in Key Vault.
- **Second weak point:** on the managed server the seed script does not revoke PUBLIC's CONNECT
  on the `postgres` database (the local init does, D8). There it could lock the admin out of
  the database it connects to. So a reader role can open `postgres`, which holds no tenant data.
  Each tenant database still admits only its own role, which the seed script checks.
- **Production path:** a VNet-integrated Container Apps environment and Postgres with private
  access (or a private endpoint), with no public endpoint. Remove the developer firewall rule
  once seeding is done.

**TLS to Postgres.**
- The app's DSN uses `sslmode=verify-full&sslrootcert=/etc/ssl/certs/ca-certificates.crt`
  (`app.bicep` parameter `postgresSslMode`, default `verify-full`). The image installs
  `ca-certificates` explicitly.
- The path is explicit because psycopg-binary bundles its own libpq (18) and OpenSSL, whose
  default certificate location is not Debian's, so `sslrootcert=system` is not reliable there.
- The seed runs psql over the same mode, from `postgres:17` plus `ca-certificates`. That image
  has no CA bundle of its own, so `seed-db.ps1` builds a small helper image without a build
  context. Its last step connects as each reader over that mode.
- **Status: confirmed (2026-11-29).** The first `seed-db.ps1` run against the real server
  (centralus) connected with `sslmode=verify-full` for both tenants: the server certificate
  chained to a root in Debian's `ca-certificates` bundle and matched the server's host name.
  `verify-full` stays the default in `app.bicep` and `seed-db.ps1`, and `require` is not
  used. The app's first DB read uses the same mode and bundle path through its bundled libpq.

**Seeding from the developer's machine (AC10).**
- It uses the same `db/schema` and `db/seed` files as locally, applied with psql in Docker
  (nothing new to install on Windows) over TLS. The SQL the script runs is in `db/azure/`, not
  inline, and `tests/test_seed_sql.py` runs it against a throwaway PostgreSQL 17.
- **"Seeded" means the `seed_info` marker exists** in the tenant database
  (`db/azure/is_seeded.sql`), not that the database exists (pre-merge review). `CREATE
  DATABASE` cannot run in a transaction, so a failure after it would otherwise leave an empty
  database that every later run reported as seeded.
- Per tenant the steps are:
  1. if the database exists and holds the marker, skip the tenant (nothing generated or
     changed);
  2. generate the reader password;
  3. write it to Key Vault;
  4. `tenant_role_and_database.sql`: create the role or reset its password, create the
     database if missing, revoke PUBLIC, grant CONNECT to the role (idempotent);
  5. `seed_tenant.sql`: schema + seed in **one transaction whose last statement creates the
     marker**; it does nothing if the marker exists;
  6. connect as the reader to check the password and TLS.

  The Key Vault write comes before the role, so a password can never exist only in the
  database. A failed run leaves no marker and no tables, and the next run retries the tenant
  with a new password (tested: forced failure, then rerun ends seeded; rerun of a seeded
  tenant changes no row and no password).
- Reseeding a tenant on purpose means dropping its database (`docs/deploy.md`). It and a
  retried run give the role a new password: the running app keeps the old one until its
  revision restarts, so `deploy.md` restarts it.
- Secrets never touch a command line, the screen or a file:
  - the admin password is read from Key Vault into the script's environment;
  - docker copies `PGPASSWORD` / `READER_PW` from the environment (`-e NAME`, no value);
  - psql reads the reader password with `\getenv`;
  - Key Vault is written over its REST API from PowerShell, because
    `az keyvault secret set --value` would put the value in the process list and print it back.
- psql runs with `VERBOSITY=terse` and `SHOW_CONTEXT=never`, so an error never quotes the
  statement holding the password (checked locally against a throwaway `postgres:17`).
- Azure's default `log_statement=none` keeps `CREATE ROLE ... PASSWORD` out of the server log.
  Do not turn statement logging on while seeding.

**Image (AC11).**
- `build-image.ps1` refuses to run with uncommitted changes, so the tag (`chatmed:<commit>`)
  names exactly the code in the image.
- The build context is `git archive HEAD`, unpacked into a scratch folder, and `az acr build`
  builds it in the cloud.
- Only committed files can be in that context. `.env`, `db/.env` and `samples/` are gitignored
  and never committed (`test_no_real_samples` checks the ignore rule), so **they cannot be
  included in the image**, whatever `.dockerignore` says. `.dockerignore` stays as a second
  layer.
- The script prints the digest. `deploy-app.ps1` accepts only `…/chatmed@sha256:<64 hex>`,
  never a tag, and reads the running image back from the app, so the deployed image is exactly
  the one built. The digest is in both scripts' output.

**Access (AC12).**
- Ingress is external with `allowInsecure: false` (HTTP is redirected, never served), and one
  IP allow-list rule (the developer's /32). With an Allow rule present, the platform rejects
  every other address before the app, so nobody else can upload files or spend model tokens.
- Updating the IP is one command (`docs/deploy.md`).
- The tenant still comes from the request (D14). **Production path:** Entra login on the app
  and the tenant from a token claim (D14).

**Logs and telemetry.**
- The environment sends console logs to Log Analytics with the workspace shared key. ARM reads
  it with `listKeys()` at deploy time; it is never a parameter or an output (checked by
  `test_infra.py`).
- The App Insights connection string is a Container Apps secret. It only allows ingestion.
- Both stay metadata-only (D16).
- **Production path:** `azure-monitor` log destination with diagnostic settings (no shared
  key), and App Insights with local auth disabled plus an Entra-authenticated exporter, which
  needs a credential passed in `chatmed.telemetry`.
- Container Apps cannot mount the root filesystem read-only, unlike compose (D16). So the
  no-write check is the `find / -xdev -newer /app -type f` run of AC13.

**Scale to zero and size profiles (amends AC6's min = max = 1; owner's decision, cost).**
- `minReplicas` is a parameter of `app.bicep`, default **0**, and `maxReplicas` stays 1 (D5).
- With 0, Container Apps stops the only replica after about 5 minutes without requests (the
  HTTP scale rule's cooldown). The process shuts down like any shutdown: the lifespan closes
  every open session (`session.closed` with reason `shutdown`), so nothing outlives the
  process, which is consistent with D5.
- The next request waits for a cold start (image pull and startup, tens of seconds), and the
  old session ids answer `session_not_found`.
- Because 5 idle minutes are far less than `SESSION_TTL_SECONDS` (30 min), set it to 1 before
  a demo, with one command (`docs/deploy.md`), and back to 0 after. Changing it creates a new
  revision, which also wipes open sessions.
- The container size is a parameter, `sizeProfile`. It sets the container and the limits that
  bound its memory together:

  | Profile | Container | `MAX_SESSIONS` | `OCR_MAX_CONCURRENCY` | Worst case (architecture.md) |
  |---|---|---|---|---|
  | `demo` (default) | 1 vCPU / 2 GiB | 3 | 1 | 1363 MB of 2048 (685 MB headroom) |
  | `rated` | 2 vCPU / 4 GiB | 8 | 2 | 3102 MB of 4096 (994 MB headroom); the measured worst case (D16) |

  `demo` serves one presenter, with OCR one page at a time. `rated` is the configuration the
  M5a sizing and load measurement cover. Both are operational settings (no effect on facts or
  fingerprints).
- PostgreSQL can be stopped between demos (`az postgres flexible-server stop`), which stops
  compute billing; storage is still billed. Azure starts a stopped server again by itself
  after 7 days, so a long pause needs a stop each week (`docs/deploy.md`).

**Cost estimate (AC14).**
- Unit prices are Azure list pay-as-you-go prices for eastus2 (Postgres: centralus, read
  2026-11-29), from the Azure Retail Prices API, read 2026-11-27. That API is the price source of the pricing calculator. The
  calculator itself was not used: it is interactive, and its pages render no figures for
  automated reading.
- A month is 730 h (2,628,000 s). The free grant of Container Apps is per subscription and
  month: 180,000 vCPU-s, 360,000 GiB-s and 2 M requests. It assumes no other app in the
  subscription uses it.

| Unit price | |
|---|---|
| Container Apps active | vCPU $0.000024/s, memory $0.000003/GiB-s |
| Container Apps idle (replicas kept by `minReplicas`, below the idle thresholds) | vCPU $0.000003/s, memory $0.000003/GiB-s |
| PostgreSQL B1ms compute (centralus) | $0.01921/h (billed only while started) |
| PostgreSQL storage (centralus) | $0.13/GB-month (billed while stopped too) |
| Inter-region data transfer (app in eastus2 ↔ Postgres in centralus) | $0.02/GB |
| PostgreSQL backup storage | $0.095/GB-month beyond the included amount (included amount not checked) |
| Container Registry Basic | $0.1666/day |
| Key Vault operations | $0.03 per 10,000 |
| Log Analytics ingestion | first 5 GB/month per billing account free, then $2.76/GB |

**Scenarios.**
- *Demo month* (the intended use): `minReplicas` 0, set to 1 only during about 20 demo hours;
  Postgres started for about 24 hours (3 demo days) and stopped otherwise.
- *Always on*: `minReplicas` 1 and Postgres running all month.
- The free grant covers 50 running hours of `demo` (1 vCPU / 2 GiB) or 25 hours of `rated`;
  after that, each running hour costs about $0.108 (`demo`) or $0.216 (`rated`).

| Resource, per month | Demo month, `demo` | Demo month, `rated` | Always on, `demo` | Always on, `rated` |
|---|---|---|---|---|
| Container app | $0 (20 h in the free grant) | $0 (20 h in the free grant) | ≈ $22.03 | ≈ $45.68 |
| PostgreSQL compute | ≈ $0.46 (24 h) | ≈ $0.46 | ≈ $14.02 | ≈ $14.02 |
| PostgreSQL storage (32 GB) | $4.16 | $4.16 | $4.16 | $4.16 |
| Container Registry Basic | ≈ $5.07 | ≈ $5.07 | ≈ $5.07 | ≈ $5.07 |
| Key Vault, Log Analytics, requests, inter-region transfer | < $0.10 | < $0.10 | < $0.10 | < $0.10 |
| **Total** (plus backup storage, at most ≈ $3, not checked) | **≈ $9.7** | **≈ $9.7** | **≈ $45.3** | **≈ $68.9** |

- With the USD 25 budget, a demo month stays well below the 80 % alert ($20).
- Scaling to zero but leaving Postgres running costs ≈ $23.3, which fires the 80 % alert
  before month end; so does running `rated` for more than about 70 hours with Postgres started
  for the same hours.
- Always on exceeds the budget in either profile, which is what the alerts are for.

**Known weak points and their production path.**

| Weak point (POC) | Production path |
|---|---|
| Public Postgres endpoint, "Allow Azure services" | VNet-integrated environment, private access, no public endpoint |
| Reader roles can open the empty `postgres` database | Same private network; admin-only maintenance database |
| Password auth for readers (Key Vault) and admin | Per-tenant managed identities with Entra auth; Entra admin; `passwordAuth: Disabled` |
| Tenant chosen in the request; access by IP allow-list | Entra login on the app; tenant from a token claim (D14) |
| Log Analytics shared key; App Insights ingestion key | `azure-monitor` destination with diagnostic settings; App Insights local auth off |
| `sslmode=verify-full` trusts every root in the system CA bundle (works, confirmed 2026-11-29) | Pin Azure's root CAs only (`sslrootcert` holding just those) |
| Writable container root filesystem | Checked by the AC13 `find`; read-only root when the platform allows it |
| Key Vault on a public endpoint (`publicNetworkAccess: Enabled`, no network rules): anyone can reach it, access still needs an Entra token with an RBAC role | Private endpoint in the app's VNet, `publicNetworkAccess: Disabled` (seeding from a jump host or a pipeline inside the network) |
| Reseeding rotates a reader password; the running app keeps the old one until restarted | Entra auth per tenant (no password to rotate); otherwise a restart step in the reseed runbook, as now |
| Admin password rotates on every base redeploy | Entra admin, no password |
| Postgres pinned to one zone, where B1ms happens to be offered; no HA | General Purpose tier with zone-redundant HA (standby in another zone), zones chosen from the capabilities list |
| Postgres in centralus, the app in eastus2: an estimated 100–200 ms per DB call, inter-region transfer, tenant data in another region than the app | Database co-located with the app, in a region with reserved capacity (capacity reservation or reserved instances) |
| Budget is an alert, not a cap | Same; add an action group that stops or deletes the app if needed |
| Scale to zero wipes sessions after ~5 idle minutes; cold start on the next request | `minReplicas` 1 (`rated`) for real use; sessions outliving a replica need the encrypted store (stretch) |
| A stopped Postgres restarts by itself after 7 days | Same; a scheduled stop (automation) if pauses are long |
