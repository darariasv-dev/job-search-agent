import pytest

from app.pipeline import prompts


def test_load_prompt_returns_text_and_hash(tmp_path):
    (tmp_path / "greeting.v1.md").write_text("Hello, {name}!")
    text, content_hash = prompts.load_prompt("greeting", prompts_dir=tmp_path)
    assert text == "Hello, {name}!"
    assert content_hash


def test_load_prompt_hash_changes_with_content(tmp_path):
    (tmp_path / "a.v1.md").write_text("version one")
    _, hash1 = prompts.load_prompt("a", prompts_dir=tmp_path)
    (tmp_path / "a.v1.md").write_text("version two")
    _, hash2 = prompts.load_prompt("a", prompts_dir=tmp_path)
    assert hash1 != hash2


def test_load_prompt_missing_file_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        prompts.load_prompt("nonexistent", prompts_dir=tmp_path)


def test_load_prompt_respects_version():
    text_v1, _ = prompts.load_prompt("fit_assessment", version="v1")
    assert "assessing whether a job listing" in text_v1


def test_real_prompt_files_load():
    fit_text, fit_hash = prompts.load_prompt("fit_assessment")
    combined_text, combined_hash = prompts.load_prompt("combined_extraction_and_assessment")
    assert fit_text and fit_hash
    assert combined_text and combined_hash
    assert fit_hash != combined_hash
