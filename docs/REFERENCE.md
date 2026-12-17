# Answerable reference

Detailed behaviour of the CLI and the GitHub Action. For setup, see the
[README](../README.md).

- [Credentials](#credentials)
- [Claude sessions](#claude-sessions)
- [CLI usage](#cli-usage)
- [Files not fully reviewed](#files-not-fully-reviewed)
- [Exit codes](#exit-codes)
- [What counts as answered](#what-counts-as-answered)
- [Run record](#run-record)
- [Configuration](#configuration)
- [GitHub Action inputs](#github-action-inputs)
- [De-duplication rules](#de-duplication-rules)
- [Upgrading](#upgrading)

## Credentials

| Variable | Needed for |
|---|---|
| `ANTHROPIC_API_KEY` **or** `CLAUDE_CODE_OAUTH_TOKEN` | the review itself (not needed for `--require-comment-replies`) |
| `GH_TOKEN` / `GITHUB_TOKEN` (or a `gh auth login` session) | reading the PR, posting reviews, opening escalation issues |

The GitHub token needs `pull-requests: write` to post reviews and reply on threads, `contents: write` to resolve or
unresolve them (GitHub refuses those mutations as FORBIDDEN, "Resource not accessible by integration", without it,
even with `pull-requests: write`), and `issues: write` for the disputed-finding escalation. A refused resolve leaves
the thread open and does not fail the run, but it is logged as a warning and, under GitHub Actions, annotated. When an
unresolve is refused, the bug is posted as a new comment, so that the reply check still holds it.

For the reply check, `contents: read` and `pull-requests: read` are enough. It also looks up the repository permission
of people who answered a finding. GitHub lists that under `metadata: read`, which `github.token` always has. If it
can't be read, the check fails and says so.

## Claude sessions

Every session (review, each part of a split review, verification, dedupe and
fix check) runs with the same limits, set in `src/answerable/sdk.py`:

| Agent SDK option | Value | Effect |
|---|---|---|
| `tools` | `Read`, `Glob`, `Grep` | No other built-in tool exists in the session |
| `allowed_tools` | not set | An allow rule for `Read` would approve every path. Without one, Claude Code allows reads inside the working directory and asks about the rest |
| `permission_mode` | `dontAsk` | Anything that would ask is refused |
| `setting_sources` | `[]` | No user, project or local settings, hooks or `CLAUDE.md` |
| `strict_mcp_config` | `True` | No MCP servers, since none are passed |
| `skills` | `[]` | No skills |
| `verbatim_prompts` | `True` | `@/path` in the PR text or diff stays text. Otherwise Claude Code replaces it with the file's content, without a permission check |

A call to any other tool, even one Claude Code refused, is logged and fails the
run. The one exception is `StructuredOutput`, Claude Code's own tool for handing
back a JSON answer. The model sometimes tries it without having been given it;
Claude Code refuses, and the model then answers in text. A fourth such call in
one session does fail the run. A refused read outside the working directory doesn't fail it: the model
sees the refusal and carries on.

**Unusable answers.** An answer that isn't readable JSON of the form the prompt
asks for is asked for once more, in a fresh session. A review answer, including
one for a part of a split review, needs a `findings` list whose entries each
have a file and a title, and whose other text fields are text. The log says
what was wrong. If the second answer is unusable too, the run fails:

- in the review, at once, with nothing posted; findings in that answer that
  were complete are printed to the log;
- in verification, dedupe or the fix check, after the findings are posted, with
  nothing dropped or resolved on the strength of that answer.

### CLAUDE.md and Claude Code settings

Up to 0.1.4, Claude Code loaded the checkout's `CLAUDE.md` files into every
session as instructions. That was a side effect of its defaults: the review
prompt never mentioned them. It also let a pull request give its own reviewer
instructions, so it is now off. If your `CLAUDE.md` holds conventions you
relied on the reviewer knowing, expect it to miss them, or to flag code they
explain. It can still open the file with `Read`, like any other file, but is
not told to. There is no input for custom review instructions. The log notes
it when the checkout has a `CLAUDE.md`.

Settings in `~/.claude/settings.json` on the machine, such as `env` or
`apiKeyHelper`, aren't loaded either. Pass credentials as environment
variables. Managed settings that the machine's administrator installed, such as
`/etc/claude-code/managed-settings.json`, still apply, including their hooks.

### Self-hosted runners

Claude Code lets the model read some of its own files outside the working
directory: under `~/.claude`, the session files for the same directory and the
task, team and agent-memory files of any project, plus its temp folder. If
earlier jobs or people left such files on the machine, point both at empty
directories in the job:

```yaml
    steps:
      - run: |
          echo "CLAUDE_CONFIG_DIR=$RUNNER_TEMP/claude-config" >> "$GITHUB_ENV"
          echo "CLAUDE_CODE_TMPDIR=$RUNNER_TEMP/claude-tmp" >> "$GITHUB_ENV"
```

## CLI usage

```bash
answerable --repo owner/repo --pr 42                     # review and post
answerable --repo owner/repo --pr 42 --dry-run           # print findings, post nothing
answerable --repo owner/repo --pr 42 --max-diff-chars 100000 --max-files 75
answerable --repo owner/repo --pr 42 --max-shards 3              # review a large diff in up to 3 parts
answerable --repo owner/repo --pr 42 --require-comment-replies   # reply check only
answerable --repo owner/repo --pr 42 --skip-verification         # post findings unverified
answerable --repo owner/repo --pr 42 --skip-dedupe               # don't drop findings already raised on the PR
answerable --repo owner/repo --pr 42 --skip-resolve-fixed        # don't resolve threads whose defect is fixed
```

| Option | Default | Meaning |
|---|---|---|
| `--repo` | (required) | GitHub repository, `owner/repo` |
| `--pr` | (required) | Pull request number |
| `--max-diff-chars` | `80000` | Diff characters sent to the model before truncation |
| `--max-files` | `50` | Files included from the diff |
| `--max-shards` | `1` | Review a diff too large for one review in up to this many parts instead of truncating it (`1` = off; see [Diff sharding](#diff-sharding)) |
| `--gh-timeout` | `30` | Timeout in seconds for each `gh` call |
| `--dry-run` | off | Print the summary and findings to stdout instead of posting |
| `--require-comment-replies` | off | Check-only mode: skip the review and fail while a finding is [unanswered](#what-counts-as-answered) |
| `--trusted-bots LOGINS` | none | Comma-separated [bots whose answers count](#who-can-answer) |
| `--skip-verification` | off | Skip the adversarial verification pass and post the reviewer's findings as-is |
| `--skip-dedupe` | off | Skip the session that drops findings repeating feedback already on the PR |
| `--skip-resolve-fixed` | off | Skip the session that [resolves threads whose defect is fixed](#resolve-fixed-threads) |
| `--run-record PATH` | off | Write a [JSON summary of the run](#run-record) to `PATH` |

`--require-comment-replies` takes precedence: when it is set, `--dry-run` has
no effect and no diff review is run.

## Adversarial verification

After the review returns findings, a second `query()` call — a fresh agent
session that shares none of the reviewer's context — receives the PR title and
description, the same truncated diff, and each finding's site, severity, title
and description (not the reviewer's summary, fix plan or suggested code). It
tries to disprove each finding with the same read-only tools, model and effort,
and answers one verdict per finding:

| Verdict | Effect |
|---|---|
| `confirmed` | Posted as the reviewer wrote it |
| `refuted` | No defect exists; dropped and never posted |
| `revised` | A real defect the reviewer got wrong (line, file, severity, cause or description); the verifier's corrected finding is posted in its place |

- Only an explicit `refuted` verdict drops a finding. A missing verdict, an
  unusable answer, or a failed verification query keeps the finding. A failed
  query doesn't fail the run; an answer
  [unusable twice](#claude-sessions) does, after posting.
- A revision lists only the fields it changes; the rest keep the reviewer's
  values, and invalid values (a negative line, an unknown severity, a blank
  file) are ignored. The original `suggested_code` is never carried over,
  because the verifier never saw it and it may no longer fit: the revision's
  own `suggested_code` is used when given, otherwise the `fix_plan` is posted.
  A `revised` verdict with no usable change keeps the original finding.
- Refuted and revised findings are logged with the verifier's reason, and
  `--dry-run` prints them under *Refuted by verification* and *Revised by
  verification*.
- The pass is skipped when the review produced no findings, and roughly doubles
  model cost otherwise. Disable it with `--skip-verification`,
  `verify_findings = 0`, or the `verify-findings: false` action input.

## Dedupe against existing feedback

After verification, another fresh `query()` session — sharing no context with
the review or verification sessions — makes sure no new finding repeats
feedback already on the PR, from anyone: people, other bots or review agents,
and earlier Answerable runs. It receives the surviving findings (site,
severity, title, description) and every existing item:

| Id | Source | Includes |
|---|---|---|
| `T<n>` | Inline review threads, any author, open, resolved or outdated | Path, line, author, state, root comment and replies |
| `R<n>` | Submitted review bodies | Summaries, including earlier runs' *Additional findings* lists |
| `C<n>` | PR conversation comments | Comment text |

Each item is clipped to 2,000 characters and the whole context to 60,000;
items past the budget are omitted (logged). The session has the same read-only
tools, so it can check whether shifted line numbers point at the same code. It
lists each finding that repeats an existing item, citing that item's id — the
same defect counts as a repeat even when reworded, on a shifted line, at a
different severity, folded into a broader comment, or already resolved.

- Duplicates are not posted. They are logged with the existing item they
  repeat, and `--dry-run` prints them under *Already raised on the PR*.
- **A bug that repeats a resolved thread** (any author, no
  [issue link](#issue-links)) is not
  dropped: the finding was verified against the current code, so that
  thread's defect was never fixed. At posting time the thread is re-checked —
  still there, still resolved, still no issue link, and no open issue tracking
  the finding — and then gets a reply that the defect persists and is
  unresolved. One reply per thread. `--dry-run` prints these under *Still
  broken on resolved threads (would reopen)*; they fail the run like a newly
  posted finding. Nits and suggestions that repeat a resolved thread are plain
  duplicates.
- **A bug that repeats a review summary or conversation comment** isn't dropped
  for it, because neither can be reopened. It goes on to posting, where an
  existing thread or a tracking issue
  [can still hold it back](#de-duplication-rules). Nits and suggestions that
  repeat one are dropped. An open thread started by a person who
  [can't answer](#who-can-answer) is treated the same way.
- Findings that [match a thread by title and line](#de-duplication-rules) are
  not sent: posting still applies its deterministic skip, *defect persists*
  re-flag and disputed-finding escalation to them. Every other finding is,
  including one whose title only resembles a thread's. If this session then
  matches it to a thread someone disputed, it is dropped, not escalated.
- Fails open: a failed fetch or session, an unusable answer, or a
  duplicate citing an id that was not shown keeps the finding. An answer
  [unusable twice](#claude-sessions) also fails the run, after posting. The session is
  skipped when there are no candidate findings or no existing feedback.
- Disable it with `--skip-dedupe`, `dedupe_findings = 0`, or the
  `dedupe-findings: false` action input. A finding that a later review words
  differently is then posted again.

## Resolve fixed threads

Last, another fresh `query()` session, sharing no context with the other
sessions, checks the reviewer's open review threads against the current code.
It receives the PR title and description, the same truncated diff, and each
candidate thread's path, line, outdated state, root comment and replies. It
reads the code at the PR's head with the same read-only tools and answers one
verdict per thread: `fixed`, `present` or `unsure`. On a disputed thread it can
also say whether [the dispute is right](#disputed-threads).

A thread is a candidate when it is unresolved, has no
[issue link](#issue-links), and is the reviewer's to close:

- its root is one of the reviewer's findings (a 🐛, 💡 or ✏️ icon with a bold
  title), open or outdated, with or without replies; or
- its root is someone else's, but the reviewer's latest reply on it is the
  *"This finding was previously resolved, but the defect persists"* one (a later
  *"Dispute not accepted"* changes nothing); or
- its answer is [a dispute to check](#disputed-threads).

Otherwise, threads that a finding from this run may match are never sent, because the
reviewer may just have found that defect again. That covers a dedupe match and
the thread the finding [matches by title and line](#de-duplication-rules). For a
finding with no such match, it covers every thread on the file with a similar
title, wherever its line is. The session
also runs when the review produced no findings, which is the usual case once
every finding has been fixed. It is skipped only when no open thread is a
candidate.

- **Only a `fixed` verdict with a reason resolves a thread,** or one that its
  dispute is right. `present`,
  `unsure`, a missing verdict, an unusable answer or a failed session
  leave every thread open: a wrongly resolved thread hides a real defect.
  Threads past the 60,000-character context budget are not checked and stay
  open.
- At posting time each thread is re-checked. It is skipped if it is gone,
  resolved, now issue-linked, matched by a finding in the same way (unless
  disputed), or has
  new replies since the check (someone may have said it is not fixed). Otherwise
  it is resolved, and once GitHub confirms that, it gets a reply starting
  *"Resolved automatically: this defect is no longer present"* with the
  session's reason. If resolving fails, nothing is posted and the next run
  tries again. If the reply fails, the thread is unresolved again, so it is
  never left resolved without the reply that records why.
- **Someone can overrule it** by unresolving the thread. The reviewer never
  resolves that thread again, unless a new dispute on it is right, and the reply check counts it as unanswered
  until someone [answers](#what-counts-as-answered) after the automatic reply.
- Resolving threads never fails the run, though an answer
  [unusable twice](#claude-sessions) does. `--dry-run` lists the threads under
  *Fixed in the current code (would resolve)*, *Rightly disputed (would resolve)*
  and *Wrongly disputed (would reply)*, and changes none.
- Disable it with `--skip-resolve-fixed`, `resolve_fixed_threads = 0`, or the
  `resolve-fixed-threads: false` action input. Disputes aren't checked then either.

### Disputed threads

When a thread's standing [answer](#what-counts-as-answered) is a dispute
(`disputed: <reason>`, `not a bug: <reason>` and so on, or `Could not prove this
defect`) and the thread is open, the same session checks the reason against the code:

| The reason | What happens |
|---|---|
| Holds up | The thread is resolved with a reply starting *"Dispute accepted"* that cites the code. The reviewer doesn't reopen it, even if a later change brings the defect about, unless someone has since replied that it is fixed, tracked or reopened |
| Is contradicted by the code | The thread stays open and gets a reply starting *"Dispute not accepted"* that says why. The dispute no longer counts, so the reply check fails until someone answers again or resolves the thread |
| Can't be settled | Nothing. The dispute stands as an answer |

Someone who [can answer](#who-can-answer) has the last word: if they resolve the
thread after *"Dispute not accepted"*, the reviewer doesn't reopen it, unless they
also replied that it is fixed, tracked or reopened. A new dispute is checked again. A reply that also says `fixed` or `tracked`, or is longer than
6,000 characters, isn't checked, and its dispute stands.

This happens when the review runs, on a push or a re-run, not when the reply is
posted. Until then the dispute counts, so a pull request can be merged before its
last disputes are checked. A disputed thread is checked even if a finding from this
run matches it, as the review may not have known the reason. A dispute of a
[finding without a thread](#findings-without-a-thread) isn't checked.

## Diff sharding

By default a diff larger than `--max-diff-chars` (or with more than
`--max-files` files) is truncated: lockfiles and generated files are dropped,
then the largest files, until it fits — so the biggest changes go unreviewed.
With `--max-shards N` (N > 1), the diff is instead packed, in its original
file order, into at most N parts, each within `--max-diff-chars` and
`--max-files`:

- A file larger than `--max-diff-chars` is split at `@@` hunk boundaries, its
  `diff --git`/`---`/`+++` header repeated on every piece; a single hunk larger
  than the budget is cut with `[truncated]`, as today.
- Each part is reviewed by its own concurrent session, told which files the
  other parts hold so it does not report them missing. Verification and the
  [fix check](#resolve-fixed-threads) also run per part, against that part's
  diff; dedupe runs once over all findings. Token use and cost are summed.
- A part whose session fails, or whose answer is
  [unusable twice](#claude-sessions), fails the run, as a single review does.
- What does not fit in N parts is left out, and the last part notes
  `[N file(s) omitted due to size limits]`. Only files with no text in any
  part are counted; a file whose later hunks were left out is truncated, not
  omitted, and marked `[truncated]` where its text stops. Both kinds are
  [named for you](#files-not-fully-reviewed).
- In the fix check, a thread goes to the part whose diff shows its line, else
  the first part holding its file, else the first part.

A diff that fits in one part is reviewed exactly as without sharding, with a
single session, so the option costs nothing on small PRs.

## Files not fully reviewed

When the size limits leave a file out, or cut one short, the run names it, with
or without sharding:

- in the log, always, with every name;
- as a warning annotation, under GitHub Actions;
- in the job summary, when `GITHUB_STEP_SUMMARY` is set;
- in the review body, when a review is posted. A run with nothing to post
  doesn't post a comment for this.

The last three show up to 20 names per list. Characters in these names that
could be read as markup or as a workflow command are shown as `?`. Git quotes a
name that holds non-ASCII or special characters, so such a file is shown by its
`diff --git` line. The [run record](#run-record) holds the two counts.

It is a warning: the exit code doesn't change. To cover the files, raise
`--max-diff-chars` or `--max-files`, or set `--max-shards`. Lockfiles and
generated or minified files are skipped on purpose and aren't listed.

## Exit codes

| Mode | Exit `0` | Exit `1` |
|---|---|---|
| Review (default) | Nothing new was posted: no findings, an empty diff, or every finding was [held back](#de-duplication-rules): tracked by an issue, escalated to one, or matched to an existing thread that is still open (or was resolved with an issue link). Resolving fixed threads does not change the exit code | At least one finding (any severity) was newly posted, or a bug was flagged as persisting with a reply on its resolved thread, which was unresolved; **or** the review failed (API/SDK error, a failed `gh` read of the diff or PR, a tool call outside the [session limits](#claude-sessions)); **or** an answer from Claude was [unusable twice](#claude-sessions); **or** posting the review failed (findings are then printed to the log) |
| `--dry-run` | No finding would be posted or flagged as persisting after the same issue/thread filtering a real run applies | At least one finding would be posted or flagged as persisting (if the filtering itself errors, any raw finding counts); **or** the review failed or an answer was unusable twice, as above |
| `--require-comment-replies` | Every reviewer finding has been [answered](#what-counts-as-answered) | At least one unanswered finding; **or** the audit could not read the PR in full, every review thread and reply included, or the permission of someone who answered (a `gh`/GraphQL outage fails closed) |

Invalid or missing arguments exit `2` (standard `argparse` behaviour).

A diff that can't be fetched fails the run; only a diff that was fetched and is
empty passes as "No changes to review". That includes a PR whose diff GitHub
refuses to serve because it is too large, which earlier versions passed
unreviewed.

A failing exit code stops a merge only when the check is required: see
[Make the checks required](../README.md#make-the-checks-required).

## What counts as answered

The check (`mode: replies`) passes when every finding is resolved or answered.
It applies to the reviewer's own findings, and to any other thread the reviewer
[reopened](#dedupe-against-existing-feedback). An *inline* finding counts when
either holds:

- its thread is resolved, by someone who [can answer](#who-can-answer) or by
  the reviewer itself;
- someone who can answer replied in one of these forms:

| Answer | Forms |
|---|---|
| Fixed | `fixed in`, `fixed by`, `addressed in`, `applied in` or `resolved in` (with `automatically` or `locally` before *in* if you like), then a commit, a `#` PR, a URL or `the latest push`. Or just `fixed`, by itself or before punctuation |
| Disputed | `disputed`, `not a bug`, `not a defect` or `false positive`, then `:` or a dash, then a reason: two words or more, or one long one such as `intentional` |
| Tracked | `tracked in`, `tracked by`, `tracked as` or `tracked:`, then `#12`, `owner/repo#12`, a URL or a key such as `PROJ-12` |
| Remediation tool phrases | `Could not prove this defect`, `Could not prove this bug`, `Fixed automatically`, `Fixed locally with implementation-plan context.`, `Declined with implementation-plan context.`, `Answered with implementation-plan context.` |

The answer has to start a line, in any case except that the tool phrases are
matched as written. A heading or list marker, a ticked checkbox, a check mark
emoji or emphasis may come first, and before a fix *confirmed*, *valid*,
*verified*, *agreed* or *right*. A fix that names a commit, PR or URL may also
start a later sentence: `Good catch! Fixed in abc1234.` Any line of the reply
will do; quoted lines, code blocks and HTML comments are skipped. A commit needs
7 to 40 characters with at least one digit. The reason of a dispute may stand on
the next line instead.

So `ok`, `will fix`, `not fixed`, `fixed in the next push`, `disputed` without a
reason and `tracked in the backlog` don't count. Neither does:

- an answer with a question mark in its first sentence: `not a bug - is it?`;
- a placeholder left as it was: `disputed: <reason>`;
- a fix that reads as a plan or a retraction. Its own clause, up to the first
  `:`, `;`, spaced dash or full stop, may not hold a word such as *not*, *once*,
  *will*, *until*, *pending* or *reverted*, and what follows may not start with
  one: `fixed by #50 once it merges`, `fixed: not yet`,
  `fixed in abc1234 - reverted in 9f8e7d6`, `fixed in abc1234: still broken`. [Findings without a thread](#findings-without-a-thread)
  lists the words; *not just* and *not only* are fine. This can catch an honest
  answer, such as `fixed in abc1234 so it runs only once`. End the line after the
  commit and explain on the next one.

**The newest reply that says something decides.** Later chatter doesn't undo an
answer. Four things do:

- the reviewer's *"This finding was previously resolved, but the defect
  persists"* reply, when it finds the bug again on a resolved thread;
- its *"Resolved automatically"* or *"Dispute accepted"* reply, if someone
  unresolves the thread after it;
- its *"Dispute not accepted"* reply, when [the code contradicts a
  dispute](#disputed-threads);
- a line starting with `reopened`, `reopened this` or `reopened it`, then
  punctuation, *because*, *since* or the end of the line, by someone who can
  answer.

An outdated thread needs an answer like any other: a change to the line doesn't
say that the bug is gone. The [fix check](#resolve-fixed-threads) resolves the
threads whose defect it finds gone.

### Who can answer

People with write access to the repository: GitHub reports their permission as
`write` or `admin`, which covers the *maintain* role and custom roles built on
write, however they got it. The association shown next to a comment, such as
*Member*, isn't enough. Anyone else's reply, and their resolving a thread, is
ignored, so they can neither pass the check nor undo an answer. One exception:
GitHub lets a pull request's author unresolve its threads, and a thread that was
resolved without a reply then needs an answer.

A review goes by the same rule when it reads an
[issue link or a dispute](#de-duplication-rules) on a thread. If it can't read
someone's permission, it logs that and ignores their link or dispute.

A bot's reply doesn't count, and neither does its resolving a thread, unless you
name it in `trusted-bots` (for example
`trusted-bots: my-app[bot]`; with or without `[bot]`). Set it on the review step
too if the bot links issues or disputes findings. Naming `github-actions`
trusts every workflow that comments with the repository's own token, and counts
the reviewer's "Tracked in #12" reply when it
[opens an issue](#de-duplication-rules). The reviewer tells its own resolving of
a thread by the login that posted the finding. With the repository's own token
that is `github-actions[bot]`, which your other workflows share, so one of those
can clear a finding by resolving its thread. An agent that comments from an ordinary
user account counts as a person. The quickstart's second workflow doesn't start
for a bot's reply, so after one, re-run the failed check.

### What is not checked

- A commit named in a reply isn't checked to exist or to fix the bug, and an
  issue isn't checked to exist. A dispute's reason is [checked by the
  review](#disputed-threads), not by the reply check.
- Resolving a thread needs no reason.
- If a bug is found again on an open thread already answered `fixed`, nothing
  reopens it. The same goes for an answered thread that someone who can't answer
  has resolved.
- A finding isn't posted when an open thread by a bot, or by someone who can
  answer, already raises it. If that thread isn't the reviewer's, the check
  doesn't ask for an answer on it.
- Someone with write access can delete or edit the reviewer's comment, and the
  check then no longer sees that finding.
- One `of-` handle covers every overflow finding of that severity on that line.
- Anyone can submit a review that looks like the reviewer's and turn the check
  red, until someone with write access answers it.
- On a pull request the workflow file comes from the pull request itself, so
  someone with write access can change the check.

### Findings without a thread

An *overflow* finding, one under *Additional findings* in the review body, has no
thread. It counts as answered when a PR comment by someone who
[can answer](#who-can-answer) contains the `<!-- answerable:overflow-ack -->`
marker and lists the finding's `of-<hash>` handle on a line together with a
verdict:

- `fixed in <commit>` or `fixed by #<PR>` (or *addressed*, *resolved*). Here a
  bare `fixed` doesn't count, and the rest of the line is read too, as described
  below;
- `disputed: <reason>` or `tracked in #<issue>`, in the forms of the table above,
  with the reason on the same line;
- one of the tool phrases above, or `Tracked in #12`, anywhere on the line.

The marker and the line have to be the comment's own: quoted lines, code blocks,
other HTML comments and unticked checkboxes don't count, and neither does a
question.

For example:

```markdown
<!-- answerable:overflow-ack -->
- of-1a2b3c4d — fixed in abc1234: the cache is cleared on reload
- of-5e6f7a8b — disputed: the caller already holds the lock
```

An answer in plain words has to start the line. The line opens with the handle
(after a list marker or a ticked checkbox, `Re` or `Re:`, and markup), and the
answer comes right after it, past at most one bracketed aside and one separator (a
dash, `--`, `:` or `,`), as in `Re of-1a2b3c4d (a.py:3): fixed in abc1234`. An
aside needs a separator after it: `of-1a2b3c4d (not yet) fixed in abc1234` is
a sentence, not an answer.
Markdown is fine: ``fixed in `abc1234` ``, `**Fixed** in abc1234`, a commit or
PR link. A fix has to name what fixed it, a commit (with at least one digit) or a
`#` PR, so a bare `fixed` doesn't count.

Prose that only contains the words is not an answer, wherever its punctuation
falls: `hasn't been fixed in abc1234`, `Pending: fixed by #50 once it merges`
and `no, fixed in abc1234 did not cover this` don't count. Neither does a
question (`Was of-1a2b3c4d fixed in abc1234?`), an unticked to-do
(`- [ ] of-1a2b3c4d — fixed in abc1234`), a quoted line (`> …`), or a finding
line pasted from the review, even with a fix added to its end. Nor does a fix
whose own clause, up to the first `:`, `;`, spaced dash or full stop, holds a
plan or a retraction: a `?`, or *once*, *pending*, *yet*, *later*, *until*,
*soon*, *eventually*, *TBD*, *WIP*, *will*, *awaiting*, *waiting*, *locally*,
or a condition on the fix landing (*after*, *when*, *if* or *as soon as*
followed by *it*, *CI*, *review*, *merge*, *release* and the like). So
`fixed by #50 once it merges`, `fixed by #50 if CI passes` and `fixed by #50,
will land with the release` don't count, while `fixed by #42 after the
refactor` and `fixed in abc1234: the cache is now built once` do. The
clause after the fix's own, past the first `:`, `;`, spaced dash or full
stop, is read too: its first words count as the fix's own, past any bracket
or quote, so `fixed by #50 — once it merges` and `fixed by #50 in the parser
— will land with the release` don't count. Nor does it count with a `?`,
*soon*, *eventually*, *awaiting*, *waiting* or a condition on the fix
landing anywhere in it: `fixed by #50 for X: merging soon`. A commit named
as the cause rather than the cure doesn't count either: *broke*, *caused*,
*introduced*, *regressed* in the fix's own clause or at the start of the
next (`fixed in abc1234 broke this path`), while `fixed in abc1234: a stale
cache caused this` explains and counts. A fix taken
back, falling short or not landed anywhere later in the line doesn't count
either, whatever the punctuation: any negation (*not*, except in *not just* and
*not only*, a word ending in
*n't* such as *didn't*, *isn't* or *couldn't*, *never*, *cannot*),
*revert…*, *undone*, *unmerged*, *unpushed*, *still broken*, *still open*,
*still failing*, *incomplete*, *partial(ly)*, *pending*, *WIP*, *TBD*, *to
be merged* (or *landed*, *released*, *reviewed* ...), *needs review* (or
*testing*, *merging* ...), *next release* (or *week*, *version* ...),
*tomorrow*, *TODO*, *planned*, *draft*, *untested*, *hopefully*, *maybe*,
*rolled back*, *rollback*, *backed out*
(`fixed in abc1234 —
reverted in 9f8e7d6`, `fixed in abc1234 did not cover this path`, `fixed by
#50. Pending review`). An explanation that happens to use one of them reads as
no answer too. That list catches the common forms, not every sentence: a note
that isn't an answer yet is safest written without the fix words.

It has to be a conversation comment, not a review; the verdict has to be on
the handle's line; and
each finding needs a line of its own, since only the first handle on a line
is counted. An overflow finding has no thread to show such a mistake on, so
the review body says under its *Additional findings* list that an answer
has this form, and a failing gate prints the instructions in its log (and
as an error annotation in GitHub Actions). When an acknowledgement was
written but not counted, the log also says which finding and why: its author
can't answer, its plain fix is followed by a word that makes it read as
unfinished, it sits only on a line copied from the review, its line has no
verdict or is in a quote or code block, it follows another handle on its line, it was submitted as a review, or
its comment lacks the marker.

## Run record

`--run-record PATH` writes one JSON object when the run ends, whatever the
mode. The action always writes it, to
`$RUNNER_TEMP/answerable-run-<mode>.json`, where `<mode>` is its `mode` input.
To keep it, add a step after the
review:

```yaml
      - uses: actions/upload-artifact@v4
        if: always()
        with:
          name: answerable-run-${{ github.job }}
          path: ${{ runner.temp }}/answerable-run-*.json
```

| Field | Meaning |
|---|---|
| `time` | Start, UTC |
| `repo`, `pr`, `version` | Repository, PR number and Answerable version |
| `mode` | `review`, `dry-run` or `replies` |
| `outcome` | `passed` (exit 0) or `failed` |
| `failure_reason` | `null`, `findings`, `unanswered_findings`, `unusable_answer`, or the class name of the error that ended the run, such as `GitHubError`, `AnswerError` or `DisallowedToolError`. `findings` wins over `unusable_answer` when both apply; `unusable_passes` then still names the passes |
| `unusable_passes` | Passes after the review whose answer was [unusable twice](#claude-sessions): any of `verification`, `dedupe` and `fix check`, or empty. `null` in `replies` mode or if the review failed first |
| `sessions` | Claude sessions started, including retries |
| `tool_counts` | Tool calls by name, over all sessions, including refused ones |
| `findings` | Findings left after verification and dedupe, before the [de-duplication rules](#de-duplication-rules); unanswered findings in `replies` mode; `null` if the run failed first |
| `files_left_out`, `files_cut_short` | How many files the [size limits](#files-not-fully-reviewed) kept from being reviewed at all, or in full; `null` in `replies` mode or if the review failed first |
| `duration_seconds` | Wall-clock time |
| `estimated_cost_usd` | Sum of the costs the SDK reported; `null` if none did |

It holds no code, prompts, finding text, error messages or credentials. If it
can't be written, the run logs a warning and its result doesn't change. A run
that is killed, for example by a cancelled job, may leave none.

## Configuration

Command-line options always win. Defaults for `max_diff_chars`, `max_files`,
`max_shards`, `gh_timeout`, `require_comment_replies`, `verify_findings` and `dedupe_findings` can also come from a config file
and/or environment variables.

**Config file.** The first of these files that exists and has a non-empty
`[review]` section is used:

1. the path in `ANSWERABLE_CONFIG`;
2. `./answerable.toml`, unless `ANSWERABLE_IGNORE_REPO_CONFIG` is `1`.

**The action sets `ANSWERABLE_IGNORE_REPO_CONFIG=1`**, because there
`./answerable.toml` comes from the pull request, which could use it to skip its
own review (`require_comment_replies = 1`) or hide files from it
(`max_files = 0`). Up to 0.1.4 the action read the file. Move its settings to
the [action inputs](#github-action-inputs); the run warns when it ignores one.
To keep the file and accept that risk, set `ANSWERABLE_CONFIG: answerable.toml`
in the job's `env`.

```toml
[review]
max_diff_chars = 80000
max_files = 50
max_shards = 1                # >1 = review a large diff in up to this many parts
gh_timeout = 30
require_comment_replies = 0   # 1 = run in reply-coverage audit mode by default
verify_findings = 1           # 0 = skip adversarial verification of findings
dedupe_findings = 1           # 0 = skip dedupe against existing PR feedback
resolve_fixed_threads = 1     # 0 = don't resolve threads whose defect is fixed
```

A file that fails to parse is ignored; a value that is not an integer falls
back to its default.

**Environment variables** override the config file:
`ANSWERABLE_MAX_DIFF_CHARS`, `ANSWERABLE_MAX_FILES`, `ANSWERABLE_MAX_SHARDS`,
`ANSWERABLE_GH_TIMEOUT`, `ANSWERABLE_REQUIRE_COMMENT_REPLIES`,
`ANSWERABLE_VERIFY_FINDINGS`, `ANSWERABLE_DEDUPE_FINDINGS`,
`ANSWERABLE_RESOLVE_FIXED_THREADS` (integers; blank or non-integer values are ignored).

The model and effort are fixed in `src/answerable/sdk.py` (`REVIEW_MODEL`,
`REVIEW_EFFORT`).

## GitHub Action inputs

| Input | Default | Meaning |
|---|---|---|
| `anthropic-api-key` | — | Anthropic API key |
| `claude-code-oauth-token` | — | Claude Code OAuth token (alternative to the key) |
| `github-token` | `github.token` | Token used by `gh` |
| `repo` | current repository | `owner/repo` |
| `pr-number` | triggering PR | Pull request number |
| `mode` | `review` | `review` or `replies` (`--require-comment-replies`; needs no Claude credential) |
| `trusted-bots` | — | Comma-separated [bots whose answers count](#who-can-answer), in both modes |
| `dry-run` | `false` | `true` prints findings instead of posting |
| `verify-findings` | `true` | `false` skips the [adversarial verification](#adversarial-verification) pass |
| `dedupe-findings` | `true` | `false` skips the [dedupe against existing feedback](#dedupe-against-existing-feedback) pass |
| `resolve-fixed-threads` | `true` | `false` skips the pass that [resolves threads whose defect is fixed](#resolve-fixed-threads) |
| `max-diff-chars`, `max-files`, `max-shards`, `gh-timeout` | tool defaults | Passed through to the CLI |
| `python-version` | `3.14` | Python used to run the reviewer |

The step's exit status is the CLI's exit code, so it fails exactly when the
table under [Exit codes](#exit-codes) says it does. The README's quickstart sets
`continue-on-error` on the review step and reads the [run record](#run-record)
instead, so that posted findings are held by the `replies` check alone and an
answer doesn't need another review. Its `review` check still fails when the
review, or a pass after it, broke. Pull requests from
forks do not receive repository secrets, so the review step cannot run there.

The action runs `actions/setup-python`, which puts the chosen `python-version`
on the job's `PATH`, so later steps in the same job use that Python too. Run
the action last, or set up your own Python again after it, if that matters.

The examples use the moving `@v0` tag for brevity. Since the action
receives an Anthropic credential, pin it to a full commit SHA in your own
workflows (`uses: thomas-sodon/answerable-ai-review@<commit-sha>`) so a later change
to a moving tag cannot run with your secret unreviewed.

## De-duplication rules

Before posting, the reviewer filters findings against the PR's current state:

- a finding is dropped when an open GitHub issue has the label `ai-review`,
  names the finding's file in its title or body, and has the same title (the
  issue's may start with `AI Review:`). The line isn't compared. On a public
  repository anyone can open an issue, but GitHub lets only people with push
  access label a new one. The exception is an issue template that applies
  `ai-review` by itself: with one of those, anyone can hide a finding. Up to
  1,000 such issues are read; if they can't be read, the finding is posted;
- a finding is skipped when an open review thread on the same file has the same
  title and is at most 20 lines away. For an outdated thread that is measured
  from the line it was posted on, which may have moved since; a bug found again
  further away goes to the [dedupe session](#dedupe-against-existing-feedback),
  and may get a second comment. If either has no line, the title is enough. Each
  thread holds back one finding per run, the nearest, and threads that aren't
  outdated go first: a title reported at two places is two findings. An open
  thread started by a person who [can't answer](#who-can-answer) holds nothing
  back, unless the reviewer has reopened it; otherwise a comment with the right
  title would keep a finding from being posted. A resolved thread holds a
  finding back too, except for a bug-severity finding whose thread was resolved
  without an [issue link](#issue-links) while
  the problem is still there: the reviewer replies on it that the defect
  persists and unresolves the thread, or, if it can't be unresolved, posts the
  bug as a new comment. The same happens to anyone's resolved thread that the
  dedupe session matches a bug to. A bug also leaves a resolved thread shut if it
  was answered and then resolved by someone who can't answer: that would undo the
  answer;
- a finding is escalated to a GitHub issue (labels `ai-review` and the severity)
  instead of being re-posted when the last reply on its thread has a line that
  starts with *"Could not prove this defect"* (or *"bug"*) and a later review
  finds it again under the same title. Only replies by people and bots who
  [can answer](#who-can-answer) are read for that. The thread has to be open, not
  outdated and without an issue link, and the [fix check](#disputed-threads) must
  have left the dispute standing. Other replies don't open an issue. After
  `disputed: <reason>` the finding is skipped as already commented, and the dispute still answers it unless the fix check rejects it;
- the reviewer's open threads that no finding matches, and whose defect the
  [fix check](#resolve-fixed-threads) finds gone from the current code, are
  resolved with a reply.

Two titles are the same when their words, and symbols such as `<`, match in
order, ignoring case, quotes, sentence punctuation and the words *a*, *an*,
*the*, *is*, *are*, *was*, *detected*, *found*, *potential* and *possible*. So
"Unused import" and "Unused import detected" are the same, and "Missing error
handling in load_config" and "Missing error handling in parse_config" are not. A
finding worded any other way is left to the
[dedupe session](#dedupe-against-existing-feedback), and is posted if that isn't
sure: a repeated comment costs less than a hidden bug.

### Issue links

A thread has an issue link when someone who [can answer](#who-can-answer) writes
a comment on it with a line that opens with `Tracked in #12`, or the reviewer
replies that it opened an issue. The reviewer then leaves the thread to that
issue: it doesn't resolve it, reopen it or open another issue.

The other forms of a [tracked answer](#what-counts-as-answered) work too, such as
`Tracked: owner/repo#12`, a URL or `Tracked in PROJ-12`. An explanation may follow on
the same line. Put the line in a paragraph or list item of its own, or after a line
that ends a sentence.

Nothing else counts: not `fixed by #12`, `see #12` or `opened #12`, not the words
further on in a line ("the other callers are tracked in #12"), not a question, a
quote or code, and not an issue named in the reviewer's own finding.

## Upgrading

### From 0.2.x or earlier: replies have to state an answer

The reply check used to count any reply, from anyone. It now counts only
[stated answers from people with write access](#what-counts-as-answered).
Workflows that use `@v0` get this when the tag moves, and open pull requests can
turn red. These no longer count:

- replies such as "ok", "will fix" or a question;
- replies, and resolved threads, from people without write access;
- replies from bots, unless named in [`trusted-bots`](#who-can-answer);
- an unresolved thread that is only outdated;
- `of-` acknowledgements by people or bots who can't answer, or in a quote or
  code block.

Reviews change too. Only a comment that says `tracked in #12`, or the like, makes
an [issue link](#issue-links); `see #12`, or an issue named in the finding, no
longer does. Issue links and "Could not prove this defect" replies count only from
people and bots who can answer, and an open thread started by a person
who can't no longer keeps a bug from being posted.

To turn the check green, resolve the thread, or add a reply that starts with
`fixed in <commit>`, `disputed: <reason>` or `tracked in #<issue>`. The log says
what each finding needs. If a bot answers findings for you, set `trusted-bots`
on the review step and the `mode: replies` step first. The workflow's permissions don't change.
