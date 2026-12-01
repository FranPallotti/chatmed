# The agent: tools and loop

How ChatMed answers a question once the session's documents are extracted. Code:
`src/chatmed/agent/` (`tools.py`, `loop.py`, `prompt.py`, `answer.py`, `reconcile.py`,
`retrieval.py`). Decisions: D3, D4, D6, D13, D14 in `docs/decisions.md`.

One principle runs through it: **the model proposes, code decides.** The model chooses which
tool to call and drafts the wording; code runs the tools, fixes the tenant, and decides whether
an answer is acceptable.

## Tools

Six strict function tools (`TOOL_SCHEMAS` in `prompt.py`: every parameter required, no extra
properties). None takes a tenant: the tenant comes from the session, so a tool can never read
another tenant's data.

| Tool | Parameters | Returns | Reads | Guard |
|---|---|---|---|---|
| `query_document_facts` | `doc_sha` (id prefix or null for all), `field_keys` (list or null) | Fact rows: value, page, quote, status, join status | Session DuckDB `facts` | Read-only, parameterised query |
| `get_field_metadata` | `doc_type` | The tenant's fields for that type: key, label, description, type | Tenant DB `field_definitions` | Tenant from the session |
| `get_subject` | `subjid` | The subject's `adsl` row (arm, treatment, age, sex, dates) | Tenant DB `adsl` | Refused unless `subjid` is the `join_value` of a `subject_id` fact with `join_status = joined` in this session (D13) |
| `list_adverse_events` | `subjid`, `serious_only` | The subject's `adae` rows | Tenant DB `adae` | Same subject rule |
| `reconcile_case` | `doc_sha` | Four items (onset date, seriousness, action taken, outcome), each `match` / `mismatch` / `not_comparable`, plus the selected `adae` row | Facts + tenant DB | Computed entirely in code (`reconcile.py`, D14); `not_comparable` for every item if the subject isn't joined |
| `search_document_text` | `query`, `doc_sha` (or null) | Page texts with a `page_id` | Parsed pages, in memory | Small documents: every page; larger ones: BM25 top-k pages, ties broken by document then page |

Every row a tool returns carries an evidence id (`fact:…`, `adsl:…`, `adae:…`, `recon:…`,
`page:…`, `field:…`). Those ids are the only things an answer may cite. A failing tool returns a
short error code to the model (`{"error": "<code>"}`), never document text.

### Why these tools

- **Fixed, parameterised queries instead of model-written SQL** (D3): no injection surface,
  tenant isolation by construction, every tool unit-testable, and the same input always runs
  the same query.
- **No tenant parameter:** isolation doesn't depend on the model behaving.
- **Study data gated on a verified join** (D13): linking the wrong patient's study data is the
  worst error this system could make, so `get_subject` and `list_adverse_events` refuse any
  subject a document in this session hasn't been joined to.
- **One coarse `reconcile_case` instead of letting the model combine `list_adverse_events`
  with the facts** (D14): record selection and comparison are deterministic code; the answer is
  rendered by code. Measured: the model broke the required wording in 7 of 40 runs when it
  wrote reconciliation answers itself. One tool call is also faster and cheaper.
- **`search_document_text` as a bounded fallback:** covers questions outside the tenant's
  fields without a vector store (no embeddings to store, D0/D2); BM25 is deterministic, and
  any quote from a page is still checked against the page text.
- **`get_field_metadata`:** the model can see what the tenant extracts, keeping the agent
  metadata-driven rather than hard-coded to CIOMS.

Trade-off: coarse tools (reconciliation) are less flexible than fine ones, but every coarse tool
replaces a step where the model was measurably unreliable.

## How the model chooses

The model chooses (`tool_choice = "auto"`); there is no router in code. It is guided by:

1. **The system prompt** (`SYSTEM_PROMPT`, versioned as `AGENT_PROMPT_VERSION`):
   - what a document reports → `query_document_facts` with the matching field keys;
   - study data → first the `subject_id` fact; only if `joined`, `get_subject` /
     `list_adverse_events` with its `join_value`; otherwise say the status and stop;
   - "does it match ADAE?" → **only** `reconcile_case`;
   - anything no field covers → `search_document_text`, quoting the page verbatim;
   - every value stated must come from a tool result and be cited; every status of a cited row
     must be named in the text.
2. **The session context**, a second system message with metadata only: document ids, types,
   page counts and the tenant's field keys, in a stable order. Without it the real model
   guessed document ids and field names.

## The loop

```mermaid
flowchart TD
    Q[Question + session history + session context] --> M[Model call<br/>temp 0, seed, pinned deployment,<br/>stateless, strict tools and answer schema]
    M -->|tool calls| T[Code runs each tool<br/>tenant from the session]
    T -->|reconcile_case succeeded| R[Answer rendered by code<br/>no further model call]
    T -->|results appended| M
    M -->|final JSON answer| V{Verifier, in code}
    V -->|passes| OK[Verified answer + facts_used]
    V -->|rejected, first time| N[Retry note with the reason] --> M
    V -->|rejected again| F[Safe fallback answer]
    M -->|limit reached| F
```

1. **Request:** system prompt, session context, the full conversation history (kept in the
   session, in memory) and the question. `temperature=0`, fixed seed, pinned deployment, no
   `store`, `parallel_tool_calls=False` so tool calls run in a stable order.
2. **Tool calls:** code runs them and appends each result as a tool message, then calls the
   model again.
3. **Early exit:** as soon as `reconcile_case` succeeds, the loop ends and code renders the
   answer (`answer.render_reconciliation`), with a line saying it covers only the comparison.
4. **Final answer:** a JSON object `{text, cited_ids, quotes}` checked by `answer.verify`:

   | Rejection code | Meaning |
   |---|---|
   | `empty_answer` | No text |
   | `unknown_cited_id` | Cites an id no tool returned |
   | `value_not_in_facts_used` | States a number or date that isn't in the cited rows or quotes |
   | `status_not_stated` | A cited row's status (e.g. `undeterminable`, `conflict`) isn't named in the text |

5. **One retry:** a rejected answer gets one retry with a note naming the code; a second
   rejection returns the safe fallback. The rejected output is never logged, only its length
   and the code.
6. **Limits:** at most `AGENT_MAX_ITERATIONS` model calls (default 8) and
   `AGENT_QUESTION_TIMEOUT_SECONDS` (default 25 s) per question, over all calls, retries and
   tools. Hitting either returns the fallback with reason `max_iterations` or `deadline`.
7. **Outcome:** every answer is `verified` or `fallback`. Only verified answers claim
   reproducibility; the answer fingerprint covers the prompt version, rules version,
   deployment, seed, history and each document's extraction fingerprint.

Settings: `AGENT_MAX_ITERATIONS`, `AGENT_QUESTION_TIMEOUT_SECONDS` (operational);
`AGENT_FULLTEXT_MAX_CHARS` (default 20,000) and `AGENT_BM25_TOP_K` (default 3), which change what
the model sees and so are part of the fingerprint.

## Known gaps

- **An answer can verify with no tool call.** A negative claim ("the report doesn't mention
  X") currently passes with zero evidence; seen live with the globex tenant. Fix: a verified
  answer needs at least one tool call, and code writes "not found in the extracted fields or
  the page text" only after `search_document_text` ran.
- **No conflict check across documents.** With two documents in a session, an answer can use one
  document's value while another document disagrees. Fix: when a field is cited, code compares
  that field for the same subject across every document in the session and requires the
  conflict to be stated.
