"""Exactly one importable harness_core. A second copy on the path makes the
intermittent finder race documented in an earlier incident far harder to
diagnose."""
import importlib.util
import pathlib


def test_harness_core_resolves_outside_this_repo():
    spec = importlib.util.find_spec("harness_core")
    assert spec and spec.origin
    origin = pathlib.Path(spec.origin).resolve()
    repo = pathlib.Path(__file__).resolve().parents[2]
    assert repo not in origin.parents, (
        f"harness_core resolved to {origin}, inside this repo. The standalone "
        f"harness-core install is the only sanctioned copy."
    )
