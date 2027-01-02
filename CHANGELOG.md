# Changelog

## [0.4.1](https://github.com/thomas-sodon/answerable-ai-review/compare/v0.4.0...v0.4.1) (2027-01-02)


### Features

* give a finding outside the diff a thread on the nearest line ([#49](https://github.com/thomas-sodon/answerable-ai-review/issues/49)) ([926bc79](https://github.com/thomas-sodon/answerable-ai-review/commit/926bc79dcffd9e250683af85eccbab81905af599))
* look for every defect, and refute the defect rather than its example ([#48](https://github.com/thomas-sodon/answerable-ai-review/issues/48)) ([5e3a46e](https://github.com/thomas-sodon/answerable-ai-review/commit/5e3a46e545680f24e7505340544ce3f4e612336b))


### Bug Fixes

* close findings about a pull request's description once it is corrected ([#52](https://github.com/thomas-sodon/answerable-ai-review/issues/52)) ([3f1d2ac](https://github.com/thomas-sodon/answerable-ai-review/commit/3f1d2acb956f5bdf5274bc36a3670d48fae9a2d1))
* close fixed threads their author linked, and stop repeats on long pull requests ([#53](https://github.com/thomas-sodon/answerable-ai-review/issues/53)) ([1a45eb8](https://github.com/thomas-sodon/answerable-ai-review/commit/1a45eb8afd4cf2eb92293c2a4e6b73b98da23a1a))
* go on when the model wraps its answer in a made-up tool call ([#50](https://github.com/thomas-sodon/answerable-ai-review/issues/50)) ([9041a58](https://github.com/thomas-sodon/answerable-ai-review/commit/9041a583002e5cef7df9faf8c8aed732a63393cc))

## [0.4.0](https://github.com/thomas-sodon/answerable-ai-review/compare/v0.3.0...v0.4.0) (2026-12-24)


### ⚠ BREAKING CHANGES

* pull requests 0.3.0 passed can turn red, and some workflows need a change; Upgrading in docs/REFERENCE.md lists each change
* the action now applies the default branch's answerable.toml, which 0.3.0's action ignored, and every job needs contents: read; a failed read, or a settings file over 64 KB, a symlink or a directory, stops the run with exit 1, and config: off reads none
* a REVIEW.md (else .github/answerable/REVIEW.md) and .github/answerable/learnings.md on the default branch now steer the review, and one that can't be read stops it with exit 1; instructions-file: off and learnings-file: off read none
* the review and --dry-run stop with exit 1 when credentials are readable in the working directory, such as the token actions/checkout leaves in .git/config without persist-credentials: false
* dry-run, verify-findings, dedupe-findings and resolve-fixed-threads take only true, false or nothing; any other value, such as True or yes, stops the run instead of quietly using the default
* ANSWERABLE_REQUIRE_COMMENT_REPLIES, and require_comment_replies in a settings file, no longer turn a review step into the reply check; use mode: replies
* a reply by anyone that starts like *defect persists*, *resolved automatically*, *Dispute accepted* or *Dispute not accepted* makes the thread need an answer again, and an answer, dispute or link that someone who can't answer edited no longer counts
* a run reads at most 50 people's permissions; past that, a reply or resolve that would answer doesn't count, and nothing by someone past the budget keeps a dispute from being checked or a bug from being raised again
* threads someone else started, open or with a dispute the reviewer accepted, no longer keep a finding from being posted, and a bug found again on a resolved one is posted as a new comment instead of reopening it
* a finding 6 to 20 lines from the reviewer's own thread that isn't outdated is now posted
* a bug found again on the reviewer's own outdated thread gets a *defect persists* reply there and fails the review, and an answer given before that reply no longer counts
* a comment by a bot, the pull request's author or someone without write access no longer holds back a nit or suggestion that fails the check
* a *tracked in* reply by the pull request's author no longer holds a finding back
* an ai-review issue holds a finding back only when the reviewer opened it with the finding's file on its File line, or a person with write access who isn't the author opened it naming the file and two words of the title, and nobody else edited it
* when someone who can answer resolves a thread after *Dispute not accepted* and a later review finds the bug again, it files an issue and replies *Tracked in #N*, and reopens the thread if the issue can't be filed
* a dispute on a thread that, say, a fork's author resolved is now checked against the code, and a reason the code contradicts unresolves the thread until it is answered again
* a resolve by the bot that posted a finding counts only when it is the token's account or in trusted-bots, so run the review and replies jobs under the same token
* a reply by anyone that mentions an issue, such as see #N, fixed by #N or an issue URL, now keeps the fix check from resolving the thread, so a person closes it
* .lock files other than known lockfiles are now reviewed, and a .min.js, .min.css or generated file is left out only when its content shows it, so more findings can be posted
* the reply check fails with result withheld while another open pull request at the same commit has an unanswered blocking finding, or while a pull request from a fork and one from this repository share that commit, and stops with exit 1 past 5,000 open pull requests or 10 others at the commit
* a pull request whose reviews, threads, comments or replies need more than 50 pages of 100 now stops the run with exit 1
* the review is posted on the commit it read; when a force-push takes that commit out of the pull request during the run, or the head moves during each of three reads of the diff, nothing is posted and the run fails with exit 1
* when the working directory's HEAD is neither the reviewed commit nor the merge commit actions/checkout makes, fixed threads are no longer resolved and still need an answer

### Features

* add a prompt for AI agents to each finding with agent-prompt ([5efbcfa](https://github.com/thomas-sodon/answerable-ai-review/commit/5efbcfabae734fbd34d6b4addc74a28766d26b13))
* add team instructions, noise control, gate policy and exports ([5efbcfa](https://github.com/thomas-sodon/answerable-ai-review/commit/5efbcfabae734fbd34d6b4addc74a28766d26b13))
* add the /answerable review, recheck and help comment commands ([5efbcfa](https://github.com/thomas-sodon/answerable-ai-review/commit/5efbcfabae734fbd34d6b4addc74a28766d26b13))
* check a dispute on a thread someone who can't answer resolved ([5efbcfa](https://github.com/thomas-sodon/answerable-ai-review/commit/5efbcfabae734fbd34d6b4addc74a28766d26b13))
* check true-or-false inputs ([5efbcfa](https://github.com/thomas-sodon/answerable-ai-review/commit/5efbcfabae734fbd34d6b4addc74a28766d26b13))
* choose the model, a fallback model and the effort, and cap cost, turns and time per run ([5efbcfa](https://github.com/thomas-sodon/answerable-ai-review/commit/5efbcfabae734fbd34d6b4addc74a28766d26b13))
* choose what fails the gate with fail-on, resolvers, observe, on-error and fail-on-incomplete ([5efbcfa](https://github.com/thomas-sodon/answerable-ai-review/commit/5efbcfabae734fbd34d6b4addc74a28766d26b13))
* clean what the model writes before posting it, and, with verification on, post a one-click suggestion only when the verifier judged it a correct, minimal fix ([5efbcfa](https://github.com/thomas-sodon/answerable-ai-review/commit/5efbcfabae734fbd34d6b4addc74a28766d26b13))
* count a tracking issue only when the reviewer or another writer opened it ([5efbcfa](https://github.com/thomas-sodon/answerable-ai-review/commit/5efbcfabae734fbd34d6b4addc74a28766d26b13))
* follow review-instructions, per-path instructions and exclusions, and write in the language you choose ([5efbcfa](https://github.com/thomas-sodon/answerable-ai-review/commit/5efbcfabae734fbd34d6b4addc74a28766d26b13))
* follow REVIEW.md and a learnings file from the default branch as the team's instructions ([5efbcfa](https://github.com/thomas-sodon/answerable-ai-review/commit/5efbcfabae734fbd34d6b4addc74a28766d26b13))
* give each finding a category, a confidence, a trigger and the team rule it applies, and say when its defect was already there ([5efbcfa](https://github.com/thomas-sodon/answerable-ai-review/commit/5efbcfabae734fbd34d6b4addc74a28766d26b13))
* give the model the pull request's text as data, in tags named at random for each run, with hidden characters removed ([5efbcfa](https://github.com/thomas-sodon/answerable-ai-review/commit/5efbcfabae734fbd34d6b4addc74a28766d26b13))
* give the review AGENTS.md, CLAUDE.md and copilot-instructions from the default branch, linked issues and other checked-out directories as context ([5efbcfa](https://github.com/thomas-sodon/answerable-ai-review/commit/5efbcfabae734fbd34d6b4addc74a28766d26b13))
* hold a finding back only at its place ([5efbcfa](https://github.com/thomas-sodon/answerable-ai-review/commit/5efbcfabae734fbd34d6b4addc74a28766d26b13))
* hold back findings by severity, confidence, category, pre-existing code or a per-run cap, or with one profile ([5efbcfa](https://github.com/thomas-sodon/answerable-ai-review/commit/5efbcfabae734fbd34d6b4addc74a28766d26b13))
* ignore the pull request author's tracked-in replies when holding findings ([5efbcfa](https://github.com/thomas-sodon/answerable-ai-review/commit/5efbcfabae734fbd34d6b4addc74a28766d26b13))
* keep a thread with any issue link out of the fix check ([5efbcfa](https://github.com/thomas-sodon/answerable-ai-review/commit/5efbcfabae734fbd34d6b4addc74a28766d26b13))
* know the reviewer by its token ([5efbcfa](https://github.com/thomas-sodon/answerable-ai-review/commit/5efbcfabae734fbd34d6b4addc74a28766d26b13))
* leave out lockfiles by name and generated or minified files by their content ([5efbcfa](https://github.com/thomas-sodon/answerable-ai-review/commit/5efbcfabae734fbd34d6b4addc74a28766d26b13))
* let a copy of a reviewer's note, or an edit by someone who can't answer, undo an answer ([5efbcfa](https://github.com/thomas-sodon/answerable-ai-review/commit/5efbcfabae734fbd34d6b4addc74a28766d26b13))
* let only other writers' comments hold a nit or suggestion back ([5efbcfa](https://github.com/thomas-sodon/answerable-ai-review/commit/5efbcfabae734fbd34d6b4addc74a28766d26b13))
* let only the `mode` input pick the reply check in the action ([5efbcfa](https://github.com/thomas-sodon/answerable-ai-review/commit/5efbcfabae734fbd34d6b4addc74a28766d26b13))
* let threads someone else started hold nothing back ([5efbcfa](https://github.com/thomas-sodon/answerable-ai-review/commit/5efbcfabae734fbd34d6b4addc74a28766d26b13))
* narrow the review with include-paths, exclude-paths and the default branch's .gitattributes, and warn about changes to sensitive paths ([5efbcfa](https://github.com/thomas-sodon/answerable-ai-review/commit/5efbcfabae734fbd34d6b4addc74a28766d26b13))
* post the review on the commit it reviewed ([5efbcfa](https://github.com/thomas-sodon/answerable-ai-review/commit/5efbcfabae734fbd34d6b4addc74a28766d26b13))
* raise a bug found again on the reviewer's own outdated thread ([5efbcfa](https://github.com/thomas-sodon/answerable-ai-review/commit/5efbcfabae734fbd34d6b4addc74a28766d26b13))
* read answerable.toml from the default branch in every mode of the action ([5efbcfa](https://github.com/thomas-sodon/answerable-ai-review/commit/5efbcfabae734fbd34d6b4addc74a28766d26b13))
* read at most 50 people's permissions per run ([5efbcfa](https://github.com/thomas-sodon/answerable-ai-review/commit/5efbcfabae734fbd34d6b4addc74a28766d26b13))
* read every page of reviews, threads and comments, up to 50 pages ([5efbcfa](https://github.com/thomas-sodon/answerable-ai-review/commit/5efbcfabae734fbd34d6b4addc74a28766d26b13))
* review a branch or the working tree before opening a pull request with answerable --local ([5efbcfa](https://github.com/thomas-sodon/answerable-ai-review/commit/5efbcfabae734fbd34d6b4addc74a28766d26b13))
* review a pull request GitHub refuses to diff as too large from its list of changed files ([5efbcfa](https://github.com/thomas-sodon/answerable-ai-review/commit/5efbcfabae734fbd34d6b4addc74a28766d26b13))
* run on Amazon Bedrock, Google Vertex AI, Microsoft Foundry, an LLM gateway or GitHub Enterprise Server ([5efbcfa](https://github.com/thomas-sodon/answerable-ai-review/commit/5efbcfabae734fbd34d6b4addc74a28766d26b13))
* run the fix check only on the reviewed commit's checkout ([5efbcfa](https://github.com/thomas-sodon/answerable-ai-review/commit/5efbcfabae734fbd34d6b4addc74a28766d26b13))
* run the reply check for the queued pull request in a merge queue ([5efbcfa](https://github.com/thomas-sodon/answerable-ai-review/commit/5efbcfabae734fbd34d6b4addc74a28766d26b13))
* sign review markers with marker-key, pass an unchanged diff on the last signed verdict, and fail on edited reviews with tamper-check ([5efbcfa](https://github.com/thomas-sodon/answerable-ai-review/commit/5efbcfabae734fbd34d6b4addc74a28766d26b13))
* skip drafts, labelled pull requests, other base branches and chosen authors ([5efbcfa](https://github.com/thomas-sodon/answerable-ai-review/commit/5efbcfabae734fbd34d6b4addc74a28766d26b13))
* stop the review when Claude could read credentials in the checkout ([5efbcfa](https://github.com/thomas-sodon/answerable-ai-review/commit/5efbcfabae734fbd34d6b4addc74a28766d26b13))
* track an overruled rejection with an ai-review issue ([5efbcfa](https://github.com/thomas-sodon/answerable-ai-review/commit/5efbcfabae734fbd34d6b4addc74a28766d26b13))
* withhold a pass while another open pull request shares the head commit ([5efbcfa](https://github.com/thomas-sodon/answerable-ai-review/commit/5efbcfabae734fbd34d6b4addc74a28766d26b13))
* write a job summary and step outputs, and export findings as JSON or SARIF and session transcripts for debugging ([5efbcfa](https://github.com/thomas-sodon/answerable-ai-review/commit/5efbcfabae734fbd34d6b4addc74a28766d26b13))


### Bug Fixes

* fit every review body, comment and reply within GitHub's size limit, so a long review no longer fails the run ([5efbcfa](https://github.com/thomas-sodon/answerable-ai-review/commit/5efbcfabae734fbd34d6b4addc74a28766d26b13))


### Documentation

* accuracy data from 1,417 reviews and a labeled sample ([#47](https://github.com/thomas-sodon/answerable-ai-review/issues/47)) ([4460eb7](https://github.com/thomas-sodon/answerable-ai-review/commit/4460eb7bc2e10aeb32ffb2cc362b303bfc6b7ff0))
* document the new review features, with tests of the command line, action and replies ([#40](https://github.com/thomas-sodon/answerable-ai-review/issues/40)) ([fd14b78](https://github.com/thomas-sodon/answerable-ai-review/commit/fd14b78c734fb1560c546082e4e9fc9f5f96bdbe))

## [0.3.0](https://github.com/thomas-sodon/answerable-ai-review/compare/v0.2.1...v0.3.0) (2026-12-17)


### ⚠ BREAKING CHANGES

* count only stated answers from people with write access ([#29](https://github.com/thomas-sodon/answerable-ai-review/issues/29))

### Features

* check disputed findings against the code ([#33](https://github.com/thomas-sodon/answerable-ai-review/issues/33)) ([58e9f78](https://github.com/thomas-sodon/answerable-ai-review/commit/58e9f78b7c61a1235cbc4eb3110dcd401e0d3f80))
* count only stated answers from people with write access ([#29](https://github.com/thomas-sodon/answerable-ai-review/issues/29)) ([e7c76ff](https://github.com/thomas-sodon/answerable-ai-review/commit/e7c76ff02fd630419beecfd8a4a2afc159792128))


### Bug Fixes

* don't fail a review because the model tried StructuredOutput ([#34](https://github.com/thomas-sodon/answerable-ai-review/issues/34)) ([836d6d5](https://github.com/thomas-sodon/answerable-ai-review/commit/836d6d52f472283aa8461732aeeec25894e164d7))
* resolve fixed threads that only mention an issue ([#31](https://github.com/thomas-sodon/answerable-ai-review/issues/31)) ([8311728](https://github.com/thomas-sodon/answerable-ai-review/commit/8311728ef0108dade193554d9ddbb864e131c720))

## [0.2.1](https://github.com/thomas-sodon/answerable-ai-review/compare/v0.2.0...v0.2.1) (2026-12-17)


### Bug Fixes

* stop hiding findings, and name files that weren't reviewed ([#28](https://github.com/thomas-sodon/answerable-ai-review/issues/28)) ([0ab7fde](https://github.com/thomas-sodon/answerable-ai-review/commit/0ab7fde8e900e2cb5008a5654ed3d2b4aaddc9d9))


### Documentation

* show a real finding in the README ([#27](https://github.com/thomas-sodon/answerable-ai-review/issues/27)) ([63ed452](https://github.com/thomas-sodon/answerable-ai-review/commit/63ed452f84663ffbd21d1aa2d7795c1ba91e2298))

## [0.2.0](https://github.com/thomas-sodon/answerable-ai-review/compare/v0.1.4...v0.2.0) (2026-12-16)


### ⚠ BREAKING CHANGES

* CLAUDE.md and Claude Code settings files are no longer loaded; the action ignores answerable.toml in the checkout, so use its inputs instead; a tool call outside Read, Glob and Grep, an answer that is unusable twice, and a diff that cannot be fetched (including one GitHub says is too large) now fail the run; claude-agent-sdk 0.2.158 or later is required.

### Features

* limit every Claude session to Read, Glob and Grep, and stop a pull request's own Claude Code hooks and MCP servers running in the review job, which holds the credentials; upgrade from 0.1.4 or earlier ([c00a430](https://github.com/thomas-sodon/answerable-ai-review/commit/c00a4309e3056ea5d09574cf17e029983f758335))


### Documentation

* correct what tools the reviewer can use ([#22](https://github.com/thomas-sodon/answerable-ai-review/issues/22)) ([44397ee](https://github.com/thomas-sodon/answerable-ai-review/commit/44397ee0942d0725a954379c00c7c7cc1da664f5))

## [0.1.4](https://github.com/thomas-sodon/answerable-ai-review/compare/v0.1.3...v0.1.4) (2026-12-15)


### Features

* shard large diffs instead of truncating them ([#20](https://github.com/thomas-sodon/answerable-ai-review/issues/20)) ([2b678b3](https://github.com/thomas-sodon/answerable-ai-review/commit/2b678b3772ec7c7f2bc9b789393fc206f39bb407))


### Documentation

* add support and hire links ([#16](https://github.com/thomas-sodon/answerable-ai-review/issues/16)) ([d3142e2](https://github.com/thomas-sodon/answerable-ai-review/commit/d3142e2021a4b40a336edb1dbe3b691d47d685f9))
* remove paid setup link from README ([#18](https://github.com/thomas-sodon/answerable-ai-review/issues/18)) ([19db44d](https://github.com/thomas-sodon/answerable-ai-review/commit/19db44dd83336a082d1f0149ed57aa6565ed4e18))
* same offer name as the site ([#21](https://github.com/thomas-sodon/answerable-ai-review/issues/21)) ([657f388](https://github.com/thomas-sodon/answerable-ai-review/commit/657f388986cd5de3fc9747d52fd1685ed97140e8))
* take payment for services through Upwork ([#19](https://github.com/thomas-sodon/answerable-ai-review/issues/19)) ([f11c66a](https://github.com/thomas-sodon/answerable-ai-review/commit/f11c66a1d83e3292edb7cf84364f461df079684b))

## [0.1.3](https://github.com/thomas-sodon/answerable-ai-review/compare/v0.1.2...v0.1.3) (2026-12-06)


### Bug Fixes

* 'to be merged' takes a fix back anywhere; a pasted finding's note names where the answer went ([5f17ad7](https://github.com/thomas-sodon/answerable-ai-review/commit/5f17ad74ec10be0680b3481daa2bdd648ced0cdd))
* a bracketed note straight after a reference is read; more not-landed words ([b41b226](https://github.com/thomas-sodon/answerable-ai-review/commit/b41b226e837a91c96f130507b355fd73f84d9980))
* a fix conditional on landing doesn't count, whatever the punctuation ([55c1da0](https://github.com/thomas-sodon/answerable-ai-review/commit/55c1da0cdd76dd8436412ffeae6028b97b6e2340))
* a fix that falls short or hasn't landed after a separator doesn't count ([8d99d26](https://github.com/thomas-sodon/answerable-ai-review/commit/8d99d263548492f5a1ff4c7893554c03d96fe080))
* a plain verdict has to follow its handle ([455cab0](https://github.com/thomas-sodon/answerable-ai-review/commit/455cab0675078d274b93c2430ea7e9e2e77b54ed))
* a plain verdict has to start the answer ([ddcf9a1](https://github.com/thomas-sodon/answerable-ai-review/commit/ddcf9a129d7b2f7acdb59bf76f4621a05012ba6c))
* a plan after a comma doesn't count as a fix either ([266d92b](https://github.com/thomas-sodon/answerable-ai-review/commit/266d92baa9daf8ef822cbf027996bb35d4a4a1ba))
* allow brackets and code spans in the aside before a plain fix ([f28603d](https://github.com/thomas-sodon/answerable-ai-review/commit/f28603d408bed3b9865bb8b9b1d3d69015dc7466))
* an aside must be a label, and a fix taken back later doesn't count ([192f698](https://github.com/thomas-sodon/answerable-ai-review/commit/192f6987a6dc15ebe0b5d384f6fa6f84b93d2632))
* an unticked to-do or a put-off verdict is no answer ([6612135](https://github.com/thomas-sodon/answerable-ai-review/commit/661213543aa62101c446e08e72902f495826ecdb))
* answer regexes read a long line in linear time; more not-landed words ([91fd465](https://github.com/thomas-sodon/answerable-ai-review/commit/91fd46596531a0b3248f3aecc9a2b9b5d92b04d5))
* any negation takes a fix back; a plan in brackets or quotes counts ([a19d360](https://github.com/thomas-sodon/answerable-ai-review/commit/a19d3600d62f14b7c99f5ace4377caf6cb8b1845))
* check a question mark after a separator apart from the plan regex ([483aeb0](https://github.com/thomas-sodon/answerable-ai-review/commit/483aeb050bb52410d86c8cde121124700fe463f1))
* count an overflow acknowledgement written in plain words ([4e02425](https://github.com/thomas-sodon/answerable-ai-review/commit/4e02425de249dc5ec821b5b9793b40d0bca6a77b))
* count plain fixes only, and read only the fix's own clause ([c728f3a](https://github.com/thomas-sodon/answerable-ai-review/commit/c728f3a6ba7bac1dee2869c790641d2afcf0f223))
* count plain verdicts in Markdown, not questions ([373a142](https://github.com/thomas-sodon/answerable-ai-review/commit/373a1420e478c468313f3e3c871f306de04778c9))
* name a missing roll-up marker as why an overflow acknowledgement was not counted ([2276f89](https://github.com/thomas-sodon/answerable-ai-review/commit/2276f898ed078c49c9c0bffce05a82cb949119c7))
* plan words later in the clause after a separator count too ([69022ca](https://github.com/thomas-sodon/answerable-ai-review/commit/69022caa44b7440cb408e13a79235681b22e8169))
* read the clause after the fix's own whatever comes before the separator; a commit named as the cause doesn't count ([40b2318](https://github.com/thomas-sodon/answerable-ai-review/commit/40b23185df9a4497ad6a038562124cf8bacabf5c))
* say a plain fix was held back by a word, not that it had no verdict ([8caf1db](https://github.com/thomas-sodon/answerable-ai-review/commit/8caf1dbf68f5316ac090ac9afa42885feebe4635))
* say how to answer an overflow finding, and why an acknowledgement was not counted ([360b59f](https://github.com/thomas-sodon/answerable-ai-review/commit/360b59fd77cb8a3887d573fc18a5f24a699b17ca))
* say how to answer an overflow finding, and why an acknowledgement was not counted ([1c342f0](https://github.com/thomas-sodon/answerable-ai-review/commit/1c342f0798f7efdb74c07ddb18256e225b46e205))
