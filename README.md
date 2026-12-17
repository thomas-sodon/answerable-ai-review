# Answerable

**AI code review for GitHub pull requests that blocks the merge until every
finding is answered.** Answerable reads a PR's diff, asks Claude (via the
[Claude Agent SDK](https://pypi.org/project/claude-agent-sdk/)) for a structured
review, and posts the findings as inline review comments. The check fails while
new findings are unaddressed, so a PR stays blocked until someone fixes,
disputes or tracks each one.

[![CI](https://github.com/thomas-sodon/answerable-ai-review/actions/workflows/ci.yml/badge.svg)](https://github.com/thomas-sodon/answerable-ai-review/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)

<!-- demo screenshot goes here -->

## Quickstart (GitHub Action, 2 minutes)

1. Add an `ANTHROPIC_API_KEY` (or a `CLAUDE_CODE_OAUTH_TOKEN`) as a repository
   secret.
2. Commit this as `.github/workflows/ai-review.yml`:

```yaml
name: AI review
on:
  pull_request:

permissions:
  contents: write       # resolving a fixed thread needs it; nothing is pushed
  pull-requests: write
  issues: write

jobs:
  review:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v5
        with:
          ref: ${{ github.event.pull_request.head.sha }}
          persist-credentials: false
      - uses: thomas-sodon/answerable-ai-review@v0
        with:
          anthropic-api-key: ${{ secrets.ANTHROPIC_API_KEY }}
          # or: claude-code-oauth-token: ${{ secrets.CLAUDE_CODE_OAUTH_TOKEN }}
      # Optional: fail while any finding is still unanswered. Run it after the
      # review so threads the review just resolved as fixed count as answered.
      - uses: thomas-sodon/answerable-ai-review@v0
        with:
          mode: replies
```

3. Open a pull request. Findings appear as inline review comments, and the job
   fails when something new was posted.

The example uses the moving `@v0` tag for brevity; pin a full commit SHA in
your own workflows (see [Security model](#security-model)). All action
inputs are listed in [docs/REFERENCE.md](docs/REFERENCE.md#github-action-inputs).
Settings can also go in `answerable.toml` on your default branch; see
[Configuration](docs/REFERENCE.md#configuration). To choose the model or cap
turns, cost and time per run, see
[Models, effort and caps](docs/REFERENCE.md#models-effort-and-caps). Amazon
Bedrock, Google Vertex AI, Microsoft Foundry and LLM gateways are covered in
[Providers and gateways](docs/REFERENCE.md#providers-and-gateways), and GitHub
Enterprise Server in [its own section](docs/REFERENCE.md#github-enterprise-server).

## How it works

- **Fetch:** reads the PR diff and metadata through the `gh` CLI, truncated to a
  configurable size and file count — or, with `--max-shards`, reviewed in parts.
  Lockfiles, and generated or minified files that carry the signs of one, are
  left out; `include-paths` and `exclude-paths` narrow it further, and the
  posted review names the files it did not read. See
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
  agents, or earlier Answerable runs, resolved or not — and drops any finding
  that repeats one. What the PR's author wrote is context only and never
  makes a finding a duplicate. A bug that repeats a *resolved* thread is still broken, so
  instead of being dropped it reopens that thread (see below). When unsure, it
  keeps the finding. Turn it off with `dedupe-findings: false`.
- **Resolve what was fixed:** another fresh session reads the reviewer's open
  threads against the current code and resolves each one whose defect is gone,
  replying with the evidence. A thread that a finding from this run matches is
  never resolved, and when the session is unsure the thread stays open. Turn
  it off with `resolve-fixed-threads: false`.
- **De-duplicate:** drops findings already tracked by an issue that a
  maintainer or Answerable opened, or matching one of Answerable's own open
  review threads. It replies on and unresolves a resolved thread whose bug is
  still there (whoever opened the thread), says the same on its own outdated
  thread, and escalates disputed findings to a GitHub issue instead of
  re-posting them.
- **Post and gate:** posts one review (inline comments, plus an *Additional
  findings* list for findings that cannot be anchored to a diff line) and exits non-zero when anything
  new was posted. A separate reply-coverage mode (`mode: replies`) makes no
  Claude call and fails while any finding is still unanswered, or while
  another open pull request at the same head commit has one. `fail-on: bug`
  fails only on bugs, `observe: true` reports without failing, `on-error:
  warn` passes a review that could not run for want of a credential or
  because GitHub was down, and `answer-authors` and `resolvers` decide what
  counts as an answer. See [Gate policy](docs/REFERENCE.md#gate-policy).
- **Report:** writes a [job summary](docs/REFERENCE.md#job-summary) and sets
  [step outputs](docs/REFERENCE.md#action-outputs) such as `result` and
  `blocking-count`.
- **Skip what was already reviewed:** with `marker-key` set, a review run on a
  diff that the last complete, signed review already covered (same settings,
  same merge base, no thread someone else resolved) starts no Claude session
  and passes as `carried-forward`; `full-review: true` turns that off. See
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
  if a session calls any other tool the run fails. Versions up to 0.1.4 only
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
  `actions/checkout` left in `.git/config` (hence `persist-credentials: false`),
  a `gha-creds-*.json` file, or a file that `GOOGLE_APPLICATION_CREDENTIALS` or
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
  by Answerable's own threads, an issue Answerable or a person with push
  access opened, a reply that names an issue explicitly, or feedback the
  dedupe session finds it repeats. None of them counts when the PR's author
  wrote it or someone else edited it. Answerable reads every page of what it
  decides on, and fails rather than act on part. Give it its own identity
  (the default `github-token` is fine): if it posts as the PR's author,
  nothing on the PR holds back a finding. Each review carries a hidden
  marker; set `marker-key` from a secret to sign it, and
  `tamper-check: fail` to fail `mode: replies` when someone else edits or
  deletes Answerable's comments. See
  [Trust and markers](docs/REFERENCE.md#trust-and-markers).
- **What this doesn't prevent.** The PR's text can still try to talk the model
  into missing a defect or posting a misleading comment, and files past the
  [size limits](docs/REFERENCE.md#cli-usage) aren't reviewed (the review says
  which). Someone who can
  change the workflow file can change or remove the review. Treat it as a check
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
  `main` cannot run with your secret unreviewed. The action installs the Claude
  Agent SDK, the Claude Code CLI it bundles and their dependencies at the exact
  versions in `constraints.txt`, so a pinned action always runs the same code.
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
