"""Identity: one account, however GitHub spells it, and who edited what."""

from __future__ import annotations

import pytest

from answerable.identity import (
    UNKNOWN_AUTHORSHIP,
    Actor,
    Authorship,
    actor_of,
    authorship_of,
    normalize_actor,
    same_actor,
    user_actor_of,
)

BOT = Actor("github-actions[bot]", True)


class TestNormalizeActor:
    @pytest.mark.parametrize(("login", "kind"), [
        ("github-actions", "Bot"),            # GraphQL author.login
        ("github-actions[bot]", "Bot"),       # GraphQL viewer.login
        ("app/github-actions", True),         # gh
        ("github-actions[bot]", True),        # REST
        ("GitHub-Actions", "Bot"),
        ("  github-actions  ", "Bot"),
    ])
    def test_every_spelling_of_a_bot_is_one_account(self, login: str, kind: object) -> None:
        assert normalize_actor(login, kind) == BOT

    @pytest.mark.parametrize("kind", ["User", "Mannequin", "Organization", "EnterpriseUserAccount", False])
    def test_a_person_is_lowercased(self, kind: object) -> None:
        assert normalize_actor("Octo-Cat", kind) == Actor("octo-cat", False)

    def test_a_user_holding_a_bots_slug_is_not_the_bot(self) -> None:
        """A user may register the bare slug of an app: never the same account."""
        person = normalize_actor("github-actions", "User")
        assert person == Actor("github-actions", False)
        assert not same_actor(person, BOT)

    @pytest.mark.parametrize(("login", "kind"), [
        ("app/someone", "User"),           # app/ on a person
        ("someone[bot]", "User"),          # [bot] on a person
        ("someone[bot]", False),
        (None, "User"),
        (42, "Bot"),
        ("someone", None),                 # no kind
        ("someone", "Robot"),              # unknown typename
        ("someone", 1),                    # an int is not a flag
        ("", "User"),
        ("-leading", "User"),
        ("has space", "User"),
        ("\u212aelvin", "User"),           # Kelvin sign lowercases to an ASCII k
        ("caf\u00e9", "User"),
        ("a" * 101, "User"),
    ])
    def test_inconsistent_or_unknown_input_is_unknown(self, login: object, kind: object) -> None:
        assert normalize_actor(login, kind) is None

    def test_actor_of_reads_a_graphql_object(self) -> None:
        assert actor_of({"__typename": "Bot", "login": "github-actions"}) == BOT
        assert actor_of({"login": "github-actions"}) is None
        assert actor_of(None) is None
        assert actor_of("github-actions") is None


class TestUserActorOf:
    """Fields typed ``User`` (``viewer``, ``resolvedBy``) give a bot as ``name[bot]`` typed ``User``."""

    @pytest.mark.parametrize("node", [
        {"__typename": "User", "login": "github-actions[bot]"},
        {"__typename": "User", "login": "GitHub-Actions[BOT]"},
        {"login": "github-actions[bot]"},
        {"__typename": "Bot", "login": "github-actions"},
    ])
    def test_a_bot_login_is_the_bot_whatever_its_type(self, node: dict[str, str]) -> None:
        assert user_actor_of(node) == BOT

    def test_a_person_is_read_as_actor_of_reads_one(self) -> None:
        assert user_actor_of({"__typename": "User", "login": "Octo-Cat"}) == Actor("octo-cat", False)

    @pytest.mark.parametrize("node", [
        None, "github-actions[bot]", {"login": "someone"}, {"__typename": "User", "login": "[bot]"},
        {"__typename": "User", "login": "app/someone"}, {"__typename": "User", "login": "caf\u00e9[bot]"},
    ])
    def test_unknown_stays_unknown(self, node: object) -> None:
        assert user_actor_of(node) is None

    def test_actor_of_still_refuses_the_shape(self) -> None:
        assert actor_of({"__typename": "User", "login": "github-actions[bot]"}) is None


class TestSameActor:
    def test_unknown_is_never_the_same(self) -> None:
        assert not same_actor(None, None)
        assert not same_actor(BOT, None)
        assert not same_actor(None, BOT)

    def test_both_parts_must_match(self) -> None:
        assert same_actor(BOT, Actor("github-actions[bot]", True))
        assert not same_actor(Actor("x", False), Actor("x", True))


class TestAuthorship:
    def test_unedited_object_is_written_by_its_author(self) -> None:
        by = Authorship(author=BOT, edited=False)
        assert by.written_by(BOT)
        assert not by.edited_by_other()

    def test_edited_by_its_author_still_counts(self) -> None:
        by = Authorship(author=BOT, edited=True, editor=BOT)
        assert by.written_by(BOT)
        assert not by.edited_by_other()

    def test_edited_by_someone_else_does_not(self) -> None:
        other = Actor("maintainer", False)
        by = Authorship(author=BOT, edited=True, editor=other)
        assert not by.written_by(BOT)
        assert by.edited_by_other()

    def test_edited_by_someone_unknown_does_not(self) -> None:
        by = Authorship(author=BOT, edited=True, editor=None)
        assert not by.written_by(BOT)
        assert by.edited_by_other()

    def test_unknown_authorship_is_strict(self) -> None:
        assert not UNKNOWN_AUTHORSHIP.written_by(BOT)
        assert UNKNOWN_AUTHORSHIP.edited_by_other()


class TestAuthorshipOf:
    def test_null_last_edited_means_unedited(self) -> None:
        node = {"author": {"__typename": "Bot", "login": "github-actions"}, "lastEditedAt": None}
        assert authorship_of(node) == Authorship(author=BOT, edited=False)

    def test_missing_last_edited_means_edited_by_someone_unknown(self) -> None:
        node = {"author": {"__typename": "Bot", "login": "github-actions"}}
        by = authorship_of(node)
        assert by.edited and by.editor is None
        assert not by.written_by(BOT)

    def test_an_edit_records_its_editor(self) -> None:
        node = {
            "author": {"__typename": "Bot", "login": "github-actions"},
            "lastEditedAt": "2026-01-01T00:00:00Z",
            "editor": {"__typename": "User", "login": "Mallory"},
        }
        by = authorship_of(node)
        assert by.editor == Actor("mallory", False)
        assert not by.written_by(BOT)

    def test_a_deleted_account_is_unknown(self) -> None:
        by = authorship_of({"author": None, "lastEditedAt": None})
        assert by.author is None
        assert not by.written_by(BOT)

    @pytest.mark.parametrize("node", [None, [], "text"])
    def test_not_a_node_is_unknown(self, node: object) -> None:
        assert authorship_of(node) is UNKNOWN_AUTHORSHIP
