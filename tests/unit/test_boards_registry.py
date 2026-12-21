from pathlib import Path

from app.pipeline import boards_registry

FIXTURE_YAML = """
boards:
  - provider: greenhouse
    slug: acme
    ai_native: false
    metro: raleigh
  - provider: ashby
    slug: genaico
    ai_native: true
    metro: remote
  - provider: lever
    slug: noflag
known_aggregator_slugs:
  - jobgether
"""


def test_load_ai_native_map(tmp_path):
    path = tmp_path / "boards.yaml"
    path.write_text(FIXTURE_YAML)
    result = boards_registry.load_ai_native_map(path)
    assert result == {
        ("greenhouse", "acme"): False,
        ("ashby", "genaico"): True,
        ("lever", "noflag"): False,
    }


def test_load_board_specs(tmp_path):
    path = tmp_path / "boards.yaml"
    path.write_text(FIXTURE_YAML)
    specs = boards_registry.load_board_specs(path)
    assert specs == [("greenhouse", "acme"), ("ashby", "genaico"), ("lever", "noflag")]


def test_missing_file_returns_empty():
    missing = Path("/nonexistent/boards.yaml")
    assert boards_registry.load_ai_native_map(missing) == {}
    assert boards_registry.load_board_specs(missing) == []
    assert boards_registry.load_metro_map(missing) == {}


def test_load_metro_map(tmp_path):
    path = tmp_path / "boards.yaml"
    path.write_text(FIXTURE_YAML)
    result = boards_registry.load_metro_map(path)
    assert result == {
        ("greenhouse", "acme"): "raleigh",
        ("ashby", "genaico"): "remote",
        ("lever", "noflag"): "unknown",
    }


def test_shipped_boards_yaml_covers_every_target_metro():
    metro_map = boards_registry.load_metro_map(Path("data/boards.yaml"))
    assert {"raleigh", "charlotte", "washington", "remote"} <= set(metro_map.values())


def test_shipped_boards_yaml_loads_and_has_an_ai_native_entry():
    result = boards_registry.load_ai_native_map(Path("data/boards.yaml"))
    assert result[("ashby", "example-ai-startup")] is True
