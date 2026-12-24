"""Recompute the Answerable accuracy figures from the published data, and check that the data agrees.

Run from anywhere, standard library only:

    python3 -I accuracy.py            # reads the files next to this script
    python3 -I accuracy.py <dir>      # or the files in <dir>

It reads sample.json, aggregate.json, public_findings.tsv and reviews.json, and exits 1 if any check fails.
accuracy_output.txt is what it printed for this commit.

The labeled sample: it checks that the seeded draw gives the published pool positions, that the public
findings it draws are exactly the published rows, and that every count adds up. Then it prints the label
counts and precision = correct / (correct + wrong), with unclear findings left out and a Wilson 95%
interval: overall, by who wrote the PR, by group and severity, and for each labeling pass alone. It also
prints how many distinct PRs and fix commits are behind the sample and who made them, the agreement
between the two passes with Cohen's kappa, and a worst case that counts every low-confidence label as wrong.

The reviews: it checks that the review-level counts add up and match the sample's pool, then prints the
shares the README quotes. Most of the data behind those counts is in private repositories, so here they
can only be checked against each other.
"""
import csv
import json
import math
import os
import random
import statistics
import sys

LABELS = ["correct-fixed", "correct-tracked-or-deferred", "correct-disputed-by-author", "wrong", "unclear"]
OUTCOMES = ["fixed", "disputed", "tracked", "open", "outdated_unresolved"]
KIND_NAMES = {"code": "code", "document": "documents"}
Z = statistics.NormalDist().inv_cdf(0.975)  # 1.95996...
failures = []


def check(ok, what):
    print(("ok    " if ok else "FAIL  ") + what)
    if not ok:
        failures.append(what)


def wilson(k, n, z=Z):
    """Wilson score interval for k successes in n trials."""
    if n == 0:
        return (float("nan"), float("nan"))
    p = k / n
    centre = (p + z * z / (2 * n)) / (1 + z * z / n)
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return (max(0.0, centre - half), min(1.0, centre + half))


def correct(c):
    return sum(v for k, v in c.items() if k.startswith("correct"))


def precision_line(name, c):
    good, bad, unclear = correct(c), c.get("wrong", 0), c.get("unclear", 0)
    judged = good + bad
    if judged == 0:
        return f"{name}: no findings"
    lo, hi = wilson(good, judged)
    return (f"{name}: {good}/{judged} = {100 * good / judged:.1f}% "
            f"(Wilson 95%: {100 * lo:.1f}%-{100 * hi:.1f}%), unclear excluded: {unclear}")


def share(k, n):
    return f"{k} of {n} ({100 * k / n:.1f}%)"


def tally(cells, side):
    out = {}
    for c in cells:
        out[c[side]] = out.get(c[side], 0) + c["findings"]
    return out


