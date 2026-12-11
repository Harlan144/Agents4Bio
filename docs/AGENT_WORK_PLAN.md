# Agent Work Plan: Phase 0

Dec 1, 2026 · covers the 39 open tickets under KAN-48

This plan splits the Phase 0 build across coding agents (Claude Code, Codex, Antigravity) and says what to start first. It covers two kinds of work: building the `a4b` tooling (most tickets), and the pilot itself, where the four papers go to agents (KAN-89 to KAN-91). It carries private Jira keys, so remove or move it before the repo goes public.

## What sets the shape

- **You review and merge everything.** Every Phase 0 change is a tooling change, so none merges on the checker alone. Your review time is the limit, not agent time. Run at most three code lanes at once, and start with two.
- **Three source files are shared by many tickets.** `checker.py` (KAN-53, 56, 58, 94, 96), `models.py` (KAN-58, 63, 67, 68, 69) and `cli.py` (KAN-58, 60, 95, 96). Work is therefore grouped by file, not by Jira label, and each lane runs its tickets one after another.
- **All tests live in one file.** Every ticket adds tests, so every pair of branches would conflict there. New tests go in a new file per ticket.
- **Build work runs on your laptop.** The public service will not run from the HPC cluster, so nothing in Phase 0 needs the cluster as a host. The cluster checkout can push branches through a deploy key, but it has no `gh`, so pull requests from the cluster are opened on the GitHub website. The interactive tunnel shares 16 GB across every agent.
- **Claimed-done is not done.** On Dec 1, 5 of 15 tickets reported as finished did not meet their own "Done when" line. A second session checks every ticket before it closes.

## Roles

| Role | Who | Does |
| --- | --- | --- |
| Owner | You | Makes the decisions listed below, reviews, merges, closes tickets |
| Builder | One agent session per ticket | Implements one ticket on one branch and opens a pull request |
| Checker | A second session, a different agent where possible | Runs the ticket's "Done when" line on the branch, tries one way to break it, reports pass or fail |
| Researcher | A read-only session | Shortlists papers, reads prior art, drafts emails. Writes no code |

## Rules for every agent

1. One ticket, one branch (`kan-63-normalization`), one pull request, started from current `main`.
2. Edit only the files named on the ticket's "Files" line.
3. Put new tests in a new file, `tests/test_kan63_<topic>.py`. Do not edit `tests/test_checker_and_pipeline.py`.
4. Do not edit `docs/PROJECT_PLAN.md`. Put any plan note in the pull request description; the docs lane folds it in.
5. The "Done when" line is the acceptance test. Run it and paste the output in the pull request.
6. Do not merge and do not run `jira done`. Post the result with `jira log --issue KAN-nn`.
7. If the ticket leaves a decision open, stop and ask the owner.
8. Never run a contributor's `parse.py` outside the container. On the HPC cluster, follow the SLURM rules in the shared `AGENTS.md`: light work only on the tunnel, heavy work through `sbatch`, memory sized to measured use.

## Stages

```mermaid
flowchart TD
    G["Stage 0: Gate (serial): KAN-73, commit plan, KAN-75, KAN-77, KAN-76"] --> A["Lane A Stats: KAN-63, 64, 68, 67, 69, 70"]
    G --> B["Lane B Sandbox and checker: KAN-58, 60, 53, 56, 96"]
    G --> C["Lane C Separate files: KAN-59, 55, 71, 72, 61"]
    G --> D["Lane D Docs and research: KAN-86, 78, 92, 97, 95, 85"]
    H["Owner: KAN-88 pick question and four papers"] --> P["Stage 2: Pilot prep: reader tickets, KAN-94, KAN-79"]
    B --> P
    A --> Q["Stage 3: Pilot: KAN-89, then KAN-90 and KAN-91"]
    C --> Q
    P --> Q
    R["Owner: KAN-99 decisions"] --> O["Hosting lane: KAN-99 friends-test site, later KAN-100"]
```

### Stage 0: Gate (one step at a time, nothing branches before it)

