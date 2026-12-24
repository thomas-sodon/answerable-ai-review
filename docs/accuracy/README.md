# Answerable accuracy data

This folder holds two kinds of data about the findings answerable-ai-review posted on Thomas Sodon's own repositories from 2026-11-03 to 2026-12-23:

- **Counts from 1,417 reviews.** They show how posted findings were answered. That is acceptance, not accuracy.
- **A labeled sample of 60 posted findings on code.** Each finding was labeled correct or wrong, which gives an estimate of precision: of the findings the reviewer posts, how many describe a real problem.

`accuracy.py` checks the data files against each other and recomputes the counts, shares and intervals in this README. Its output for this commit is in `accuracy_output.txt`.

## Read these limits first

1. **Claude Code wrote most of the PRs and most of the fixes.** All 13 repositories belong to Thomas Sodon, and no PR came from an outside contributor.
   - In the six repositories with the most reviews, 362 of the 375 PRs opened from his account since 2026-11-03 (96.5%) carry a Claude Code marker.
   - Bots opened the PRs behind 68 of the 1,417 reviews.
   - 1,000 of the 1,250 inline threads (80.0%) have a reply signed by Claude Code.
   - In the labeled sample, all 40 PRs behind the 60 findings, and all 52 commits that fixed or followed up 58 of them, were made with Claude Code. Some PRs have more than one sampled finding, and some commits answer more than one.

   So the data says nothing about PRs written by people or with other tools, or about other teams' code.
2. **"Fixed" means accepted, not correct.** 97.3% of inline findings ended fixed. Usually a Claude Code session accepted the finding and changed the code. 765 threads were closed by the tool's own fix check, and that check is a model's judgment too. The labeled sample is the only measure of correctness here.
3. **Findings on documents aren't in the sample.** 667 of the 1,250 inline findings (53.4%) were on documents (`.md`, `.mdx`, `.markdown`, `.txt`, `.rst`, `.adoc`). The sample was drawn only from the 433 inline findings on code from reviews with the disprove pass on. Its precision says nothing about findings on documents, overflow findings in the review body, or reviews without the disprove pass.
4. **The sample is small.** 59 of 60 findings were labeled correct. That is a precision of 98.3%, and the Wilson 95% interval runs from 91.1% to 99.7%. If the 3 findings with a low-confidence label all count as wrong, precision is 95.0% (86.3% to 98.3%).
5. **The labels are a model's judgments.** Each finding was labeled twice by an AI model (Claude), and no person re-checked the labels. Answerable's reviewer also runs on Claude, so the labels come from the same model family as the findings.
   - The second pass used different evidence: the code alone, in a shuffled order. It did not consult the first pass's labels.
   - But the same labeler had made those labels shortly before, so the second pass was not blind.
   - The agreement between the passes is therefore an upper bound on what independent raters would reach.
6. **Most of the data can't be checked from outside.** 58 of the 60 sampled findings are in 8 private repositories and are published only as counts. The other 2 are in this repository and are published in full. The review counts come mostly from private repositories, so here they can only be checked against each other.
7. **What the data can't show:**
   - **Recall.** How many real defects the reviewer missed can't be told, because only posted findings were labeled.
   - **What the disprove pass removed.** Whether the 94 findings it refuted before posting were wrong can't be told either.
   - **Fix quality.** Whether each fix was a good one wasn't judged. A label says whether the failure can happen, not how it was fixed.
   - **Other writers.** How findings on PRs written by people or with other tools would score is unknown.
   - **Other code.** How the reviewer does on other codebases, languages or teams is unknown.

## Results

### The labeled sample

**59 of 60 findings were labeled correct: a precision of 98.3% (Wilson 95%: 91.1% to 99.7%). One was labeled wrong, and none were left unclear.**

| Label | Findings |
|---|---|
| correct-fixed | 57 |
| correct-tracked-or-deferred | 1 |
| correct-disputed-by-author | 1 |
| wrong (false positive) | 1 |
| unclear | 0 |

| Group | Correct / judged | Precision (Wilson 95%) |
|---|---|---|
| All 60 | 59 / 60 | 98.3% (91.1% to 99.7%) |
| Bugs | 30 / 30 | 100% (88.6% to 100%) |
| Suggestions | 22 / 23 | 95.7% (79.0% to 99.2%) |
| Nits | 7 / 7 | 100% (64.6% to 100%) |
| Public repository (answerable-ai-review) | 2 / 2 | 100% (34.2% to 100%) |
| 8 private repositories | 57 / 58 | 98.3% (90.9% to 99.7%) |
| Findings on PRs written with Claude Code | 59 / 60 | 98.3% (91.1% to 99.7%) |
| Findings on PRs written with another AI tool | none in the sample | |
| Findings on PRs written by a person | none in the sample | |

