"""Trust: what may keep a finding from being posted, and tampering checks."""

from __future__ import annotations

import pytest
from hosts import MAINTAINER, OUTSIDER, PR_AUTHOR, REVIEWER, written

from answerable.identity import UNKNOWN_AUTHORSHIP, Authorship
from answerable.markers import REVIEW_MARKER, ReviewStamp
from answerable.settings import Settings
from answerable.trust import ReviewFacts, Tampering, TrustContext, config_digest, find_tampering

CTX = TrustContext(reviewer=REVIEWER, pr_author=PR_AUTHOR, repo="o/r", pr=5, marker_key="k" * 20)


class TestCanSuppress:
    def test_someone_else_unedited_may(self) -> None:
        assert CTX.can_suppress(written(MAINTAINER))
        assert CTX.can_suppress(written(REVIEWER))

    def test_the_pr_author_never_may(self) -> None:
        assert not CTX.can_suppress(written(PR_AUTHOR))

    def test_edited_by_someone_else_may_not(self) -> None:
        assert not CTX.can_suppress(written(MAINTAINER, edited_by=PR_AUTHOR))
        assert not CTX.can_suppress(written(REVIEWER, edited_by=MAINTAINER))
        assert not CTX.can_suppress(Authorship(author=MAINTAINER, edited=True, editor=None))

    def test_edited_by_its_author_may(self) -> None:
        assert CTX.can_suppress(written(MAINTAINER, edited_by=MAINTAINER))

    def test_unknown_author_or_pr_author_may_not(self) -> None:
        assert not CTX.can_suppress(UNKNOWN_AUTHORSHIP)
        assert not TrustContext(REVIEWER, None).can_suppress(written(MAINTAINER))

    def test_when_the_reviewer_wrote_the_pr_its_own_items_may_not(self) -> None:
        ctx = TrustContext(reviewer=REVIEWER, pr_author=REVIEWER)
        assert not ctx.reviewer_may_suppress(written(REVIEWER))
        assert ctx.can_suppress(written(MAINTAINER))


class TestReviewerItems:
    def test_only_the_reviewer_unedited(self) -> None:
        assert CTX.is_reviewer_item(written(REVIEWER))
        assert not CTX.is_reviewer_item(written(MAINTAINER))
        assert not CTX.is_reviewer_item(written(REVIEWER, edited_by=OUTSIDER))
        assert not TrustContext(None, PR_AUTHOR).is_reviewer_item(written(REVIEWER))

    def test_reviewer_may_suppress_needs_both(self) -> None:
        assert CTX.reviewer_may_suppress(written(REVIEWER))
        assert not CTX.reviewer_may_suppress(written(MAINTAINER))
        assert not TrustContext(REVIEWER, None).reviewer_may_suppress(written(REVIEWER))


def _review(stamp: ReviewStamp, inline: int = 2, overflow: int = 0, above: str = "Summary") -> str:
    return f"{above}\n{stamp.line(inline=inline, overflow=overflow, body_above=above)}\n\n---\nfooter"


class TestMarkers:
    def test_trusted_marker_only_on_a_reviewer_item(self) -> None:
        body = _review(ReviewStamp())
        assert CTX.trusted_marker(body, written(REVIEWER), REVIEW_MARKER) is not None
        assert CTX.trusted_marker(body, written(MAINTAINER), REVIEW_MARKER) is None
        assert CTX.trusted_marker(body, written(REVIEWER, edited_by=PR_AUTHOR), REVIEW_MARKER) is None

    def test_signed_review_marker_needs_the_right_mac(self) -> None:
        good = _review(ReviewStamp(repo="o/r", pr=5, key=CTX.marker_key))
        assert CTX.signed_review_marker(good, written(REVIEWER)) is not None
        forged = good.replace("inline=2", "inline=9")
        assert CTX.signed_review_marker(forged, written(REVIEWER)) is None
        unsigned = _review(ReviewStamp())
        assert CTX.signed_review_marker(unsigned, written(REVIEWER)) is None

    def test_no_key_means_no_signed_marker(self) -> None:
        body = _review(ReviewStamp(repo="o/r", pr=5, key="k" * 20))
        ctx = TrustContext(REVIEWER, PR_AUTHOR, repo="o/r", pr=5)
        assert ctx.signed_review_marker(body, written(REVIEWER)) is None


def _overflow_lines(body: str) -> int:
    return body.count("\n- of-")


class TestFindTampering:
    def test_nothing_when_untouched(self) -> None:
        reviews = [ReviewFacts(1, _review(ReviewStamp()), written(REVIEWER), 2)]
        comments = {"review comment 10": written(REVIEWER), "comment 11": written(MAINTAINER, edited_by=OUTSIDER)}
        assert find_tampering(CTX, reviews, comments, _overflow_lines) == []

    def test_an_edit_by_someone_else(self) -> None:
        reviews = [ReviewFacts(1, _review(ReviewStamp()), written(REVIEWER, edited_by=OUTSIDER), 2)]
        comments = {"review comment 10": written(REVIEWER, edited_by=PR_AUTHOR)}
        found = find_tampering(CTX, reviews, comments, _overflow_lines)
        assert [(t.kind, t.where) for t in found] == [("edited", "review 1"), ("edited", "review comment 10")]
        assert "outsider" in found[0].detail

    def test_deleted_inline_comments(self) -> None:
        reviews = [ReviewFacts(3, _review(ReviewStamp(), inline=4), written(REVIEWER), 1)]
        found = find_tampering(CTX, reviews, {}, _overflow_lines)
        assert found == [Tampering("comments-deleted", "review 3", "holds 1 of the 4 inline comments it was posted with")]

    def test_deleted_overflow_lines(self) -> None:
        above = "Summary\n- of-aaaa1111 one"
        reviews = [ReviewFacts(3, _review(ReviewStamp(), inline=0, overflow=2, above=above), written(REVIEWER), 0)]
        found = find_tampering(CTX, reviews, {}, _overflow_lines)
        assert [t.kind for t in found] == ["overflow-deleted"]

    def test_unknown_counts_are_not_tampering(self) -> None:
        reviews = [ReviewFacts(3, _review(ReviewStamp(), inline=4), written(REVIEWER), None)]
        assert find_tampering(CTX, reviews, {}, _overflow_lines) == []

    def test_other_peoples_reviews_are_not_checked(self) -> None:
        reviews = [ReviewFacts(3, _review(ReviewStamp(), inline=4), written(MAINTAINER), 0)]
        assert find_tampering(CTX, reviews, {}, _overflow_lines) == []

    def test_nothing_is_checked_when_the_reviewer_is_unknown(self) -> None:
        ctx = TrustContext(None, PR_AUTHOR)
        reviews = [ReviewFacts(1, "x", written(REVIEWER, edited_by=OUTSIDER), 0)]
        assert find_tampering(ctx, reviews, {}, _overflow_lines) == []


class TestConfigDigest:
    def test_stable_and_ignores_run_only_settings(self) -> None:
        base = Settings()
        assert config_digest(base) == config_digest(Settings())
        assert config_digest(base) == config_digest(base.replace(gh_timeout=99, marker_key="z" * 20))

    @pytest.mark.parametrize("change", [{"max_files": 3}, {"effort": "low"}, {"verify_findings": False}])
    def test_review_settings_change_it(self, change: dict[str, object]) -> None:
        assert config_digest(Settings()) != config_digest(Settings().replace(**change))

    def test_extra_text_changes_it(self) -> None:
        assert config_digest(Settings()) != config_digest(Settings(), [("instructions", "x")])
