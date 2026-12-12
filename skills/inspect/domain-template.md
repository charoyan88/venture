<!-- inspector-stub: true -->
<!-- template-version: {{TEMPLATE_VERSION}} -->
# DOMAIN INVARIANTS — TEMPLATE, REPLACE OR DELETE

This file is a stub created by the project inspector. It exists to remind a human author that domain-level business rules need to live somewhere, and the inspector cannot infer them from code.

To author real domain files, run the global **`/domain-rules`** skill: it harvests *candidate* invariants from planning docs (high confidence) and code (low confidence), asks you to confirm each one, collects the business meaning the code cannot provide (owner, source, consequence), and emits the metadata below correctly. Candidates you cannot confirm yet are parked as UNVERIFIED drafts in `.claude/docs/domain-drafts/` — read by no agent until you ratify them. The inspector itself never writes domain rules — only this stub.

## Required metadata (frontmatter) — this drives `/dev` routing

Every real domain file MUST begin with YAML frontmatter. **Tooling reads the frontmatter; humans read the body.** These fields are the single source of routing truth — the inspector and `/dev` consume them directly and do **not** guess keywords from your prose headings (heading text is the invariant sentence, which is full of generic words and matches poorly).

```yaml
---
domain-area: withdrawal             # short slug; should match the filename without .md
aliases: [withdrawal, withdraw, payout, cash out, available balance, debit]
scope: approving or processing user withdrawals against ledger balance
enforced-in:                        # code paths that enforce these invariants
  - src/Withdrawal/Application/ApproveWithdrawalHandler.php
---
```

- **`aliases`** — every term, synonym, entity field, or service/class name a task might use to refer to this area. **You** author this (you own the domain), so be generous: recall beats precision here. `/dev` loads this file when a task mentions any alias; a missing alias is a silently skipped invariant.
- **`scope`** — one sentence describing what kind of work touches this area. `/dev` reasons over it semantically when no alias matches literally, instead of guessing from substrings.
- **`enforced-in`** — the code paths enforcing the invariants in this file. Leave empty (or omit) if `NOT YET ENFORCED`. `/dev` cross-checks the files a task changed against these paths as a **safety net**, catching domain-relevant work no matter how the task was phrased.

### A note on `aliases` as the project grows

Recall-first is the right default and you should not prune `aliases` to make them "tidy". But once a project has many domain files, very broad aliases shared across several areas (`transfer`, `balance`, `status`, `amount`) can make a single task match four or five domain files at once. `/dev` will load them all — correct, but a sign worth watching. When that happens, the fix is **not** to gut the alias lists; it is to make the overlapping ones more specific to their area (`ledger transfer` vs `card transfer` rather than bare `transfer`), or to confirm the areas really are that coupled. `/dev` will warn the user when one task pulls in four or more domain files. Treat that warning as a prompt to review frontmatter overlap, then re-run `/inspect` to refresh the routing table.

## What belongs here

Business invariants that:
- cannot be derived from code (the code may technically allow violations the business forbids)
- are silent when violated (tests pass, API returns 200, but a regulation, contract, or business rule is breached)
- must be respected by every code change in the affected domain area

Examples (illustrative — not rules of this project):
- "A self-exclusion period can only be increased, never decreased" (regulatory)
- "A user's KYC tier may only progress forward, never regress" (compliance)
- "A refund cannot exceed the original payment amount" (financial integrity)
- "Once a contract is countersigned, its line items become immutable" (legal)

## How to organize

Create one file per domain area: `billing.md`, `self-exclusion.md`, `kyc.md`, etc. — one frontmatter block per file. Generate them with `/domain-rules`, or write them by hand from this template. Delete this stub if your project has no such invariants. **Remove the `<!-- inspector-stub: true -->` marker from the top of any real file you derive from this template.**

## Suggested format per rule

State each invariant as an H2 heading — the rule itself in one sentence — followed by these fields:

Core fields:
- **Invariant** — the rule itself, in one sentence
- **Owner** — Product / Legal / Finance / Compliance / Ops / specific team
- **Status** — Active / Draft / Deprecated
- **Source** — regulation, contract, business decision, ADR reference
- **Enforcement** — human-readable detail of how/where it is enforced (which method, which condition). The machine-readable path list lives in frontmatter `enforced-in`; this prose field explains it.
- **Consequence of violation** — what breaks, who notices, when

Optional fields for high-stakes invariants (financial, regulated, safety-critical):
- **Severity** — Critical / High / Medium / Low
- **Test coverage** — test file path covering this invariant, or `NOT TESTED`
- **Monitoring** — metric/log/alert/dashboard catching violations in production, or `NOT MONITORED`
- **Effective from** — date this rule became active
- **Last reviewed** — date a human last verified this rule is current

## Example (fully filled file)

This is the same `withdrawal` area whose frontmatter is shown above, now with its invariant body filled in — one continuous example, frontmatter through rule:

```markdown
---
domain-area: withdrawal
aliases: [withdrawal, withdraw, payout, cash out, available balance, debit]
scope: approving or processing user withdrawals against ledger balance
enforced-in:
  - src/Withdrawal/Application/ApproveWithdrawalHandler.php
---
# Withdrawals

## A withdrawal cannot be approved if available balance is lower than the requested amount
- **Invariant** — A withdrawal cannot be approved when available ledger balance < requested amount.
- **Owner** — Finance
- **Status** — Active
- **Severity** — Critical
- **Source** — Business decision; ledger integrity policy ADR-014
- **Enforcement** — `ApproveWithdrawalHandler.php` checks balance before the state transition.
- **Test coverage** — `tests/Feature/Withdrawal/ApproveWithdrawalTest.php` (`testCannotApproveWhenBalanceInsufficient`)
- **Monitoring** — alert on any non-zero `ledger_negative_balance_detected_total`
- **Consequence of violation** — platform pays funds it does not owe; creates negative balances; possible regulatory exposure.
```

(The example paths are PHP-flavoured for concreteness; the contract is language-agnostic — use whatever paths your stack has.)

## What does NOT belong here

- Coding style rules → `conventions.md`
- Folder structure or naming → `architecture.md` / `conventions.md`
- Build/deploy commands → `commands.md`
- Temporary TODOs or implementation preferences
- Anything without business, legal, financial, or regulatory consequence when violated

## Who reads these, and how

Reading-rigour rules (who reads domain files fully vs by headings, per role) are defined **once** in the agent overrides generated by `/inspect` (see its "Domain doc reading rules"). This template deliberately does not restate them, to avoid drift. In short:

- Domain files are **human-authored and authoritative** — code is otherwise the source of truth, these are the exception.
- The **inspector** reads only frontmatter + headings during inventory; it never writes rule content.
- The **invariants are human-authored** (you, or `/domain-rules`); their **technical metadata is maintained by `docs-maintainer`**. It may keep the frontmatter routing fields (`aliases`/`scope`/`enforced-in`) and the `Enforcement`/`Test coverage` reference paths current when code moves or is renamed, but never the invariant itself, its `Status`/`Owner`/`Source`/`Severity`/`Consequence`, or its enforced/not-enforced state — those it flags for you.
- **`/dev`** routes by the frontmatter above (`aliases` + `scope` to select files, `enforced-in` to double-check changed files).
- **`.claude/docs/domain-drafts/`** (if present) holds UNVERIFIED candidates from `/domain-rules` — no agent reads them until a human ratifies them into this directory.
- If a task is domain-sensitive but no domain file matches → agents stop and ask before guessing.
- If agent overrides are missing (e.g. `/inspect` has not been run), treat the strict defaults as binding: read the relevant domain file fully before touching its area.
