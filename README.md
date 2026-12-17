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

Upgrading from 0.2.x or earlier?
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
      # pass after it, broke.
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
      group: ai-review-answers-${{ github.event.pull_request.number || github.event.issue.number }}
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
  green and nothing was reviewed, so have a person review those.
- **From Dependabot:** they don't get your Actions secrets either, so `review`
  fails unless you also add the key as a
  [Dependabot secret](https://docs.github.com/en/code-security/dependabot/troubleshooting-dependabot/troubleshooting-dependabot-on-github-actions#accessing-secrets).
- **In GitHub's merge queue:** these workflows don't cover it. Its `merge_group`
  event carries no pull request number, and the action needs one.

The examples use the moving `@v0` tag for brevity; pin a full commit SHA in
your own workflows (see [Security model](#security-model)). All action
inputs are listed in [docs/REFERENCE.md](docs/REFERENCE.md#github-action-inputs).

## How it works

- **Fetch:** reads the PR diff and metadata through the `gh` CLI, truncated to a
  configurable size and file count — or, with `--max-shards`, reviewed in parts.
  [Files left out or cut short are named](docs/REFERENCE.md#files-not-fully-reviewed)
  in the log, an annotation, the job summary and any review it posts.
- **Review:** sends the diff to Claude with read-only `Read`/`Glob`/`Grep`
  tools in the checked-out repository, so the model can look at surrounding
  code. Each finding has a severity: `bug`, `suggestion` or `nit`.
- **Verify:** a second, fresh Claude session — sharing none of the reviewer's
  context — gets the diff and the findings as bare claims and tries to
  disprove each one with the same read-only tools. Findings it refutes are
  dropped; a real defect the reviewer described wrongly (wrong line, severity
  or cause) is replaced by the verifier's corrected finding; anything it cannot
  disprove (or any verification failure) keeps the finding. Turn it off with
  `verify-findings: false`.
- **Dedupe against existing feedback:** another fresh session compares the
  surviving findings with everything already on the PR — inline threads, review
  summaries and conversation comments, whether from people, other bots or
  agents, or earlier Answerable runs, resolved or not — and drops any finding
  that repeats one. A bug that repeats a *resolved* thread is still broken, so
  instead of being dropped it reopens that thread (see below). When unsure, it
  keeps the finding. Turn it off with `dedupe-findings: false`.
- **Resolve what was fixed:** another fresh session reads the reviewer's open
  threads against the current code and resolves each one whose defect is gone,
  replying with the evidence. A thread that a finding from this run matches is
  never resolved as fixed, and when the session is unsure the thread stays open. If you
  disputed a finding, it checks your reason: it resolves the thread if you are
  right, and replies if the code contradicts you. Turn it off with `resolve-fixed-threads: false`.
- **De-duplicate:** skips a finding that an open thread already raises under the
  same title near the same line, and replies on and unresolves a resolved thread
  whose bug is still there (whoever opened the thread). An open thread started by
  a person without write access doesn't count. Drops a finding when an
  open issue labelled `ai-review` names the file and has the same title. Opens
  such an issue when the last reply on an open thread, by someone who can answer,
  starts with *Could not prove this defect* (or *bug*) and a later review finds
  it again under the same title. Other replies, such as "disputed: by design", don't open one.
- **Post and gate:** posts one review (inline comments, plus an *Additional
  findings* list for findings that cannot be anchored to a diff line) and exits non-zero when anything
  new was posted. A separate reply-coverage mode (`mode: replies`) makes no
  Claude call and fails while any finding is neither resolved nor answered.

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
  system sandbox. It doesn't cover anything inside the checkout, such as a
  token that `actions/checkout` left in `.git/config` (hence
  `persist-credentials: false`), or some of Claude Code's own files: its
  session files for this directory, task, team and agent-memory files from any
  project, and its temp folder. Those are empty on a fresh GitHub-hosted
  runner; on a self-hosted one,
  [give each job its own](docs/REFERENCE.md#self-hosted-runners).
- **Files in the pull request don't configure the reviewer.** User, project and
  local Claude Code settings aren't loaded, so hooks and permissions in
  `.claude/settings.json` and servers in `.mcp.json` do nothing. The action
  also ignores an `answerable.toml` in the checkout, and doesn't import Python
  packages from it. **`CLAUDE.md` isn't loaded either**. Versions up to 0.1.4
  did all of these. See the reference on
  [`CLAUDE.md`](docs/REFERENCE.md#claudemd-and-claude-code-settings) and
  [`answerable.toml`](docs/REFERENCE.md#configuration).
- **What this doesn't prevent.** The PR's text can still try to talk the model
  into missing a defect or posting a misleading comment, and files past the
  [size limits](docs/REFERENCE.md#files-not-fully-reviewed) aren't reviewed
  (the run names them, but
  doesn't fail for it). Someone who can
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
- **Pin what holds your secret.** Because the action receives an Anthropic
  credential, pin it to a full commit SHA
  (`uses: thomas-sodon/answerable-ai-review@<commit-sha>`) so a later change to
  `main` cannot run with your secret unreviewed.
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
```

Options, exit codes, the reply-coverage rules (markers and verdict phrases)
and configuration via `answerable.toml` or environment variables are
documented in [docs/REFERENCE.md](docs/REFERENCE.md).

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