| Step | Ticket | Who | Why it comes first |
| --- | --- | --- | --- |
| 1 | KAN-73 | Done Dec 1 | Author addresses were rewritten and force-pushed, and the seven schema `$id` values now use the GitHub URL. Other clones must reset to `origin/main`, not pull |
| 2 | (none) | Owner | The plan files are committed. Still to decide: where `.jira-project` lives. It is untracked, so new worktrees and clones will not have it |
| 3 | KAN-75 | One builder | Moves the demo to `examples/`, which changes the paths every test uses |
| 4 | KAN-77 | One builder | CI runs the tests on every later pull request |
| 5 | KAN-76 | Owner | Turn on branch protection once CI exists. First confirm your GitHub plan allows protected branches on a private repo |

Jira lists KAN-77 as after KAN-76, but KAN-76's "Done when" needs CI. Do KAN-77 first, then finish KAN-76.

### Stage 1: Parallel build (up to three code lanes, plus docs)

Each lane works top to bottom. Start with lanes A and B, because they hold the High tickets.

| Lane | Owns these files | Tickets, in order |
| --- | --- | --- |
| A. Stats | `models.py`, `compiler.py`, `contrast.schema.json` | KAN-63 → KAN-64 → KAN-68 → KAN-67 → KAN-69 → KAN-70 → KAN-105 |
| B. Sandbox and checker | `cli.py`, `checker.py`, `relay_note.schema.json` | KAN-58 → KAN-60 → KAN-53 → KAN-56 → KAN-96 → KAN-102 → KAN-103 → KAN-104 |
| C. Separate files | `ast_guard.py`, `sdk.py`, `verify.py`, `registry/`, `scripts/`, `hpc/a4b_sandbox.def` | KAN-59 → KAN-55 → KAN-71 → KAN-72 → KAN-61 |
| D. Docs and research | `docs/`, `CONTRIBUTING.md`, `SECURITY.md`, `.github/CODEOWNERS`, `.agents/skills/` | KAN-86, KAN-78, KAN-92 (research), then KAN-97 (after KAN-77 and 78), KAN-95, and KAN-85 last |

Merge-order notes:

- **KAN-58 crosses lanes.** It edits `cli.py`, `checker.py` and the entry point of `models.py`. Lane B does it first. Lane A's KAN-63 may be open beside it, since it edits a different function. Merge KAN-58 before Lane A starts KAN-64, and have Lane A rebase onto it.
- **KAN-95 needs `cli.py`.** Its playbook files can be written any time. Its new command waits until Lane B has finished KAN-96.
- **KAN-85 goes last.** It rewrites the plan to v4 and folds in the plan notes collected from the other tickets.

### Stage 2: Pilot prep (starts when KAN-88 is decided)

- **Reader and model tickets.** The Dec 1 dry run (`docs/dry_run_2026-12-01.md`) showed what the four papers need. Readers and staging: KAN-107 (Excel), KAN-108 (10x matrices), KAN-109 (text encoding and number coercion), KAN-118 (fetching and pinning data). Models and scales: KAN-111 (survival), KAN-112 (author summary tables), KAN-113 (data scales). Identifiers: KAN-114 (registry v1), KAN-115 (no silent drops), KAN-116 (term reconciliation), KAN-117 (complexes and processes). Checks and docs: KAN-110 (dataset defects), KAN-119 (silent skips), KAN-120 (`JOIN.md` gaps). KAN-121 is your decision on the datasets that cannot be wired as deposited. Without these, KAN-89 stalls.
- **KAN-94** (shared RNA-seq counts), in Lane B after KAN-58. The pilot's RNA-seq paper is its first case.
- **KAN-79** (private gold repo). Jira marks it Low with no links, but KAN-90 writes hidden variants there. Do it before KAN-89.

### Stage 3: Pilot (papers go to agents)

Needs KAN-88, KAN-63, KAN-64, the reader tickets, and the claim-verification tickets KAN-102, KAN-103 and KAN-105 (real papers must not be stored in the repo, and their claims need a status). The exit gate's decoy test also needs KAN-55.

1. **KAN-89, gold entries.** One builder per paper drafts the experiments, claims, adapter, contrasts and links. The four run in parallel, since each has its own folder. You review every line and sign off. Keep the gold entries in the private repo until step 3 is finished.
2. **KAN-90, corrupted variants.** One builder plants one error per variant and records the expected checker result.
3. **KAN-91, the agent test.** Give each paper to Claude Code, Codex and Antigravity in fresh sessions, with only `docs/JOIN.md`, from a checkout that does not contain the gold entries. Log failures by type, tokens and time per ticket.
4. **Exit gate.** Run the three tests in `docs/PROJECT_PLAN.md`: the checker test, the outside-biologist test and the newcomer test.

