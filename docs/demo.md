# Demo

A 10–15 minute walkthrough of the deployed app with synthetic data only. Each case says what to
do, the question to ask, what a good answer looks like, and what it proves. Rehearse it once
end to end before presenting: answers are produced by a model, so check them against
"Expected" rather than reading this page out.

## Data used

Everything is synthetic (`fixtures/README.md`, `db/seed/`). The PDFs describe acme subject
`01001-004` of study ACM-101: a serious drug-induced liver injury with onset 2026-06-12,
hospitalised on 2026-06-13, suspect drug Zentrobal 20 mg. The acme database has the same subject
in `adsl` and the same event in `adae` (`aeseq = 2`, serious, drug withdrawn).

| Tenant id | What it shows |
|-----------|---------------|
| `acme`    | The case above: document and study data describe the same subject and event |
| `globex`  | Different CIOMS metadata and no subject `01001-004`: tenant isolation |

The UI does not list tenants (D16): type the tenant id.

| File | Use |
|------|-----|
| `fixtures/cioms_initial_scanned.pdf` | Main case: image-only PDF, goes through OCR |
| `fixtures/cioms_followup.pdf` | Conflict case: page 2 corrects the onset date to 2026-06-11 |

## Before the demo (about 10 minutes ahead)

```powershell
# Your IP may have changed: update the allow-list (docs/deploy.md, "Update the IP")
$ip = (Invoke-RestMethod https://api.ipify.org)
az containerapp ingress access-restriction set -g rg-chatmed-dev -n ca-chatmed --rule-name developer --ip-address "$ip/32" --action Allow --description "Only the developer IP"

# Start the database and keep one replica warm (no cold start during the demo)
az postgres flexible-server start -g rg-chatmed-dev -n psql-chatmed-dev-01
az containerapp update -g rg-chatmed-dev -n ca-chatmed --min-replicas 1

# Run the scripted flow once: every answer must be verified
$url = az containerapp show -g rg-chatmed-dev -n ca-chatmed --query "properties.configuration.ingress.fqdn" -o tsv
uv run python scripts/smoke_demo.py --base-url "https://$url" --tenant acme --require-verified
```

Open `https://$url` in the browser.

## Case 1: Upload a scanned report

**Do:** tenant `acme` → create a session → upload `cioms_initial_scanned.pdf`, document type
`cioms`.

**Expected:** the document card shows the page count, a count of facts per status (mostly
`ok`, some `undeterminable` for drawn checkboxes with no written source: dechallenge,
rechallenge, report type) and "subject join: joined". The values themselves appear in the
answers, with citations.

**Proves:** schema-driven extraction from tenant metadata, local OCR, statuses decided by code,
and the subject join to the study database. Nothing about the document is stored outside
process memory.

## Case 2: Combine the document with study data

**Ask:** `Which treatment arm is the subject of this report in?`

**Expected:** Zentrobal 20 mg, citing the subject id fact from the document and the `adsl` row
for `01001-004`. The tools used are a facts query and `get_subject`.

**Proves:** one answer from both sources. The arm is not in the PDF; it comes from the tenant
database, reached only through a subject joined in code.

## Case 3: A fact with its evidence

**Ask:** `Was the patient hospitalised?`

**Expected:** yes, hospitalised on 2026-06-13, with the page and the quote from the narrative.

**Proves:** every value is cited (document, page, quote), and the quote was checked by code to
be on that page. Mention that the tick box itself is not trusted on a scan; the written
narrative is the source.

## Case 4: Reconciliation

**Ask:** `Does this report match the adverse event recorded in the study database?`

**Expected:** one line per item (onset date, seriousness, action taken, outcome), each with
`match`, `mismatch` or `not_comparable` and a reason. Onset should be `match`: the report's
onset equals `astdt` of the serious liver event (`aeseq = 2`). The answer is written by code,
not by the model.

**Proves:** the core principle, "the model proposes, code decides". The model only chose
`reconcile_case`; record selection, comparison and wording are deterministic (D14).

## Case 5: Saying "unknown" instead of guessing

**Ask:** `Did the reaction reappear when the drug was given again?`

**Expected:** the answer says rechallenge is `undeterminable` (the form marks it only with a
drawn box), and does not answer yes or no.

**Proves:** honesty over fluency. On a safety report a confident wrong "no" is worse than
"unknown" (D13).

## Case 6: Same question, new session, same answer

**Do:** close the session. Create a new `acme` session, upload the same scanned PDF and ask the
Case 2 question again.

**Expected:** the same answer and citations, and the same fingerprint (printed under each
answer) as in the first session.

**Proves:** the "same answer" requirement and how it is checked: pinned model, temperature 0,
seed, decisions in code, and a fingerprint of everything that should make the output identical.
Be ready for the honest caveat: some extracted fields can vary between sessions on scans
(gap 1); verified answers either repeat or fall back safely.

## Case 7: A follow-up that contradicts itself

**Do:** a **new** `acme` session with **only** `cioms_followup.pdf` (document type `cioms`).

**Ask:** `When did the reaction start?`

**Expected:** the onset date is reported as a `conflict`: 2026-06-12 on the form, 2026-06-11 in
the correction on page 2, both cited. It must not pick one.

**Proves:** conflicts are detected and stated, not resolved silently. Use a separate session:
with both PDFs in one session the answer may use only one date, because conflicts across
documents are not compared yet (gap 3).

## Case 8: Tenant isolation

**Do:** a new session with tenant `globex`, upload `cioms_initial_scanned.pdf`.

**Ask:** `Which treatment arm is the subject of this report in?`

**Expected:** the subject id is `unmatched` for globex, and the answer says the subject is not in
this tenant's study data. No acme data appears.

**Proves:** isolation enforced twice: no tool takes a tenant (the session sets it), and each
tenant has its own read-only database role. Known weakness to mention if the answer is a bare
"not found": an answer can still verify without a tool call (gap 2).

## Case 9: Closing wipes everything

**Do:** click Close.

**Expected:** the UI shows "Session closed: documents, facts and history wiped on the server." and
disables the session. A late call to the old session id gets `session_closed`, not "not found"
(the same message appears if the idle timeout closed it).

**Proves:** closing (or 30 minutes idle) cancels work, closes the in-memory DuckDB and drops
documents and history; the id is remembered only to give this clear error.

## If something goes wrong

- **Slow first answer:** cold start; check `--min-replicas 1` was applied.
- **403:** your IP changed; rerun the allow-list command above.
- **A safe fallback instead of an answer:** that is the verifier refusing an unchecked answer.
  Say so; it is the design working. Ask again in a new session if needed.

## After the demo

```powershell
az containerapp update -g rg-chatmed-dev -n ca-chatmed --min-replicas 0
az postgres flexible-server stop -g rg-chatmed-dev -n psql-chatmed-dev-01
```

## Local demo

1. `docker compose up -d --build` (setup: `docs/deploy.md`).
2. Open <http://localhost:8000> and follow the cases above.
