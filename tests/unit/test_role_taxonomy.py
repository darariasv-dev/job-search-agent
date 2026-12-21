import pytest

from app.tools.role_taxonomy import (
    DEFAULT_TAXONOMY,
    InvalidTaxonomy,
    RoleTaxonomy,
    is_excluded_title,
    load_taxonomy,
    save_taxonomy,
)


def test_default_taxonomy_distinguishes_platform_engineer_from_platform_pm():
    excluded, reason = is_excluded_title("AI Platform Engineer", DEFAULT_TAXONOMY)
    assert excluded is True
    assert "infra-engineering" in reason.lower() or "platform product manager" in reason.lower()

    excluded, _ = is_excluded_title("AI Platform Product Manager", DEFAULT_TAXONOMY)
    assert excluded is False


def test_closely_related_titles_are_never_excluded():
    for title in DEFAULT_TAXONOMY.closely_related_titles:
        excluded, _ = is_excluded_title(title, DEFAULT_TAXONOMY)
        assert excluded is False, f"{title} should not be excluded"


def test_general_software_engineer_is_excluded():
    excluded, _ = is_excluded_title("Senior Software Engineer", DEFAULT_TAXONOMY)
    assert excluded is True


def test_save_and_load_round_trip(tmp_path):
    path = tmp_path / "role_taxonomy.json"
    taxonomy = RoleTaxonomy(
        version="test-v1",
        primary_role_family="Test Family",
        approved=True,
        approved_at="2026-09-12T00:00:00Z",
    )
    save_taxonomy(taxonomy, path)
    loaded = load_taxonomy(path)
    assert loaded == taxonomy


def test_load_returns_none_when_not_yet_persisted(tmp_path):
    path = tmp_path / "does_not_exist.json"
    assert load_taxonomy(path) is None


def test_default_taxonomy_titles_contain_no_internal_commas():
    """Regression test for a real bug caught in the second live pilot (2026-09-12):
    closely_related_titles is joined into one flat comma-separated target_titles string, and
    a title with its own internal comma (e.g. "Technical Product Manager, AI") silently
    fragments on the next split -- the bare "ai" fragment matched an "AI Sales Engineer" and
    an "AI Solutions Manager" posting, neither remotely in this role family."""
    for title in DEFAULT_TAXONOMY.closely_related_titles:
        assert "," not in title, f"{title!r} contains a comma and will fragment when joined/split"


def test_save_taxonomy_rejects_a_title_with_an_internal_comma(tmp_path):
    taxonomy = RoleTaxonomy(
        version="test-v1",
        primary_role_family="Test Family",
        closely_related_titles=["Technical Product Manager, AI"],
    )
    with pytest.raises(InvalidTaxonomy):
        save_taxonomy(taxonomy, tmp_path / "role_taxonomy.json")
    assert not (tmp_path / "role_taxonomy.json").exists()


def test_default_taxonomy_starts_unapproved():
    """Persisting the DEFAULT_TAXONOMY as-is is not the same as the user approving it --
    approval is a separate, explicit step (set approved=True/approved_at once the user has
    seen and confirmed it)."""
    assert DEFAULT_TAXONOMY.approved is False
    assert DEFAULT_TAXONOMY.approved_at is None