def check_sample(sample, agg, public):
    n = sample["sample_size"]
    positions = sample["sample_pool_positions_in_draw_order"]
    draw = random.Random(sample["seed"]).sample(range(sample["pool_size"]), n)
    check(draw == positions, f"random.Random({sample['seed']}).sample(range({sample['pool_size']}), {n}) "
                             "gives the published pool positions")
    order = list(range(1, n + 1))
    random.Random(sample["second_pass_order_seed"]).shuffle(order)
    check(order == sample["second_pass_judging_order"],
          f"random.Random({sample['second_pass_order_seed']}).shuffle gives the published second-pass order")
    pool_repos = sample["pool_repositories"]
    check(sum(pool_repos["public"].values()) + pool_repos["8 private repositories"] == sample["pool_size"],
          "the pool's repositories add up to the pool")
    pool_public = {int(p["pool_position"]): p["thread_url"] for p in sample["pool_public_findings"]}
    check(len(pool_public) == sum(pool_repos["public"].values()),
          "the public pool list has one entry for each pool finding in a public repository")
    drawn_public = sorted(set(positions) & set(pool_public))
    check(drawn_public == sorted(int(r["pool_position"]) for r in public),
          f"the draw takes {len(drawn_public)} of the {len(pool_public)} public findings in the pool, "
          "and those are exactly the published rows")
    for row in public:
        i, k = int(row["pool_position"]), int(row["n"])
        check(positions[k - 1] == i, f"public finding {k} ({row['thread_url']}) is draw {k}, pool position {i}")
        check(pool_public.get(i) == row["thread_url"], f"pool position {i} is that thread in the public pool list")
        check(row["final_label"] in LABELS, f"public finding {k} has a known label ({row['final_label']})")

    final = agg["final_labels"]
    check(sum(final.values()) == n == agg["sample_size"], f"final labels add up to {n}")
    groups = agg["by_group"]
    check(sum(sum(g.values()) for g in groups.values()) == n, "the groups add up to the sample")
    for label in LABELS:
        check(sum(g[label] for g in groups.values()) == final[label], f"groups add up for {label}")
        check(sum(s[label] for s in agg["by_severity"].values()) == final[label], f"severities add up for {label}")
        check(sum(w[label] for w in agg["by_pr_writer"].values()) == final[label], f"PR writers add up for {label}")
    pub_group = next(v for k, v in groups.items() if k.startswith("public"))
    for label in LABELS:
        check(sum(1 for r in public if r["final_label"] == label) == pub_group[label],
              f"public rows match the public group for {label}")
    cells = agg["pass_agreement_cells"]
    check(sum(c["findings"] for c in cells) == n, "agreement cells add up to the sample")
    p1, p2 = tally(cells, "pass1"), tally(cells, "pass2")
    p1_expected = {"correct": correct(agg["pass1_labels"]), "wrong": agg["pass1_labels"]["wrong"],
                   "unclear": agg["pass1_labels"]["unclear"]}
    check(all(p1.get(k, 0) == v for k, v in p1_expected.items()), "agreement cells match the first pass")
    check(all(p2.get(k, 0) == v for k, v in agg["pass2_correctness"].items()), "agreement cells match the second pass")
    check(sum(agg["correct_fixed_findings_by_fix_writer"].values()) == final["correct-fixed"],
          "fix writers add up to the correct-fixed findings")
    fixes = agg["findings_by_fix_commit_role"]
    check(sum(fixes.values()) == n and fixes["fix"] == final["correct-fixed"],
          "findings by fix commit add up to the sample, with one fix for each correct-fixed finding")
    with_commit = n - fixes["none"]
    commit_writers = agg["findings_with_a_fix_or_follow_up_commit_by_writer"]
    check(sum(commit_writers.values()) == with_commit,
          "every finding with a fix or follow-up commit has a commit writer")

    # Several sampled findings can sit on one PR, and one commit can answer several findings, so the distinct
    # PRs and commits are counted on their own. They can't outnumber the findings they come from.
    d = agg["distinct_prs_and_commits"]
    prs, multi_prs = d["prs"], d["prs_with_more_than_one_sampled_finding"]
    check(sum(d["prs_by_writer"].values()) == prs, "distinct PRs by writer add up")
    check(multi_prs <= prs and prs + multi_prs <= n and (multi_prs > 0 or prs == n),
          f"the {n} findings sit on {prs} distinct PRs: no more PRs than findings, "
          f"and the {multi_prs} PRs with more than one finding fit")
    check(set(d["prs_by_writer"]) == set(agg["by_pr_writer"])
          and all(d["prs_by_writer"][w] <= sum(c.values())
                  and (d["prs_by_writer"][w] == 0) == (sum(c.values()) == 0)
                  for w, c in agg["by_pr_writer"].items()),
          "each PR writer has PRs exactly when it has findings, and no more PRs than findings")
    commits, multi_commits = d["fix_or_follow_up_commits"], d["commits_answering_more_than_one_sampled_finding"]
    by_writer = d["fix_or_follow_up_commits_by_writer"]
    check(sum(by_writer.values()) == commits, "distinct fix or follow-up commits by writer add up")
    check(multi_commits <= commits and commits + multi_commits <= with_commit
          and (multi_commits > 0 or commits == with_commit),
          f"the {with_commit} findings with a fix or follow-up commit come from {commits} distinct commits: "
          f"no more commits than findings, and the {multi_commits} commits answering more than one finding fit")
    check(set(by_writer) == set(commit_writers)
          and all(by_writer[w] <= k and (by_writer[w] == 0) == (k == 0) for w, k in commit_writers.items()),
          "each commit writer has commits exactly when it has findings, and no more commits than findings")
    low = agg["low_confidence_in_either_pass"]
    check(sum(low["final_labels"].values()) == low["findings"], "the low-confidence findings add up")
    check(sum(agg["confidence_final"].values()) == n, "the final confidence levels add up to the sample")
    docs = agg["labels_resting_on_outside_documentation"]
    check(sum(docs["final_labels"].values()) == docs["findings"], "the documentation-checked findings add up")


