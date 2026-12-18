# Changelog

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
