"""scripts/outcome_report.py: joins recorded outcomes with stored assessments; advisory,
offline, never edits policy."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

import outcome_report  # noqa: E402

from app.pipeline import funnel, search_cache


def _listing(fconn, cconn, employer, status, score, outcome, repost=False):
    title = "AI PM"
    url = f"https://jobs.example.com/{employer}"
    search_cache.save_assessment_result(cconn, url, {"employer": employer, "title": title, "status": status, "score": score})
    funnel.record_transition(fconn, employer, title, to_state="discovered", provider="greenhouse", board_token=employer)
    if repost:
        funnel.record_transition(fconn, employer, title, to_state="repost_suspect", provider="greenhouse", board_token=employer)
    funnel.record_transition(fconn, employer, title, to_state="submitted", provider="greenhouse", board_token=employer)
    funnel.record_outcome(fconn, employer, title, outcome)


def test_report_says_insufficient_below_the_minimum(tmp_path, capsys):
    fconn, cconn = funnel.get_connection(tmp_path / "f.db"), search_cache.get_connection(tmp_path / "s.db")
    _listing(fconn, cconn, "a", "eligible", 0.9, "interview")
    report = outcome_report.build_report(fconn, cconn)
    assert report["n"] == 1 and not report["sufficient"]
    outcome_report.print_report(report)
    out = capsys.readouterr().out
    assert "Insufficient data" in out and "advanced past screen" not in out


def test_report_groups_advance_rates(tmp_path, capsys):
    fconn, cconn = funnel.get_connection(tmp_path / "f.db"), search_cache.get_connection(tmp_path / "s.db")
    for i in range(6):
        _listing(fconn, cconn, f"hi{i}", "eligible", 0.85, "interview" if i < 4 else "screen_rejected")
    for i in range(4):
        _listing(fconn, cconn, f"lo{i}", "apply_with_gaps", 0.62, "screen_rejected", repost=(i < 2))
    report = outcome_report.build_report(fconn, cconn)
    assert report["sufficient"]
    assert report["by_score_band"]["0.80+"] == {"n": 6, "advanced": 4}
    assert report["by_score_band"]["0.60-0.79"] == {"n": 4, "advanced": 0}
    assert report["by_repost_flag"][True] == {"n": 2, "advanced": 0}
    outcome_report.print_report(report)
    assert "Advisory only" in capsys.readouterr().out


def test_listings_without_an_outcome_are_not_counted(tmp_path):
    fconn, cconn = funnel.get_connection(tmp_path / "f.db"), search_cache.get_connection(tmp_path / "s.db")
    funnel.record_transition(fconn, "x", "AI PM", to_state="submitted")
    assert outcome_report.build_report(fconn, cconn)["n"] == 0



def test_a_later_repost_or_recheck_row_does_not_hide_a_recorded_outcome(tmp_path):
    fconn, cconn = funnel.get_connection(tmp_path / "f.db"), search_cache.get_connection(tmp_path / "s.db")
    _listing(fconn, cconn, "a", "eligible", 0.9, "screen_rejected")
    funnel.record_transition(fconn, "a", "AI PM", to_state="repost_suspect")
    report = outcome_report.build_report(fconn, cconn)
    assert report["n"] == 1 and report["rows"][0]["outcome"] == "screen_rejected" and report["rows"][0]["repost_flagged"]


def test_an_unscored_reassessment_never_replaces_the_scored_one(tmp_path):
    fconn, cconn = funnel.get_connection(tmp_path / "f.db"), search_cache.get_connection(tmp_path / "s.db")
    _listing(fconn, cconn, "a", "eligible", 0.9, "interview")
    search_cache.save_assessment_result(cconn, "https://jobs.example.com/a", {"employer": "a", "title": "AI PM", "status": "not_assessed", "score": None})
    row = outcome_report.build_report(fconn, cconn)["rows"][0]
    assert (row["assess_status"], row["score_band"]) == ("eligible", "0.80+")