def check_reviews(rev, sample):
    repos = rev["repositories"]
    check(len(repos["public"]) + repos["private"] == repos["with_reviews"]
          == int(sample["source_repositories"].split()[0]),
          "public and private repositories add up, and match the sample's source repositories")
    r = rev["reviews"]
    check(sum(r["by_disprove_pass"].values()) == r["total"], "reviews with and without the disprove pass add up")
    check(sum(r["by_pr_opener"].values()) == r["total"], "reviews by who opened the PR add up")
    check(0 <= r["posted_nothing"] <= r["total"], "reviews that posted nothing are a part of all reviews")
    pr = rev["pull_requests"]
    check(pr["as_counted_by_the_metrics_script"] - 1 + len(pr["release_please_prs"]) == pr["distinct"],
          "the PR count with the release-please correction adds up")
    marker = rev["claude_code_marker"]
    check(0 <= marker["with_marker"] <= marker["prs"], "PRs with a Claude Code marker are a part of those PRs")
    inline = rev["findings_posted"]["inline"]
    check(sum(rev["inline_by_severity"].values()) == inline, "inline findings by severity add up")
    kinds = rev["inline_outcomes"]
    check(sum(k["findings"] for k in kinds.values()) == inline, "inline findings on code and on documents add up")
    for kind, o in kinds.items():
        check(sum(o[b] for b in OUTCOMES) == o["findings"],
              f"outcomes add up for findings on {KIND_NAMES.get(kind, kind)}")
    fixed = sum(o["fixed"] for o in kinds.values())
    check(sum(rev["fixed_how"].values()) == fixed, "the ways fixed threads were closed add up")
    check(0 <= rev["threads_with_a_reply_signed_by_claude_code"] <= inline,
          "threads with a Claude Code reply are a part of the inline findings")
    era = rev["inline_by_disprove_pass"]
    check(sum(era["on"].values()) + era["off"] + era["unknown"] == inline,
          "inline findings by disprove pass add up")
    check(inline == sample["all_inline_findings_in_window"], "the inline findings match the sample's window")
    check(era["on"]["code"] == sample["pool_size"],
          "the sample's pool is the inline code findings from reviews with the disprove pass on")
    d = rev["disprove_pass"]
    check(d["reviews_judged"] + d["left_out_because_verification_failed"] == r["by_disprove_pass"]["on"],
          "judged reviews and those left out add up to the reviews with the disprove pass on")
    check(d["reviews_with_the_summary_line"] <= d["reviews_that_proposed_something"] <= d["reviews_judged"],
          "reviews with the summary line are a part of those that proposed something")
    check(d["refuted"] + d["revised"] <= d["proposed"], "refuted and revised findings are a part of those proposed")


def report_sample(agg):
    final = agg["final_labels"]
    n = agg["sample_size"]
    print("\nLabels (final)")
    for label in LABELS:
        print(f"  {label}: {final[label]}")
    print("\nPrecision")
    print("  " + precision_line(f"All {n}", final))
    for writer, c in agg["by_pr_writer"].items():
        print("  " + precision_line(f"Findings on PRs written by {writer}", c))
    for name, c in agg["by_group"].items():
        print("  " + precision_line(name, c))
    for sev, c in agg["by_severity"].items():
        print("  " + precision_line(f"severity {sev}", c))
    print("  " + precision_line("First pass alone", agg["pass1_labels"]))
    print("  " + precision_line("Second pass alone", agg["pass2_correctness"]))

    fixes = agg["findings_by_fix_commit_role"]
    d = agg["distinct_prs_and_commits"]
    print("\nWho wrote the PRs and the fixes")
    print(f"  PRs behind the {n} findings: {d['prs']} ({d['prs_with_more_than_one_sampled_finding']} of them with "
          "more than one sampled finding); by writer: "
          + ", ".join(f"{k} {v}" for k, v in d["prs_by_writer"].items()))
    print(f"  Findings with a fix or follow-up commit: {n - fixes['none']} ("
          + ", ".join(f"{k} {v}" for k, v in fixes.items() if k != "none")
          + f"); findings with no fix commit: {fixes['none']}")
    print("  Those findings by who made their commit: "
          + ", ".join(f"{k} {v}" for k, v in agg["findings_with_a_fix_or_follow_up_commit_by_writer"].items()))
    print(f"  Distinct fix or follow-up commits behind them: {d['fix_or_follow_up_commits']} "
          f"({d['commits_answering_more_than_one_sampled_finding']} of them answer more than one sampled finding); "
          "made with: " + ", ".join(f"{k} {v}" for k, v in d["fix_or_follow_up_commits_by_writer"].items()))

    cells = agg["pass_agreement_cells"]
    p1, p2 = tally(cells, "pass1"), tally(cells, "pass2")
    agree = sum(c["findings"] for c in cells if c["pass1"] == c["pass2"])
    expected = sum(p1.get(k, 0) * p2.get(k, 0) for k in ("correct", "wrong", "unclear")) / (n * n)
    observed = agree / n
    kappa = (observed - expected) / (1 - expected) if expected < 1 else float("nan")
    print("\nAgreement between the passes (correct / wrong / unclear)")
    print(f"  {agree}/{n} = {100 * observed:.1f}%; Cohen's kappa {kappa:.2f} "
          f"(chance agreement {100 * expected:.1f}%, so kappa says little when nearly every label is the same)")
    for d in agg["disagreements_settled"]:
        print(f"  settled: {d['group']}: first pass {d['pass1']}, second pass {d['pass2']}, final {d['final']}")

    low = agg["low_confidence_in_either_pass"]
    good_low = correct(low["final_labels"])
    worst = dict(final)
    worst["wrong"] = final["wrong"] + good_low
    worst["correct-fixed"] = correct(final) - good_low
    for k in ("correct-tracked-or-deferred", "correct-disputed-by-author"):
        worst[k] = 0
    print(f"\nWorst case: the {low['findings']} findings with a low-confidence label in either pass all counted wrong")
    print("  " + precision_line(f"All {n}", worst))

    docs = agg["labels_resting_on_outside_documentation"]
    print(f"\nLabels resting on how an outside tool behaves: {docs['findings']} "
          f"(checked against its documentation or source, {docs['checked'].split(',')[0]})")
    print("  " + precision_line("Those findings", docs["final_labels"]))


