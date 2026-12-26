"""旧稿保护：在真实文件上模拟候选失败、切换失败及进程中断。"""
import json
from pathlib import Path
import subprocess
import sys

import pytest

from core import chapter_revision as revision, outline_batch_lock
from core.review_quality import content_sha256
from pipeline import coordinator
from tests.test_narrative_revision import dump, manuscript, project, report


@pytest.fixture
def original(project, monkeypatch):
    root, outline = project
    coordinator.CONFIG["coordinator"].update(outline_analysis_rounds=1, outline_attempts_per_round=1)
    coordinator._draft_file(4).write_bytes(b"OLD\r\n")
    coordinator._final_file(4).write_bytes(b"OLD FINAL\r\n")
    dump(coordinator._review_file(4), {"old": "正文审稿"})
    dump(coordinator._outline_review_file(4), {"old": "大纲审稿"})
    for name in ("arc", "character", "relationship"):
        dump(root / f"chapters/{name}_states/chapter_0004.json", {"old": name})
    dump(root / "reports/foreshadowing_ledger.json", {"threads": [], "old": True})
    outline_batch_lock.lock_batch(root, 1, 25, score=9.0, report="旧报告")
    dump(root / "feedback.json", {"4": {"reviews": []}})
    return root, outline, revision.fingerprint(root, 4)


def candidate(root, outline, monkeypatch, failure=""):
    def run(name, *args):
        if name == "outliner.py":
            path = Path(args[args.index("--candidate-file") + 1])
            assert path != root / "chapters/outline/chapter_0004.json"
            if failure == "timeout":
                return 1
            if failure == "invalid":
                path.write_text("{")
            else:
                dump(path, dict(outline, title="修订标题"))
            return 0
        assert name == "outline_reviewer.py"
        dump(Path(args[args.index("--review-file") + 1]), {
            "chapter_number": 4, "status": "completed", "overall_score": 9.6,
            "verdict": "需修改" if failure == "rejected" else "通过", "design_gate_passed": True,
        })
        return 0
    monkeypatch.setattr(coordinator, "run_script", run)
    return coordinator.process_outline_gate(4, push_on_failure=False, initial_feedback=root / "feedback.json")


@pytest.mark.parametrize("failure", ["timeout", "invalid", "rejected"])
def test_outline_failure_preserves_every_byte_and_lock(original, monkeypatch, failure):
    root, outline, before = original
    assert not candidate(root, outline, monkeypatch, failure)
    assert revision.fingerprint(root, 4) == before
    assert outline_batch_lock.is_chapter_locked(root, 4)


def test_failed_candidate_preserves_old_version_then_successfully_retries(original, monkeypatch):
    root, outline, before = original
    assert candidate(root, outline, monkeypatch)
    pending = revision.pending_path(root, 4)
    assert pending.is_file()
    monkeypatch.setattr(coordinator, "process_draft_gate", lambda ch: False)
    assert not coordinator.complete_chapter(4)
    assert pending.exists()
    assert coordinator.NOVELS_DIR == root
    for name, digest in before.items():
        if root / name != pending:
            assert revision.fingerprint(root, 4)[name] == digest

    from core import character_state, arc_state, relationship_state
    for mod, payload in [(character_state, {"characters": {"林川": {"location": "庭院"}}}),
                         (arc_state, {"current_stage": "origin"}), (relationship_state, {"relationships": []})]:
        monkeypatch.setattr(mod, "call_llm", lambda *a, body=payload, **kw: json.dumps(body))

    def write_candidate(ch):
        assert coordinator.NOVELS_DIR != root
        text = manuscript().replace("\n", "\r\n")
        coordinator._draft_file(ch).write_bytes(text.encode())
        dump(coordinator._review_file(ch), dict(report(), quality_gate={"passed": True},
                                                content_sha256=content_sha256(text)))
        return coordinator._promote_draft_to_final(ch)

    monkeypatch.setattr(coordinator, "process_draft_gate", write_candidate)
    assert coordinator.complete_chapter(4)
    assert not pending.exists()
    assert coordinator._final_file(4).read_bytes() == manuscript().replace("\n", "\r\n").encode()
    assert json.loads((root / "chapters/outline/chapter_0004.json").read_text())["title"] == "修订标题"
    assert json.loads(character_state.state_file(root, 4).read_text())["characters"]["林川"]["location"] == "庭院"
    backups = list((root / "reports/revisions").glob("*/chapters/final/chapter_0004.txt"))
    assert len(backups) == 1 and backups[0].read_bytes() == b"OLD FINAL\r\n"


def test_concurrent_edit_never_overwritten(original):
    root, _, before = original
    coordinator._draft_file(4).write_bytes(b"manual edit")
    with pytest.raises(RuntimeError, match="停止替换"):
        revision.publish(root, root / "stage", 4, before)
    assert coordinator._draft_file(4).read_bytes() == b"manual edit"


@pytest.mark.parametrize("exit_mode", ["raise", "kill"])
def test_publish_interruption_recovers_before_read(original, exit_mode):
    root, _, before = original
    stage = root / "stage"
    for rel in before:
        source = root / rel
        if source.exists():
            (stage / rel).parent.mkdir(parents=True, exist_ok=True)
            (stage / rel).write_bytes(b"changed")
    code = """
import os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from core import chapter_revision as revision
root = Path(sys.argv[2])
replace = revision._replace
def interrupt(source, target):
    replace(source, target)
    if target.parent.name == 'review' and 'stage' in source.parts:
        if sys.argv[3] == 'kill':
            os._exit(42)
        raise OSError('simulated failure')
revision._replace = interrupt
try:
    revision.publish(root, root / 'stage', 4, revision.fingerprint(root, 4))
except OSError:
    sys.exit(43)
"""
    result = subprocess.run([sys.executable, "-c", code, str(Path(__file__).resolve().parents[1]),
                             str(root), exit_mode], timeout=15)
    assert result.returncode == (42 if exit_mode == "kill" else 43)
    journal = root / "reports/revisions/active.json"
    assert journal.exists() == (exit_mode == "kill")
    coordinator.init_project(root)
    assert not journal.exists()
    assert revision.fingerprint(root, 4) == before
