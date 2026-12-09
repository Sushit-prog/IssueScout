"""PRDetails model-boundary tests.

The GitHub GraphQL search API returns ``mergeable`` as an enum string
(``UNKNOWN`` / ``MERGEABLE`` / ``CONFLICTING``), while the REST API returns a
boolean or ``None``. The model must normalize both so mining does not fail
page-by-page with a Pydantic validation error.
"""

from datetime import UTC, datetime

from issuescout.github.models import PRDetails


def _pr(mergeable: object) -> PRDetails:
    return PRDetails(
        number=1,
        title="t",
        body=None,
        state="open",
        merged=False,
        mergeable=mergeable,
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
        closed_at=None,
        merged_at=None,
        base_sha="0" * 40,
        head_sha="1" * 40,
        base_ref="main",
        head_ref="feature",
        html_url="https://github.com/o/r/pull/1",
        closing_issues=[],
    )


def test_mergeable_graphql_unknown_normalizes_to_none() -> None:
    assert _pr("UNKNOWN").mergeable is None


def test_mergeable_graphql_enum_strings() -> None:
    assert _pr("MERGEABLE").mergeable is True
    assert _pr("CONFLICTING").mergeable is False


def test_mergeable_rest_values_pass_through() -> None:
    assert _pr(True).mergeable is True
    assert _pr(False).mergeable is False
    assert _pr(None).mergeable is None