def report_reviews(rev):
    r, pr, repos = rev["reviews"], rev["pull_requests"], rev["repositories"]
    total = r["total"]
    print(f"\nThe {total} reviews ({rev['window']}): acceptance, not accuracy")
    print(f"  {total} reviews on {pr['distinct']} PRs in {repos['with_reviews']} repositories "
          f"({len(repos['public'])} public, {repos['private']} private)")
    print(f"  PRs as the metrics script counts them: {pr['as_counted_by_the_metrics_script']}; "
          f"release-please PRs it counts as one: {len(pr['release_please_prs'])}")
    on, off = r["by_disprove_pass"]["on"], r["by_disprove_pass"]["off"]
    print(f"  With the disprove pass on: {on}; off: {off}")
    print("  By who opened the PR: " + "; ".join(f"{k}: {v}" for k, v in r["by_pr_opener"].items()))
    print(f"  Reviews that posted nothing: {share(r['posted_nothing'], total)}")
    m = rev["claude_code_marker"]
    print(f"  PRs with a Claude Code marker ({m['scope']}): {share(m['with_marker'], m['prs'])}")
    posted = rev["findings_posted"]
    inline = posted["inline"]
    print(f"  Findings posted: {inline + posted['overflow_in_review_body']} "
          f"({inline} inline, {posted['overflow_in_review_body']} overflow in the review body)")
    print("  Inline by severity: " + ", ".join(f"{k} {v}" for k, v in rev["inline_by_severity"].items()))
    kinds = rev["inline_outcomes"]
    print(f"  Inline on documents: {share(kinds['document']['findings'], inline)}; "
          f"on code: {share(kinds['code']['findings'], inline)}")
    every = {b: sum(o[b] for o in kinds.values()) for b in OUTCOMES}
    rows = [("all", every, inline)] + [(KIND_NAMES.get(k, k), o, o["findings"]) for k, o in kinds.items()]
    for name, o, n in rows:
        print(f"  Outcomes, {name}: fixed {share(o['fixed'], n)}, "
              + ", ".join(f"{b.replace('_', ' and ')} {o[b]} ({100 * o[b] / n:.1f}%)" for b in OUTCOMES[1:]))
    auto = rev["fixed_how"]["resolved by the tool's own fix check"]
    print(f"  Resolved by the tool's own fix check: {share(auto, inline)}")
    print(f"  Threads with a reply signed by Claude Code: "
          f"{share(rev['threads_with_a_reply_signed_by_claude_code'], inline)}")
    era = rev["inline_by_disprove_pass"]
    print(f"  Inline from reviews with the disprove pass on: {sum(era['on'].values())} "
          f"({era['on']['code']} on code, the sample's pool; {era['on']['document']} on documents)")
    d = rev["disprove_pass"]
    print(f"  Disprove pass, {d['basis']}: {d['reviews_judged']} reviews; proposed {d['proposed']}; "
          f"refuted {share(d['refuted'], d['proposed'])}; revised {share(d['revised'], d['proposed'])}")
    print(f"  Proposed count read from the summary line in {d['reviews_with_the_summary_line']} of the "
          f"{d['reviews_that_proposed_something']} reviews that proposed anything, and rebuilt in the rest")


def main():
    here = sys.argv[1] if len(sys.argv) > 1 else os.path.dirname(os.path.abspath(__file__))

    def load(name):
        with open(os.path.join(here, name), encoding="utf-8") as fh:
            return json.load(fh)

    sample, agg, rev = load("sample.json"), load("aggregate.json"), load("reviews.json")
    with open(os.path.join(here, "public_findings.tsv"), encoding="utf-8") as fh:
        public = list(csv.DictReader(fh, delimiter="\t"))

    print("Checks: the labeled sample")
    check_sample(sample, agg, public)
    print("\nChecks: the reviews")
    check_reviews(rev, sample)
    report_sample(agg)
    report_reviews(rev)

    if failures:
        print(f"\n{len(failures)} check(s) failed")
        return 1
    print("\nAll checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
