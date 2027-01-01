# Answerable

**AI code review for GitHub pull requests, with a reply check that can keep a
pull request from merging until every finding is resolved, or answered as fixed,
disputed or tracked.** The check holds the merge once you
[make it required](#make-the-checks-required). Answerable reads a PR's diff, asks
Claude (via the [Claude Agent SDK](https://pypi.org/project/claude-agent-sdk/))
for a structured review, and posts the findings as inline review comments.

To answer a finding, someone with write access resolves its thread or replies
`fixed in <commit>`, `disputed: <reason>` or `tracked in #<issue>`. "ok" or a
question isn't an answer. The check reads the words, not the code: it doesn't
check that the commit fixes the bug. The next review does
[check a dispute's reason](docs/REFERENCE.md#disputed-threads). See
[what counts as answered](docs/REFERENCE.md#what-counts-as-answered).

Upgrading from 0.3.0, 0.2.x or earlier?
[Replies that used to count may not](docs/REFERENCE.md#upgrading).

[![CI](https://github.com/thomas-sodon/answerable-ai-review/actions/workflows/ci.yml/badge.svg)](https://github.com/thomas-sodon/answerable-ai-review/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)

![A pull request thread: Answerable reports that a config change would publish releases automatically and suggests a one-line fix; the reply says the suggestion was applied.](docs/images/finding-and-fix.png)

*A real finding on [this repository's own pull request](https://github.com/thomas-sodon/answerable-ai-review/pull/15#discussion_r4846963934),
with its suggested fix. Claude Code wrote the reply and applied the fix.*

## Quickstart (GitHub Action)

1. Add an `ANTHROPIC_API_KEY` (or a `CLAUDE_CODE_OAUTH_TOKEN`) as a repository
   secret.
2. Commit these two files to your default branch. The first reviews each push
   and then runs the reply check:

```yaml
# .github/workflows/ai-review.yml
name: AI review
on:
  pull_request:

jobs:
  review:
    # Fork pull requests get no secrets, so they can't be reviewed.
    if: github.event.pull_request.head.repo.full_name == github.repository
    runs-on: ubuntu-latest
    permissions:
      contents: write       # resolving a fixed thread needs it; nothing is pushed
      pull-requests: write
      issues: write
    steps:
      - uses: actions/checkout@v5
        with:
          ref: ${{ github.event.pull_request.head.sha }}
          persist-credentials: false
      - uses: thomas-sodon/answerable-ai-review@v0
        continue-on-error: true
        with:
          anthropic-api-key: ${{ secrets.ANTHROPIC_API_KEY }}
          # or: claude-code-oauth-token: ${{ secrets.CLAUDE_CODE_OAUTH_TOKEN }}
      # Findings are held by the replies job. Fail here only if the review, or a
      # pass after it, broke, or the fix check left a dispute unchecked past the
      # permission budget.
      - run: >-
          jq -e '(.outcome == "passed" or .failure_reason == "findings")
          and (.unusable_passes // [] | length == 0)'
          "$RUNNER_TEMP/answerable-run-review.json"

  # Fails while any finding is neither resolved nor answered. Makes no Claude call.
  replies:
    needs: review
    if: ${{ !cancelled() }}
    runs-on: ubuntu-latest
    permissions:
      contents: read
      pull-requests: read
    steps:
      - uses: thomas-sodon/answerable-ai-review@v0
        with:
          mode: replies
```

   The second re-runs only the `replies` job when someone answers a finding, so
   an answer doesn't pay for another review:

```yaml
# .github/workflows/ai-review-answers.yml
name: AI review answers
on:
  pull_request_review_comment:
    types: [created, edited, deleted]
  issue_comment:
    types: [created, edited, deleted]

permissions:
  actions: write          # re-runs the replies job
  contents: read
  pull-requests: read

jobs:
  recheck:
    # Only these people can start it, because it holds an actions: write token.
    if: >-
      (github.event.pull_request.head.repo.full_name == github.repository ||
       (github.event.issue.pull_request && contains(toJSON(github.event), 'answerable:overflow-ack'))) &&
      (contains(fromJSON('["OWNER","MEMBER","COLLABORATOR"]'), github.event.comment.author_association) ||
       github.event.comment.user.login == (github.event.pull_request.user.login || github.event.issue.user.login))
    runs-on: ubuntu-latest
    timeout-minutes: 45
    concurrency:
      group: ai-review-answers-${{ github.event.pull_request.number || github.event.issue.number || github.ref }}
      cancel-in-progress: true
    steps:
      - env:
          GH_TOKEN: ${{ github.token }}
          GH_REPO: ${{ github.repository }}
          PR: ${{ github.event.pull_request.number || github.event.issue.number }}
        run: |
          set -euo pipefail
          info="$(gh pr view "$PR" --json headRefOid,isCrossRepository --jq '"\(.headRefOid) \(.isCrossRepository)"')"
          read -r sha fork <<< "$info"
          [ "$fork" = "false" ] || exit 0
          # A job can be re-run only once its whole run has finished.
          for _ in $(seq 120); do
            info="$(gh run list --workflow ai-review.yml --event pull_request --commit "$sha" --limit 1 --json databaseId,status --jq '.[0] | "\(.databaseId) \(.status)"')"
            read -r run state <<< "$info"
            [ "$run" != "null" ] || exit 0
            [ "$state" != "completed" ] || break
            sleep 20
          done
          if [ "$state" != "completed" ]; then
            echo "::error::The AI review run is still going. Re-run this job once it finishes."
            exit 1
          fi
          job="$(gh run view "$run" --json jobs --jq '.jobs[] | select(.name == "replies") | .databaseId')"
          if [ -z "$job" ]; then
            echo "::error::The AI review run has no replies job to re-run."
            exit 1
          fi
          gh api -X POST "repos/$GH_REPO/actions/jobs/$job/rerun" --silent
```

3. Open a pull request. Findings appear as inline review comments, and `replies`
   fails until each one is resolved or answered. Its log says for each finding
   why a reply didn't count and which words would; annotations show the first
   few.
4. [Make the checks required](#make-the-checks-required). Until you do, a
   failing check doesn't stop anyone from merging.

Only an answer from someone with write access counts. If a bot answers findings
for you, name it in [`trusted-bots`](docs/REFERENCE.md#who-can-answer).

A comment re-runs `replies` when GitHub marks it as from the repository's owner, a member or a collaborator,
or when it is from the pull request's author; otherwise, on a public repository,
any passer-by could use up the re-runs. Resolving a thread starts no workflow,
and neither may an answer from someone whose organization membership is private.
To count those, open the failed run and choose **Re-run failed jobs**; while
`review` is green that re-runs only `replies`. GitHub allows
[50 re-runs of a run, within 30 days](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/re-run-workflows-and-jobs);
after that, push a commit.

Every run also does these, with no setting:

- It reads `answerable.toml` from your default branch, never from the pull
  request, so the job needs `contents: read`. `config: off` reads none.
- It reads `REVIEW.md` (else `.github/answerable/REVIEW.md`) and
  `.github/answerable/learnings.md` from the default branch as the team's
  [instructions](docs/REFERENCE.md#team-instructions-and-context). One over
  20 KB or not text is left out with a warning; one a setting names, even by
  its default name, stops the run instead. `instructions-file: off` and
  `learnings-file: off` read none, as does `config: off`.
- It stops before any Claude session when credentials are readable in the
  checkout, such as the token `actions/checkout` leaves in `.git/config`.
  Hence `persist-credentials: false`.
- It cleans what the model writes before posting it, and posts the review
  against the commit it read.
- It leaves lockfiles, and generated or minified files that look like it, out
  of the review, and the review names every file it did not read. That warns;
  it fails only with `fail-on-incomplete: true`.
- A pull request GitHub refuses to diff as too large (over 300 files or
  20,000 lines), which 0.3.0 and earlier failed, is reviewed from its list of
  changed files; a file GitHub gives no patch for is not reviewed, and when
  none has one, no review runs and the check passes with a warning. Set
  `fail-on-incomplete: true` to fail it, as 0.3.0 did.
- It writes a [job summary](docs/REFERENCE.md#job-summary) and sets
  [step outputs](docs/REFERENCE.md#action-outputs).
- Nothing the PR's author wrote can keep a finding from being posted.
  Answerable's own threads and *Additional findings* lines, `ai-review`
  issues Answerable or a person with write access opened, a `tracked in`
  reply by one of them or a trusted bot, and feedback by a person with write
  access can (fewer of them a bug, and anyone else's feedback a finding that
  doesn't fail the check); see the [Security model](#security-model).
- `mode: replies` also fails while another open pull request at the same head
  commit has a blocking unanswered finding, and while a pull request from a
  fork and one from your repository are open at the same head commit. That
  relies on the replies check running for the fork's pull request too, in a
  job of its own, as the quickstart's `replies` job does (*Pull requests from
  forks* under [Workflow recipes](#workflow-recipes)).

### Make the checks required

First get both checks to pass on one pull request: GitHub expects a required
check to have
[passed in the repository in the last seven days](https://docs.github.com/en/pull-requests/collaborating-with-pull-requests/collaborating-on-repositories-with-code-quality-features/troubleshooting-required-status-checks).
Then use one of these, as a repository admin:

- **Branch protection:** go to **Settings > Branches**, and add a classic branch
  protection rule for your default branch or edit the one it has. Select
  **Require status checks to pass before merging**, then search for and select
  `review` and `replies`.
- **Ruleset:** go to **Settings > Rulesets**, choose **New ruleset > New branch
  ruleset**, and set its enforcement status to **Active**. Add your default
  branch as a target, select the rule that requires status checks to pass, and
  add `review` and `replies` with the plus button.

`review` fails when the review, or one of the passes after it, broke, and
`replies` when a finding is neither resolved nor answered. What happens on some
pull requests may surprise you:

- **From a fork:** GitHub gives them no secrets, so `review` is skipped, which
  counts as success, and `replies` finds nothing and passes. Both checks are
  green and nothing was reviewed, so have a person review those. While a pull
  request from your repository is open at the same head commit, `replies`
  fails on both instead (*Pull requests from forks* under
  [Workflow recipes](#workflow-recipes)).
- **From Dependabot:** they don't get your Actions secrets either, so `review`
  fails unless you also add the key as a
  [Dependabot secret](https://docs.github.com/en/code-security/dependabot/troubleshooting-dependabot/troubleshooting-dependabot-on-github-actions#accessing-secrets).
- **In GitHub's merge queue:** add `merge_group:` to the first workflow's
  `on:`. There `review` is skipped and `replies` checks the pull request the
  queue names, with no Claude credential (*Merge queue* under
  [Workflow recipes](#workflow-recipes)).

The examples use the moving `@v0` tag for brevity; pin a full commit SHA in
your own workflows (see [Security model](#security-model)). All action
inputs are listed in [docs/REFERENCE.md](docs/REFERENCE.md#github-action-inputs).
Settings can also go in `answerable.toml` on your default branch; see
[Configuration](docs/REFERENCE.md#configuration). To choose the model or cap
turns, cost and time per run, see
[Models, effort and caps](docs/REFERENCE.md#models-effort-and-caps). Amazon
Bedrock, Google Vertex AI, Microsoft Foundry and LLM gateways are covered in
[Providers and gateways](docs/REFERENCE.md#providers-and-gateways), and GitHub
Enterprise Server in [its own section](docs/REFERENCE.md#github-enterprise-server).

## Workflow recipes

Each recipe is a change to the quickstart workflow.

**One review per pull request at a time.** A newer push cancels the older
review. A `merge_group` event names no pull request, so there the group falls
back to the queue branch, and merge queue entries never cancel each other:

```yaml
jobs:
  review:
    concurrency:
      group: answerable-review-${{ github.event.pull_request.number || github.ref }}
      cancel-in-progress: true
```

**Review only once CI passes.** Put the review in your CI workflow, after the
jobs it waits for. When one of them fails, the review is skipped, and a
skipped job passes a required check, so make each of them a required check
too. A `push` event names no pull request, and the step fails there, so run
the review only for pull requests and the merge queue, and run the workflow on
`push` only for your default branch:

```yaml
on:
  push:
    branches: [main]    # your default branch, and no other branch or tag
  pull_request:
  merge_group:

jobs:
  test:
    # ...
  review:
    needs: test
    if: github.event_name == 'pull_request' || github.event_name == 'merge_group'
```

That `if:` names no status function such as `always()`, so the review still
waits for `test` to pass. A replies job in the same workflow needs the same two
events in its `if:`. Keep `push` to the default branch, and add no other event
that can run the workflow on a pull request's head commit, such as
`pull_request_target`: a job its `if:` skips passes a required check, and
branch protection reads only the newest run of a workflow on a commit. A push
of that commit to another branch, or a tag on it, would start a newer run whose
skipped `review` and `replies` pass, and the pull request's failing ones would
no longer count. If your CI must also run on those, leave `review` and
`replies` out of it and keep them in the quickstart's workflow, which has no
`push` trigger.

**Run the gate even when the review fails.** The quickstart's replies job
runs after the review, so threads the review just resolved count as answered,
and runs when the review failed or was skipped too. With *One review per pull
request at a time*, skip it only when a newer push cancelled the review:

```yaml
  replies:
    needs: review
    if: ${{ !cancelled() && needs.review.result != 'cancelled' }}
    runs-on: ubuntu-latest
    permissions:
      contents: read
      pull-requests: read
    steps:
      - uses: thomas-sodon/answerable-ai-review@v0
        with:
          mode: replies
```

**Make the checks required.** As in
[Make the checks required](#make-the-checks-required) above, require `review`
and `replies` (the job names), and also every job `review` needs, each with
*GitHub Actions* (app ID 15368) as its source, so no other app or commit
status can stand in for them. A pull request runs the
workflow files it changes, so also require a code owner's review for
`.github/workflows/` (a `CODEOWNERS` line) or block changes to it in the
ruleset. A check belongs to a commit, and GitHub counts only the newest run
of a workflow on it, so for a pull request whose head commit is another's
head too, any other pull request's review at the same head commit (passed,
skipped, carried forward or error-allowed) stands in for its `review` check,
though it read another diff. Don't keep two open pull requests at one head
commit, such as a hotfix branch opened into both `main` and `develop`: add a
commit to one of them so the heads differ ([Same head
commit](docs/REFERENCE.md#gate-policy)).

**Skip rules need the right events.** A skipped review passes until the
workflow runs again, so add the `pull_request` types the rules you use need
([Skipping a review](docs/REFERENCE.md#skipping-a-review)):

```yaml
on:
  pull_request:
    types: [opened, synchronize, reopened, ready_for_review, labeled, unlabeled, edited]
```

**Comment commands.** `/answerable review` and `/answerable recheck` re-run
the checks; they need a workflow on `issue_comment` with `mode: command`
([Comment commands](docs/REFERENCE.md#comment-commands)).

**Merge queue.** Add `merge_group:` to the `on:` of the workflow with the
replies job. In the queue, every mode runs the replies check, with no Claude
credential ([Merge queue](docs/REFERENCE.md#merge-queue)). Keep the queue's
*Only merge non-failing pull requests* setting on: each entry's check audits
only its own pull request.

**Pull requests from forks.** They get no repository secrets and a read-only
token, so the quickstart skips the review there, and keeps the replies job,
which needs neither:

```yaml
  review:
    if: github.event.pull_request.head.repo.full_name == github.repository
```

This recipe needs the replies check in a job of its own, as the quickstart
has it: the replies job of *Run the gate even when the review fails* above,
required as `replies` (*Make the checks required*), whose `if:` still runs it
when `review` is skipped. An `if:` on a job that is false skips every step of
it, so a `mode: replies` step in the `review` job, as in the quickstart of
0.2.0 and earlier, is skipped with it: nothing would run for a fork's pull
request, and its skipped `review` would pass that check for every pull
request at its head commit, with nothing failing there.

The replies job still runs. With no review there are no findings, so it
passes: review a fork's pull request yourself. A skipped job passes its check
too, and GitHub counts only the newest run of a workflow on a commit, so the
fork's skipped review also passes the `review` check of any other pull request
at the same head commit. So the replies check of a fork's pull request fails
(result `withheld`) while a pull request from your repository is open at its
head commit, and so does the replies check of that pull request, the same
check on the same commit, whichever event runs it. Closing the fork's pull
request, or a push to it, does not restore the `review` check on that commit:
it stays the fork's skipped one, and the replies check can't tell. Before you
merge your pull request, push a commit to it, or re-run its own review job
from the Actions tab; a replies-only run, `/answerable recheck` and
`/answerable review` (which takes the newest `review` check on the commit, the
fork's) do not restore it. Don't open a pull request from your repository at a
fork's head commit (to review it with secrets, say) while the fork's is open:
add a commit so the heads differ. Anyone who can open a pull request, with no
rights in the repository, can also open one from a fork at your pull request's
head commit, and it fails your replies check the same way whether or not its
workflow ran at that commit (it may wait for your approval, or target a branch
the workflow doesn't run on): the replies job doesn't read the commit's other
checks. Close that pull request (block the user if it happens again), then get
a fresh replies run: re-run your pull request's replies job, or push a commit
to it. If the fork's workflow did run at that commit, restore your `review`
check as above too.

**Sign the markers.** Set `marker-key` from a secret in both jobs. It signs the
hidden marker on each review, which lets a review on an unchanged diff carry
the last verdict forward without a Claude session
([Trust and markers](docs/REFERENCE.md#trust-and-markers)):

```yaml
        with:
          marker-key: ${{ secrets.ANSWERABLE_MARKER_KEY }}
```

`tamper-check: fail`, which fails the gate when someone else edits
Answerable's reviews or comments, or deletes inline comments or overflow
findings from one of its reviews, works with or without it.

**Post under your own app.** Answerable trusts only what its own account
wrote, and that account is the one the job's token belongs to. If the review
job passes a `github-token` (from an app token step, say), pass the same one
to the replies job. Otherwise the replies check reads no finding's severity
or pre-existing mark, so every unanswered finding blocks at every `fail-on`
(it warns when this happens)
([Trust and markers](docs/REFERENCE.md#trust-and-markers)):

```yaml
        with:
          github-token: ${{ steps.app-token.outputs.token }}  # the same in both jobs
```

**Upload findings to code scanning.** Write a SARIF file and upload it; the
job needs `security-events: write` (and `actions: read` in a private repository)
([The SARIF file](docs/REFERENCE.md#the-sarif-file)):

```yaml
      - id: review
        uses: thomas-sodon/answerable-ai-review@v0
        with:
          anthropic-api-key: ${{ secrets.ANTHROPIC_API_KEY }}
          sarif-file: ${{ runner.temp }}/answerable.sarif
      - if: always() && steps.review.outputs.sarif-file-path != ''
        uses: github/codeql-action/upload-sarif@v4
        with:
          sarif_file: ${{ steps.review.outputs.sarif-file-path }}
          category: answerable
```

`debug-transcript-dir` writes each Claude session's messages, which hold your
code and the pull request's text: never upload them from a pull request run
on a public repository ([Session transcripts](docs/REFERENCE.md#session-transcripts)).

## How it works

- **Fetch:** reads the PR diff and metadata through the `gh` CLI, truncated to a
  configurable size and file count — or, with `--max-shards`, reviewed in parts.
  Lockfiles, and generated or minified files that carry the signs of one, are
  left out; `include-paths` and `exclude-paths` narrow it further, and
  [files left out or cut short are named](docs/REFERENCE.md#files-not-fully-reviewed)
  in the log, an annotation, the job summary and any review it posts. See
  [Diff scope](docs/REFERENCE.md#diff-scope). Drafts, labels, base branches
  and bot authors can [skip the review](docs/REFERENCE.md#skipping-a-review).
- **Review:** sends the diff to Claude with read-only `Read`/`Glob`/`Grep`
  tools in the checked-out repository, so the model can look at surrounding
  code. Each finding has a severity (`bug`, `suggestion` or `nit`) and a
  category, and says when its defect was already there before the PR. Your team's
  rules can go in `review-instructions`, a `REVIEW.md` on the default branch,
  per-path instructions, `exclusions` and a learnings file of known
  non-defects; see
  [Team instructions and context](docs/REFERENCE.md#team-instructions-and-context).
- **Verify:** a second, fresh Claude session — sharing none of the reviewer's
  context — gets the diff and the findings as bare claims and tries to
  disprove each one with the same read-only tools. Findings it refutes are
  dropped; a real defect the reviewer described wrongly (wrong line, severity
  or cause) is replaced by the verifier's corrected finding; anything it cannot
  disprove (or any verification failure) keeps the finding. It says how sure
  it is, and judges each suggested fix on its own. Turn it off with
  `verify-findings: false`.
- **Noise control:** `min-severity`, `min-confidence`, `ignore-categories`,
  `pre-existing` and `max-findings` hold back findings you don't want posted,
  and `profile: quiet` sets several at once. Bugs are never held back by
  confidence, category or the cap. See
  [Findings and noise](docs/REFERENCE.md#findings-and-noise).
- **Dedupe against existing feedback:** another fresh session compares the
  surviving findings with everything already on the PR — inline threads, review
  summaries and conversation comments, whether from people, other bots or
  agents, or earlier Answerable runs, resolved or not — and drops a finding
  that repeats feedback that may hold it back: a bug, only Answerable's own
  finding threads or a thread Answerable linked to an issue; a finding that fails the
  check, also Answerable's own *Additional findings* lines that fail it and
  feedback by a person with write access who isn't the PR's author; a
  finding that doesn't, any feedback. Other repeats are posted (see
  [Dedupe](docs/REFERENCE.md#dedupe-against-existing-feedback)). What the
  PR's author wrote is context only and never makes a finding a duplicate.
  A bug that repeats a *resolved* thread is still broken, so instead of
  being dropped it reopens that thread when the thread is Answerable's own,
  and is posted otherwise (see below). When unsure, it keeps the finding.
  The session's match is never trusted on its own: a last check posts any
  finding that fails the check whose match is not at its place or no longer
  gates it (see [The hold audit](docs/REFERENCE.md#the-hold-audit)).
  Turn it off with `dedupe-findings: false`.
- **Resolve what was fixed:** another fresh session reads the reviewer's open
  threads against the current code and resolves each one whose defect is gone,
  replying with the evidence. A finding about the pull request's description is
  [checked against that text](docs/REFERENCE.md#findings-about-the-description),
  which can never close a bug. A thread that a finding from this run matches is
  never resolved as fixed, and when the session is unsure the thread stays open. If you
  disputed a finding, it checks your reason: it resolves the thread if you are
  right, and replies if the code contradicts you. Turn it off with `resolve-fixed-threads: false`.
- **De-duplicate:** skips a finding that one of Answerable's own threads
  already raises under the same title near the same line, and drops one that
  an open issue labelled `ai-review`, opened by Answerable or by a person with
  write access who isn't the PR's author, tracks: it names the file and has
  the same title, and, when a person opened it, holds two words of that title
  that aren't words of the file's path. It replies on and unresolves its own
  resolved thread whose bug is still there, unless a dispute it accepted keeps
  it shut, or a `tracked in` reply does: Answerable's own *Tracked in #N*, or
  one by someone else who can answer (not the PR's author) that nobody else
  edited, posted after Answerable's latest *defect persists* reply there (see
  [Issue links](docs/REFERENCE.md#issue-links)). It says the same on its own
  outdated thread, unless such a reply is there. It opens an `ai-review`
  issue when the last reply on its own open thread (or one that someone who
  can't answer resolved since), by someone who can answer, starts with
  *Could not prove this defect* (or *bug*), the
  [dispute check](docs/REFERENCE.md#disputed-threads) left it standing, and a later
  review finds it again under the same title, or when someone who can answer
  resolved its thread over *Dispute not accepted*.
  Other replies, such as "disputed: by design", don't open one. A bug that
  matches a thread someone else started is posted as a new finding: that
  thread's author could delete it.
- **Post and gate:** posts one review (inline comments, plus an *Additional
  findings* list for findings that cannot be anchored to a diff line) and exits non-zero when anything
  new was posted. A separate reply-coverage mode (`mode: replies`) makes no
  Claude call and fails while any finding is neither resolved nor answered,
  or while another open pull request at the same head commit has one.
  `fail-on: bug` fails only on bugs, `observe: true` reports without failing,
  `on-error: warn` passes a review that could not run for want of a
  credential or because GitHub was down, and `resolvers` and `trusted-bots`
  decide what counts as an answer. See [Gate policy](docs/REFERENCE.md#gate-policy).
- **Report:** writes a [job summary](docs/REFERENCE.md#job-summary) and sets
  [step outputs](docs/REFERENCE.md#action-outputs) such as `result` and
  `blocking-count`. On request it also writes a findings file (every finding
  and what became of it), a SARIF file for code scanning, and session
  transcripts for debugging. See [Exports](docs/REFERENCE.md#exports).
- **Skip what was already reviewed:** with `marker-key` set, a review run on a
  diff that the last complete, signed review already covered (same title
  and description, same settings, same merge base, no thread someone else resolved or that was resolved
  after it, no dispute left to check, no finding left to an open issue)
  starts no Claude session and
  passes as `carried-forward`; `full-review: true` turns that off. See
  [Carrying a verdict forward](docs/REFERENCE.md#carrying-a-verdict-forward).
- **Comment commands:** in a `mode: command` workflow on `issue_comment`,
  people with push access can write `/answerable review` (re-run the review
  check), `/answerable recheck` (re-run the replies check) or
  `/answerable help`. See [Comment commands](docs/REFERENCE.md#comment-commands).
- **Merge queue:** on a `merge_group` event the action runs the replies check
  for the queued pull request, with no Claude credential. See
  [Merge queue](docs/REFERENCE.md#merge-queue).

## Security model

- **What the model can do.** Every Claude session gets three tools, `Read`,
  `Glob` and `Grep`. There is no shell, write, web, subagent or MCP tool, and
  if a session calls any other tool the run fails (but for
  [one harmless exception](docs/REFERENCE.md#claude-sessions)). Versions up to 0.1.4 only
  pre-approved those three and left the rest available, so Claude could also
  use others, such as read-only shell commands, and read files anywhere on the
  runner. Fetching the PR, posting comments and opening issues are done by the
  tool's own Python code through the `gh` CLI.
- **What the model can read.** Files inside the directory the action runs in,
  normally your checkout. Reads outside it are refused, including through a
  symlink in the repository, and so is a file path written as `@/path` in the
  PR text or diff. This is Claude Code's own permission check, not an operating
  system sandbox. Everything inside the checkout is readable, so the run
  refuses to start when it finds credentials there: a token that
  `actions/checkout` left in the `.git/config` of the checkout or of another
  checkout inside it (hence `persist-credentials: false`), a git URL with a
  token or password in it, a `gha-creds-*.json` file, or a file that `GOOGLE_APPLICATION_CREDENTIALS` or
  `AWS_SHARED_CREDENTIALS_FILE` points at
  ([details](docs/REFERENCE.md#claude-sessions)). Some of Claude Code's own
  files are readable too: its session files for this directory, task, team and
  agent-memory files from any project, and its temp folder. Those are empty on
  a fresh GitHub-hosted runner; on a self-hosted one,
  [give each job its own](docs/REFERENCE.md#self-hosted-runners).
- **Files in the pull request don't configure the reviewer.** User, project and
  local Claude Code settings aren't loaded, so hooks and permissions in
  `.claude/settings.json` and servers in `.mcp.json` do nothing. The action
  doesn't import Python packages from the checkout, and **`CLAUDE.md` isn't
  loaded either**. Versions up to 0.1.4 did all of these. The action ignores an
  `answerable.toml` in the checkout. It reads the one on your default branch
  instead, through the GitHub API at one commit, so a pull request's edits to
  it apply only after merge; the run shows a notice when a pull request changes
  it. The input `config: off` reads no settings file, as up to 0.2.0. See the
  reference on
  [`CLAUDE.md`](docs/REFERENCE.md#claudemd-and-claude-code-settings) and
  [`answerable.toml`](docs/REFERENCE.md#configuration).
- **The pull request's text is data, not instructions.** Its title,
  description, diff, comments and linked issues reach the model only after
  your instructions, inside tags with a random name for each run, and with
  hidden characters and HTML comments removed (in the diff, hidden characters
  are shown instead). Review instructions come only from your settings and the
  default branch. See
  [Data from the pull request](docs/REFERENCE.md#data-from-the-pull-request).
- **What the model writes is cleaned before it is posted.** HTML, comments,
  images, mentions, `/commands` and credentials are removed or shown as code,
  and links stay only to your GitHub host (and hosts you list in
  `allowed-link-domains`). Every body fits GitHub's size limit, and a review is
  posted against the commit it reviewed, so a push during the run can't move
  its comments onto code nobody reviewed. Changes to workflows, lockfiles,
  `CODEOWNERS` and other [sensitive paths](docs/REFERENCE.md#sensitive-paths)
  get one warning, and never a one-click suggestion. Log lines can't be read as
  workflow commands. See [Output safety](docs/REFERENCE.md#output-safety).
- **The PR's author can't hold back a finding.** A finding is held back only
  by Answerable's own threads, an `ai-review` issue Answerable or a person
  with write access opened, a `tracked in` reply by one of them or a trusted
  bot, or feedback the dedupe session finds it repeats: an *Additional
  findings* line of Answerable's that fails the check too, or feedback by a
  person with write access; a bug, only by Answerable's own threads (a
  `tracked in` reply on one of them holds it once posted after Answerable's
  latest *defect persists* reply there) or a thread Answerable linked to an
  issue. A finding that doesn't fail the check (below `fail-on`) is also
  held back by anyone else's feedback it repeats. None of them counts when
  the PR's author wrote it or someone else edited it. Before posting, one
  last check re-reads every finding that fails the check and that a step
  held back, from GitHub's data and Answerable's own records only: a thread
  must be at the finding's place and still gate it, an issue must be one
  this run matched or filed for it, and anything else is posted after all
  ([The hold audit](docs/REFERENCE.md#the-hold-audit)). Answerable reads every
  page of what it decides on, and fails rather than act on part. Give it its own
  identity (the default `github-token` is fine), the same in the review and
  replies jobs: if it posts as the PR's author, nothing on the PR holds back
  a finding. Each review carries a hidden
  marker; set `marker-key` from a secret to sign it, and `tamper-check: fail`
  to fail `mode: replies` when someone else edits Answerable's reviews or
  comments, or deletes inline comments or overflow findings from one of its
  reviews (a deleted reply on a thread is not noticed). See
  [Trust and markers](docs/REFERENCE.md#trust-and-markers).
- **What this doesn't prevent.** The PR's text can still try to talk the model
  into missing a defect or posting a misleading comment, and files past the
  [size limits](docs/REFERENCE.md#files-not-fully-reviewed) aren't reviewed
  (the run names them, and doesn't fail for it unless
  `fail-on-incomplete: true`). Someone who can
  change the workflow file can change or remove the review and the reply check.
  Treat it as a check
  on the code, not as protection against a malicious author.
- **Credentials stay in the environment.** The action passes your Anthropic
  credential and the GitHub token to the reviewer only as environment variables
  (`ANTHROPIC_API_KEY` / `CLAUDE_CODE_OAUTH_TOKEN`, `GH_TOKEN`). Empty
  credentials are unset rather than passed as blanks, and `mode: replies`
  needs no Anthropic credential at all.
- **Least-privilege GitHub token.** The job needs `pull-requests: write` (to
  post reviews and reply on threads), `contents: write` (GitHub refuses to
  resolve or unresolve a review thread for a token without it, even with
  `pull-requests: write`; the reviewer never pushes) and `issues: write` (only
  for the disputed-finding escalation). With `contents: read` the review still
  runs, but fixed threads stay open and the run logs a warning. It uses the
  workflow's `github.token` by default; check out with
  `persist-credentials: false` so the write-capable token stays out of git
  config. `mode: replies` needs only `contents: read` and `pull-requests: read`.
  Every mode needs `contents: read` to read `answerable.toml` from the default
  branch; without it the run stops.
- **Pin what holds your secret.** Because the action receives an Anthropic
  credential, pin it to a full commit SHA
  (`uses: thomas-sodon/answerable-ai-review@<commit-sha>`) so a later change to
  `main` cannot run with your secret unreviewed. The action pins
  `actions/setup-python` to a commit, and installs the Claude Agent SDK, the
  Claude Code CLI it bundles, their dependencies and the setuptools that builds
  the reviewer at the exact versions in `constraints.txt`, so a new release of
  any of them reaches your workflow only with a new version of the action. The
  Python interpreter and its pip follow `python-version`: the default `3.14`
  takes the newest 3.14 release, so give a full version such as `3.14.2` to
  fix them too.
- **What leaves your runner.** The PR title, description and diff (and any file
  the model reads) are sent to Anthropic for the review. Pull requests from
  forks do not receive repository secrets, so the review step cannot run there.

## Command line

Requires Python 3.11+ and an authenticated [GitHub CLI](https://cli.github.com/)
(`gh auth login`, or `GH_TOKEN` in the environment).

```bash
pip install "git+https://github.com/thomas-sodon/answerable-ai-review.git"
answerable --repo owner/repo --pr 42 --dry-run   # print findings, post nothing
answerable --repo owner/repo --pr 42             # review and post
answerable --local                               # review this branch before opening a PR
answerable --local --uncommitted --json          # review the working tree, print JSON
```

`--local` reviews the git repository you run it in and needs only a Claude
credential: nothing is read from or posted to GitHub. See
[Local review](docs/REFERENCE.md#local-review).

Options, exit codes, the reply-coverage rules (markers and verdict phrases)
and configuration via `answerable.toml` or environment variables are
documented in [docs/REFERENCE.md](docs/REFERENCE.md).
[docs/COMPETITOR-FEATURES.md](docs/COMPETITOR-FEATURES.md) lists features of
other review tools and what Answerable does about each.

## Development

```bash
git clone https://github.com/thomas-sodon/answerable-ai-review.git
cd answerable-ai-review
pip install -e ".[dev]"
ruff check src/ tests/
mypy src/
pytest
```

Tests mock the Claude SDK and the `gh` CLI. The exception is
`tests/test_isolation.py`, which runs the Claude Code CLI bundled with the SDK
against a stand-in API on 127.0.0.1. No test calls the Claude API.

### Releasing

Releases are automated with [release-please](https://github.com/googleapis/release-please).
PR titles must be [Conventional Commits](https://www.conventionalcommits.org/)
(a CI check enforces this), because Mergify squash-merges with the PR title as
the commit message:

| Title | Release |
|---|---|
| `fix: ...` | patch |
| `feat: ...` | patch while the version is 0.x, minor from 1.0 |
| `feat!: ...` or `fix!: ...` | minor while 0.x, major from 1.0 |
| `ci:`, `docs:`, `chore:`, `test:`, `refactor:`, ... | none |

release-please keeps a release PR open that bumps the version and
`CHANGELOG.md`. Merging it publishes the GitHub release and moves the `v0` tag.
The workflow needs a `RELEASE_TOKEN` secret with contents, workflows, pull
requests and issues write access.

## Support & hire

If this project saves you time, you can support its maintenance:

- **[Support my open-source AI tools](https://buy.stripe.com/6oUaEQ2Rq0dScUyerDebu00)**: pay what you want, from $1.

Want help putting AI review and agents to work on your own code?

- **[AI pull request review, set up on your repo, from $40](https://www.upwork.com/services/product/development-it-ai-code-review-on-your-github-pull-requests-with-claude-set-up-and-tested-2131489827983511439)**: I add
  this action to your GitHub repository and test it on a real pull request.
- **[30-minute Claude agent consult, $49](https://thomassodon.com/#services)**: Claude Agent SDK, Claude Code
  workflows, or agent design.

Services are paid through Upwork. The support link above goes through Stripe.

## License

[MIT](LICENSE)