- **Each pass alone.** The first pass gives 59 of 60 correct. The second gives 59 of 59, with 1 unclear (93.9% to 100%).
- **Agreement between the passes.** They agree on 59 of 60 (98.3%). Cohen's kappa is 0.50, but chance agreement is already 96.7% when nearly every label is "correct", so kappa says little here.
- **Worst case.** Precision is 57 of 60, or 95.0% (86.3% to 98.3%), if the 3 findings with a low-confidence label in either pass all count as wrong.
- **Outside tools.** 13 findings make a claim about how an outside tool or standard behaves. Each claim was checked against that tool's documentation or source on 2026-12-23, and all 13 findings are labeled correct (77.2% to 100%).
- **Correct isn't always important.** 7 of the 60 are nits.

### The 1,417 reviews

These counts show how findings were answered, not whether they were right.

- **Reviews.** There were 1,417 reviews on 459 PRs in 13 repositories, 2 public and 11 private.
  - 1,349 reviews were on PRs opened from Thomas Sodon's account and 68 on PRs opened by bots. None were on PRs from outside contributors.
  - The metrics script counts 454 PRs, because GitHub links every release-please run in this repository to the release PR that is open now (#42). Those runs belong to 6 release PRs (#14, #17, #23, #30, #32 and #42), so the real count is 459.
- **The disprove pass.** It was on in 1,259 reviews and off in 158 early ones.
  - In the 1,253 reviews where it ran without failing, it refuted 94 of 1,388 proposed findings (6.8%) and revised 192 (13.8%) before anything was posted. The other 6 reviews are left out.
  - The proposed count is approximate. The tool logs its summary line only when something is refuted or revised. That line was there in 230 of the 737 reviews that proposed anything, and in the rest the count was rebuilt from other log lines.
  - A finding raised again on a later push counts again.
- **Posted findings.** 1,283 findings were posted: 1,250 as inline threads and 33 in an overflow section of the review body. 691 reviews (48.8%) posted nothing.
- **Severity.** The inline findings were 490 bugs, 503 suggestions and 257 nits.
- **Who answered.** 1,000 of the 1,250 inline threads (80.0%) have a reply signed by Claude Code. Some agents don't sign their replies, so an unsigned reply doesn't show that a person answered.

| Inline findings | Findings | Fixed | Disputed | Tracked | Open | Outdated and unresolved |
|---|---|---|---|---|---|---|
| All | 1,250 | 1,216 (97.3%) | 22 (1.8%) | 1 (0.1%) | 7 (0.6%) | 4 (0.3%) |
| On code | 583 | 562 (96.4%) | 10 (1.7%) | 0 | 7 (1.2%) | 4 (0.7%) |
| On documents | 667 | 654 (98.1%) | 12 (1.8%) | 1 (0.1%) | 0 | 0 |

How the 1,216 fixed threads were closed:

| How | Threads |
|---|---|
| Resolved by the tool's own fix check (a fresh model session judged the defect gone) | 765 |
| A reply in a Fixed form the gate accepts, thread resolved | 272 |
| A reply in a Fixed form the gate accepts, thread left unresolved | 17 |
| A reply in looser fix wording, thread resolved | 115 |
| A reply in looser fix wording, thread left unresolved | 7 |
| Resolved by Thomas Sodon's account or an agent's account, with no fix wording | 40 |

## Method

### The labeled sample

- **Pool.** The pool was the 433 inline findings on code files from reviews with the disprove pass (`verify-findings`) on, out of the 1,250 inline findings posted in the window. Files with a document extension were left out. The 433 come from 10 of the 13 repositories: 24 from the 2 public ones and 409 from 8 private ones.
- **Draw.** The draw was `random.Random(20261223).sample(range(433), 60)`. The pool is in the order the metrics script listed the findings, repository by repository. The metrics script made the draw before any finding was labeled, and the sample was used as drawn. It is a simple random sample, not stratified by repository.
- **What a reader can check.** The draw itself can be checked. So can the fact that the public findings it picks (pool positions 320 and 324, out of public positions 303 to 326) are the two published rows. The order of the private positions isn't published, so which private finding sits at each position can't be checked from outside. The script also checks that the published second-pass order is the one its seed gives, but whether the second pass followed it can't be checked from outside.
- **First pass.** Each finding was labeled from its review thread and from the commits pushed to its PR after it, read with the GitHub API. There were five labels: correct-fixed, correct-tracked-or-deferred, correct-disputed-by-author, wrong (a false positive) and unclear.
  - A finding counted as **correct** when the failure it describes can happen as stated and is unwanted, given what the code is for. Small slips in detail were allowed.
  - It counted as **wrong** when the failure can't happen as described, or is intended or harmless.
  - **Unclear** was for findings the evidence couldn't settle.
  - Whether a finding was fixed did not decide whether it was correct. Each claim was checked against the reviewed code and, where there was one, the fix.
- **Second pass.** Each finding was judged again as correct, wrong or unclear, in a shuffled order (`random.Random(60223)`). This pass used only the finding and the code at the commit it reviewed, not the replies or the later commits. When a finding relied on code in another file, that file was read at the same commit.
- **Who labeled.** Both passes were made by an AI model (Claude). The same AI model also did the 13 documentation checks, settled the one disagreement and read who wrote each PR and fix. No person re-checked any of it.
- **Outside tools.** 13 findings make a claim about how an outside tool or standard behaves. These include a language runtime, a test runner, a linter, a browser protocol, a code host and a published guideline. Each claim was checked against that tool's official documentation or source on 2026-12-23, and every check supported the label.
- **Settling.** The passes agreed on 59 of 60 findings. On the other one, the first pass said wrong and the second said unclear, because whether the failure can happen depends on infrastructure the code doesn't show. The code couldn't settle it.
  - A reply in the thread, from the PR author's account, gave those facts. They rule out the failure as the finding describes it, though a rarer, time-limited version of it could still happen.
  - So the finding was labeled wrong, with low confidence. The facts in the reply can't be checked from the repository.
- **Who wrote the PR and the fix.** This was read from each PR's description and from commit trailers (`Co-Authored-By: Claude …` and `Claude-Session:` lines). Markers of other AI coding tools were searched for, and none were found.
- **Precision.** Precision is correct / (correct + wrong). Unclear findings are left out of it and reported separately. Each figure comes with a Wilson 95% interval.
- **Fix links.** Both public PRs were squash-merged, so each fix commit sits in its PR's history, not in main's. `public_findings.tsv` also links the squash commit that took each PR into main. For PR #29, the fix named in the reply (`7aea057`) was later rebased into the PR as `fdae8d0`, and both are linked.

### The review counts

- **Source.** A metrics script computed the counts on 2026-12-23 from the review threads and the review runs' Actions logs, read with the GitHub API. That script and its per-repository inputs aren't published, because 11 of the 13 repositories are private.
- **What counts as a review.** A review is a run of a review workflow that wasn't cancelled and whose latest attempt finished at least one Claude session. A re-run of the same run counts once, and each push counts again.
- **What counts as a finding.** A posted finding is an inline thread that the tool opened in its finding format, or an overflow finding in the review body. A reply saying a defect persists is not a new finding.
- **Outcomes.** These were read from each thread's final state and its replies, with the newest meaningful reply deciding.
  - **Fixed:** resolved by the tool's fix check, answered with a fix reply, or resolved from Thomas Sodon's account or an agent's account with no dispute or tracking wording.
  - **Disputed:** a reply in a dispute form, or wording such as "not a bug", "by design" or "won't fix".
  - **Tracked:** a reply that points to an issue.
  - **Open:** unresolved, with none of those answers. **Outdated and unresolved** is the same, on a thread GitHub marks as outdated.
- **Older threads.** Before 0.3.0 (2026-12-17), any reply cleared the gate, so older outcomes are read from the reply text, not from the tool's state. Reply text in most of the inputs was cut to 200 characters, so an answer that starts later in a reply can be missed.

## Files

- `README.md`: this file.
- `accuracy.py`: checks the data and prints the counts, shares and intervals in this README. It needs only the standard library, and Python 3.9, 3.12, 3.13 and 3.14 give the same output. It exits with status 1 if any check fails.
- `accuracy_output.txt`: what `accuracy.py` printed for this commit.
- `sample.json`: the seed, the pool rule and size, the 60 pool positions in draw order, and the order in which the second pass judged the sample. It also gives the pool position and thread link of each of the 24 pool findings in public repositories.
- `aggregate.json`: label counts for the sample overall and by group, severity and PR writer. It also holds the findings with a fix or follow-up commit and who made those commits, the distinct PRs and commits behind the sample and who made them, the counts for each pass, how the passes compare, the one settled disagreement, and the low-confidence and documentation-checked findings.
- `public_findings.tsv`: one row for each sampled finding in a public repository. Each row has links to the thread, the PR and the fix commit, both passes' labels and notes, and who wrote the PR and the fix.
- `reviews.json`: the review-level counts, as totals only.

To check the numbers, run this from the repository root:

```
python3 -I docs/accuracy/accuracy.py
```

To confirm the output matches the committed copy, run:

```
python3 -I docs/accuracy/accuracy.py | diff - docs/accuracy/accuracy_output.txt
```
