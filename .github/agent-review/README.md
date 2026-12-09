# AI Review Knowledge Base (vllm-ascend, RFC #21451)

Review rules fed to the AI review agent. Structure mirrors the domain
ownership already encoded in `.github/CODEOWNERS`, so the people who own a
module own the review rules for it.

## Requesting a review

An allowlisted operator applies `ai-review` to start the first round and post
the usage guide. Reapplying `ai-review` on a PR that already has a summary
resets the round quota without running AI. On an enabled PR the author and
allowlisted operators can post `/ai-review [focus note]` to request review and
`/ai-review-waive F001 reason` (or `all reason`) to waive open findings
immediately without running AI. Allowlisted operators can also run
`/ai-review-restart [focus note]` to start a fresh session with a new summary,
or `/ai-review-clean` to remove all AI review comments on the PR.

The preprocessor answers any focus note on the command comment before reviewers
start. Reply directly in a finding's discussion or push a fix before requesting
another round. A push or label removal revokes `ai-review-passed`.

The summary links to every finding. Each round publishes new findings in a
single review on changed lines or files. Each finding's full thread conversation
is passed as context; any human replies posted after the bot's last reply are
answered in the next round, and threads resolved in that round are closed.

## CI review stages

1. **Preprocessing (low effort).** The collector freezes `pr_head`, `pr_base`,
   `repo_base`, pinned upstream, trusted rules and each finding's thread
   history. It saves the full Git patch, Difftastic view and changed Python
   symbols. The preprocessor writes a plan explaining which work to carry
   forward and which sources need investigation. It groups work that uses the
   same evidence. Independent questions can have separate owners even within one
   module or on a round containing only developer replies. When the plan
   carries forward the entire previous review, the runner reuses its summary
   and skips the reviewer and reporter calls.
2. **Static review (high effort).** For one group the lead follows the reviewer
   contract directly. For multiple groups it dispatches native DSH subagents
   against the supplied assignments. Each group checks its sources, applicable
   L0/L1/L2 rules, prior findings and developer feedback. The trusted repository
   variable `AI_REVIEW_MAX_REVIEWERS` selects the concurrent reviewer limit
   (1–5, default 5). Groups above that limit run as slots become available.
3. **Reporting (low effort).** The reporter reconciles reviewer notes, grades
   findings and writes structured updates and individual replies. The
   preprocessor, reviewers and reporter each run the script's `validate`
   command to check and correct their output before finishing. After inference,
   Python posts the first summary, publishes finding discussions and fills in
   their links. Later rounds update the same summary after posting replies.

The first round covers the complete PR. Later rounds compare against the
last successfully published snapshot. A common `pr_base` gives an exact
tree diff across pushes and force pushes. After a rebase, the preprocessor
uses the old and new PR changes and changes on the base branch to decide
which modules need another look. When the old snapshot is unavailable it
plans from the full PR. The complete diff remains available as evidence
in every round. Static review includes test and workflow source.

## Inputs and artifacts

`prompts/` contains the shared instructions and four role contracts.
`L0/general.md` and `L1/checklist.md` provide baseline rules.
`domains.yaml` suggests L2 checklists by path, and the rule index also
exposes cross-domain checklists and lesson cards.

The workflow uploads one `ai-review-<run ID>-<attempt>` artifact after the
review step, including the files available when a run fails. It contains
the frozen PR, prior state, interactions, diffs and symbol indexes, the
knowledge base, the scope and assignments in `preprocessor/plan.json`,
the `lead/reviewer-N.json` notes, the round result and publication records.
Each agent stage also saves its rendered
prompt, configuration, stdout events, stderr, final answer and native DSH
session files. These include the reasoning events emitted by the configured
gateway and the native child sessions. For example, `lead/events.jsonl`
contains the lead's `thinking`, tool call and final events, and
`lead/sessions/` holds the parent and child session logs. The full step
console log is in `review.log`. Before upload, the workflow masks the literal
gateway key in the output files and drops links to paths outside the run. It also runs this
step on failed reviews so the available diagnostics can be uploaded. Actions
retains the artifact for seven days.

## Writing an L2 rule

Use a stable rule ID and choose one default severity. Write the rule as a
list entry explaining its scope, the contract or callers to inspect, and
the evidence that establishes a violation. Keep supported exceptions in the
same entry.

```markdown
- `L2-<domain>#<slug>` [Default: SHOULD-FIX]: Describe the requirement,
  applicable paths or behaviors, evidence to inspect and supported exceptions.
```

Use `MUST-FIX` for a rule whose violation normally blocks merging. Explicit
severities and grading mappings in a rule take precedence over its default.
Otherwise, the reporter starts from the default and calibrates severity
against the established impact, explaining any departure. Reviewers carry
the applicable grading basis in their notes so the reporter can apply it.
Evidence guidance informs the review; missing runtime measurements alone
belong in coverage notes and do not establish a defect.

## Maintenance rules

- **Owner-gated by CODEOWNERS, for free.** Adding `/vllm_ascend/foo`-governing
  rules means: create `L2/<domain>/checklist.md`, add a `domains:` entry in
  `domains.yaml`, and append a CODEOWNERS line
  `/.github/agent-review/L2/<domain>/ @<owners>` (later entries win). From
  then on, editing that domain's rules requires those owners' approval —
  the same gate as editing the code.
- **Rule IDs are stable.** Checklist entries cite IDs like `general#slug`, `L1#slug` or
  `L2-<domain>#slug`; agent findings must quote them. Renaming an ID is a
  breaking change for anything that cited it.
- **Entries must be checkable from a diff.** A rule the agent cannot verify
  by reading the PR diff belongs in human review docs, not here.
- Coarse domains only. Do not add per-file L2 directories; adjust the globs
  in `domains.yaml` instead.