### Hosting lane

The service is hosted in two stages (see "Hosting Stages" in `docs/PROJECT_PLAN.md`).

- **Stage A, friends test, on GitHub.** KAN-77 (CI) is both a gate step and the runner for this stage. KAN-99 (the public test site) follows, once you have made its three decisions.
- **Stage B, a lab server.** KAN-100 asks the server's owners what it can run. Nothing is built for it before the answers.
- **On hold:** KAN-80, KAN-81, KAN-82, KAN-83 and KAN-84. They assume the HPC cluster hosts the sandbox. Close or rewrite them once you have decided whether the cluster keeps any role for your own runs.

The cluster checkout pushes branches with the deploy key; open the pull requests on the GitHub website.

## Owner queue, in order

| When | Ticket | What you do |
| --- | --- | --- |
| On hold | KAN-80 | Do not send the Research Computing email as drafted. The service will not run from the HPC cluster |
| Day 1 | KAN-93 | Email the library about text-mining terms |
| Day 1 | KAN-74 | Choose the data licence |
| Day 1 | KAN-76 | Confirm branch protection is available on your GitHub plan |
| Week 1 | KAN-88 | Choose the pilot question and four papers. A researcher session can shortlist candidates first |
| Week 1 | KAN-56 | Decide: hard block below 3 per group, or merge as descriptive only |
| Week 1 | KAN-55 | Decide the decoy design: (a) secret per-verifier seed, or (b) blind re-extraction |
| Decided (2026-12-04) | KAN-96 | `NEEDS_R_RDS_CONVERTER` folds into `UNSUPPORTED_FORMAT_OR_REPO` with `verified_facts` (`file_ext`, `repo_domain`, `sample_url`) |
| When reached | KAN-94 | Choose the default counts resource per species |
| Before the pilot | KAN-79 | Create the private gold repo |
| Before the friends test | KAN-99 | Decide which public repo serves the site, what is published, and how friends submit |
| Before Stage B | KAN-100 | Ask the lab server's owners what it can run |
| On hold | KAN-83 | Storage layout and backup, once the hosts are settled |

## Brief to give each builder

```text
You are working on Jira ticket KAN-<nn> in the agents_for_biology repo.

1. Read the ticket: `jira show KAN-<nn>`. Read docs/AGENT_WORK_PLAN.md, "Rules for every agent".
2. Branch from current main: kan-<nn>-<short-topic>.
3. Edit only the files on the ticket's "Files" line. Put tests in a new file, tests/test_kan<nn>_<topic>.py.
4. The ticket's "Done when" line is the acceptance test. Run it, and run the full test suite.
5. Open a pull request. Paste the "Done when" output. Add a "Plan note" section if the plan needs a change.
6. Post the result: `jira log --issue KAN-<nn> "<what was done; result; files; next step>"`.
7. Do not merge. Do not run `jira done`. If the ticket leaves a decision open, stop and ask me.
```

Brief for the checker: "Check out the branch for KAN-<nn>. Do not read the builder's summary first. Run the ticket's 'Done when' line yourself, try one input that should break it, and report pass or fail with the output on the pull request."

## How to start

1. Send the library email (KAN-93). The Research Computing email (KAN-80) is on hold.
2. Reset every other clone to `origin/main` (KAN-73 rewrote the history on Dec 1), and set the git email there.
3. Start one builder on KAN-75. When it is merged, start one on KAN-77. Then finish KAN-76.
4. Start a researcher on the KAN-88 shortlist and on KAN-92. These touch no code, so they can run during the gate.
5. Open Lane A on KAN-63 and Lane B on KAN-58, each with a checker session behind it.
6. Add Lane C and Lane D when two lanes feel comfortable to review.

## Suggested Jira changes (not made)

- Create reader and survival-model tickets once KAN-88 is decided.
- Raise KAN-79 from Low, and mark KAN-90 as after KAN-79.
- Swap the order of KAN-76 and KAN-77, or split branch protection out of KAN-76.
