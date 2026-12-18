"""The rules that skip review mode (answerable.skip)."""

from __future__ import annotations

from collections.abc import Callable

import pytest

from answerable.github import CommitRecord, PRMeta
from answerable.identity import Actor
from answerable.settings import Settings, login_actor, values_from_file
from answerable.skip import branch_glob, decide_skip, skip_rules_set

DEPENDABOT = Actor("dependabot[bot]", True)
WEB_FLOW = Actor("web-flow", False)
OCTO = Actor("octo", False)


def _meta(**fields: object) -> PRMeta:
    base: dict[str, object] = {
        "author_login": "app/dependabot", "author_is_bot": True, "base_ref": "main",
    }
    base.update(fields)
    return PRMeta(**base)  # type: ignore[arg-type]


def _commit(author: Actor | None = DEPENDABOT, committer: Actor | None = WEB_FLOW,
            verified: bool = True) -> CommitRecord:
    return CommitRecord("a" * 40, author, committer, verified)


def _commits(*records: CommitRecord) -> Callable[[], list[CommitRecord] | None]:
    return lambda: list(records)


def _decide(meta: PRMeta, commits: Callable[[], list[CommitRecord] | None] | None = None,
            **values: object) -> str | None:
    skip = decide_skip(Settings(values), meta, commits or _commits(_commit()))
    return skip.reason if skip else None


AUTHORS = ["dependabot[bot]", "web-flow"]


class TestRules:
    def test_nothing_set_never_skips(self) -> None:
        assert not skip_rules_set(Settings())
        assert _decide(_meta(is_draft=True, labels=("skip",))) is None

    def test_drafts(self) -> None:
        assert _decide(_meta(is_draft=True), skip_drafts=True) == "draft"
        assert _decide(_meta(is_draft=False), skip_drafts=True) is None
        assert skip_rules_set(Settings({"skip_drafts": True}))

    def test_base_branches(self) -> None:
        assert _decide(_meta(base_ref="main"), base_branches=["main", "release/**"]) is None
        assert _decide(_meta(base_ref="release/1/x"), base_branches=["main", "release/**"]) is None
        assert _decide(_meta(base_ref="feature"), base_branches=["main"]) == "base-branch"
        assert _decide(_meta(base_ref="Main"), base_branches=["main"]) == "base-branch"

    def test_an_unknown_base_branch_is_reviewed(self) -> None:
        assert _decide(_meta(base_ref=""), base_branches=["main"]) is None

    def test_labels_ignore_case(self) -> None:
        assert _decide(_meta(labels=("WIP",)), skip_labels=["wip"]) == "label"
        assert _decide(_meta(labels=("ready",)), skip_labels=["wip"]) is None
        assert _decide(_meta(labels=()), require_labels=["Review Me"]) == "missing-label"
        assert _decide(_meta(labels=("review me",)), require_labels=["Review Me"]) is None

    def test_rule_order(self) -> None:
        meta = _meta(is_draft=True, base_ref="dev", labels=("wip",))
        values = {"skip_drafts": True, "base_branches": ["main"], "skip_labels": ["wip"]}
        assert _decide(meta, **values) == "draft"
        values["skip_drafts"] = False
        assert _decide(meta, **values) == "base-branch"

    def test_a_non_meta_never_skips(self) -> None:
        assert decide_skip(Settings({"skip_drafts": True}), object(), _commits()) is None  # type: ignore[arg-type]


class TestAuthors:
    def test_dependabot(self) -> None:
        assert _decide(_meta(), skip_authors=AUTHORS) == "author"

    def test_the_author_must_be_listed(self) -> None:
        meta = _meta(author_login="octo", author_is_bot=False)
        assert _decide(meta, _commits(_commit(OCTO, OCTO)), skip_authors=AUTHORS) is None

    def test_a_person_is_not_the_bot_of_the_same_name(self) -> None:
        meta = _meta(author_login="dependabot", author_is_bot=False)
        assert _decide(meta, skip_authors=["dependabot[bot]", "web-flow"]) is None

    @pytest.mark.parametrize("commit", [
        _commit(author=OCTO),                 # someone else's commit
        _commit(committer=OCTO),              # committed by someone else
        _commit(author=None),                 # an email GitHub links to no account
        _commit(committer=None),
        _commit(verified=False),              # unsigned: the author is only an email
    ])
    def test_every_commit_must_be_listed_and_verified(self, commit: CommitRecord) -> None:
        assert _decide(_meta(), _commits(_commit(), commit), skip_authors=AUTHORS) is None

    def test_unreadable_or_no_commits_are_reviewed(self) -> None:
        assert _decide(_meta(), lambda: None, skip_authors=AUTHORS) is None
        assert _decide(_meta(), _commits(), skip_authors=AUTHORS) is None

    def test_an_unknown_author_is_reviewed(self) -> None:
        assert _decide(_meta(author_login=""), skip_authors=AUTHORS) is None

    def test_commits_are_read_only_for_this_rule_and_last(self) -> None:
        calls: list[int] = []

        def commits() -> list[CommitRecord]:
            calls.append(1)
            return [_commit()]

        assert _decide(_meta(is_draft=True), commits, skip_drafts=True, skip_authors=AUTHORS) == "draft"
        assert _decide(_meta(), commits, skip_labels=["wip"]) is None
        assert calls == []
        assert _decide(_meta(), commits, skip_authors=AUTHORS) == "author"
        assert calls == [1]

    def test_logins(self) -> None:
        assert login_actor("Dependabot[bot]") == DEPENDABOT
        assert login_actor("app/dependabot") == DEPENDABOT
        assert login_actor(" Octo ") == OCTO
        assert login_actor("not a login") is None

    def test_bad_logins_are_ignored_settings(self) -> None:
        ignored: list[str] = []
        assert values_from_file({"skip_authors": ["ok", "no spaces allowed"]}, ignored=ignored) == {}
        assert ignored


class TestMessages:
    def test_each_skip_names_the_event_types(self) -> None:
        cases = [
            ({"skip_drafts": True}, _meta(is_draft=True), ("ready_for_review",)),
            ({"base_branches": ["main"]}, _meta(base_ref="dev"), ("edited",)),
            ({"require_labels": ["x"]}, _meta(), ("labeled", "unlabeled")),
            ({"skip_labels": ["x"]}, _meta(labels=("x",)), ("labeled", "unlabeled")),
        ]
        for values, meta, types in cases:
            skip = decide_skip(Settings(values), meta, _commits())
            assert skip is not None and skip.event_types == types
            assert all(t in skip.message for t in types)
            assert "pull_request" in skip.message

    def test_messages_hold_no_pull_request_text(self) -> None:
        meta = _meta(labels=("::error::pwned",), base_ref="evil\nbranch")
        skip = decide_skip(Settings({"skip_labels": ["::error::pwned"]}), meta, _commits())
        assert skip is not None and "pwned" not in skip.message
        skip = decide_skip(Settings({"base_branches": ["main"]}), meta, _commits())
        assert skip is not None and "evil" not in skip.message


class TestBranchGlob:
    @pytest.mark.parametrize(("pattern", "branch", "matches"), [
        ("main", "main", True),
        ("main", "main2", False),
        ("release/*", "release/1.0", True),
        ("release/*", "release/1/hotfix", False),
        ("release/**", "release/1/hotfix", True),
        ("v?", "v1", True),
        ("a.b", "aXb", False),
    ])
    def test_matching(self, pattern: str, branch: str, matches: bool) -> None:
        assert (branch_glob(pattern).fullmatch(branch) is not None) is matches
