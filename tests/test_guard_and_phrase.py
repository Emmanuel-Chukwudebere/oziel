"""Tests for guard lockout persistence (F-04) and go-phrase matching."""
import time
from pathlib import Path

from oziel import config, guard
from oziel.ui.window import phrase_heard


def test_phrase_problem_rules():
    assert guard.phrase_problem("mango") is not None
    assert guard.phrase_problem("a b") is not None
    assert guard.phrase_problem("blue mango", "blue mango") is not None
    assert guard.phrase_problem("BLUE MANGO", "blue mango") is not None
    assert guard.phrase_problem("cobalt harbor") is None
    assert guard.phrase_problem("cobalt harbor", "blue mango") is None


def test_tries_lockout_persists_across_restart(tmp_path: Path, monkeypatch):
    cfg_dir = tmp_path / "Oziel"
    monkeypatch.setattr(config, "CONFIG_DIR", cfg_dir)
    state_file = cfg_dir / "guard_state.json"

    t1 = guard.Tries(state_path=state_file)
    assert t1.locked_for() == 0
    assert t1.wrong() is False
    assert t1.wrong() is False

    # Simulate app restart after 2 wrong attempts — 3rd must still lock out.
    t2 = guard.Tries(state_path=state_file)
    assert t2.locked_for() == 0
    assert t2.wrong() is True
    assert t2.locked_for() > 0

    # Another restart while locked out must keep lockout active.
    t3 = guard.Tries(state_path=state_file)
    assert t3.locked_for() > guard.LOCKOUT - 10

    # Successful verification resets state on disk.
    t3.right()
    t4 = guard.Tries(state_path=state_file)
    assert t4.locked_for() == 0
    assert t4.wrong() is False


def test_tries_handles_corrupted_state_file(tmp_path: Path):
    state_file = tmp_path / "guard_state.json"
    state_file.write_text("{not valid json", encoding="utf-8")
    t = guard.Tries(state_path=state_file)
    assert t.locked_for() == 0
    assert t.wrong() is False


def test_tries_expired_lockout_is_open(tmp_path: Path):
    state_file = tmp_path / "guard_state.json"
    state_file.write_text(f'{{"wrong": 0, "until": {time.time() - 5}}}', encoding="utf-8")
    t = guard.Tries(state_path=state_file)
    assert t.locked_for() == 0


def test_phrase_heard_matching():
    assert phrase_heard("okay go ahead blue mango", "blue mango") is True
    assert phrase_heard("blue mangoes please", "blue mango") is True
    assert phrase_heard("stop and cancel everything", "blue mango") is False
    assert phrase_heard("blue", "blue mango") is False
    assert phrase_heard("anything", "") is False
