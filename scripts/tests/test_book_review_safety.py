"""Whole-book publication, invalidation and range isolation; no external services."""
import json
import sys

import pytest

from core.novel_config import ensure_project_structure
from core.review_quality import content_sha256
from maintenance import book_repair as repair
from maintenance import book_reviewer as book
from pipeline import coordinator
from tests.test_narrative_revision import dump, manuscript, report


def put_chapter(project, number, text):
    paths = book.chapter_paths(project, number)
    for key in ("draft", "final"):
        paths[key].write_text(text, encoding="utf-8", newline="")
    dump(paths["review"], {
        **report(9.5), "chapter_number": number, "quality_gate": {"passed": True},
        "content_sha256": content_sha256(text),
    })


@pytest.fixture
def ready(tmp_path, monkeypatch):
    ensure_project_structure(tmp_path)
    dump(tmp_path / "config.json", {
        "total_chapters": 5, "media": {"enabled": False},
        "coordinator": {"background_monitors_enabled": False},
        "book_reviewer": {"workers": 1, "segment_size": 2, "volume_size": 4},
    })
    dump(tmp_path / "world.json", {"title": "审查验证"})
    dump(tmp_path / "characters.json", {"protagonist": {"name": "林川"}})
    for number in range(1, 6):
        paths = book.chapter_paths(tmp_path, number)
        dump(paths["outline"], {"chapter_number": number, "title": f"等候{number}"})
        dump(paths["outline_review"], {**report(9.5), "chapter_number": number, "design_gate_passed": True})
        put_chapter(tmp_path, number, manuscript().replace("时辰", f"时辰{number}"))
    calls = []
    overrides = {}

    def respond(config, project, section, system, prompt, *, raw_name, **kwargs):
        calls.append(raw_name)
        result = {"status": "completed", "issues": [], "score": 9.5}
        if raw_name == "book_final_review":
            result.update(verdict="通过发布", executive_summary="原委已明。")
        else:
            start, end = map(int, raw_name.split("_")[-2:])
            result.update(range=f"{start}-{end}", verdict="通过", summary="承接自然。")
        return json.dumps({**result, **overrides.get(raw_name, {})}, ensure_ascii=False)

    monkeypatch.setattr(book, "call_review_ai", respond)
    monkeypatch.setattr(sys, "argv", ["book_reviewer", "--project", str(tmp_path)])
    coordinator.init_project(tmp_path)
    return tmp_path, calls, overrides


FINAL = "book_final_review"
SEGMENT = "book_segment_0003_0004"
VOLUME = "book_volume_0001_0004"


def test_cache_binds_chapter_middle_upstream_reports_settings_and_force(ready, monkeypatch):
    project, calls, _ = ready
    assert book.main() == 0 and coordinator.book_review_gate_passed()
    first = calls.copy()
    assert len(first) == 6  # 3 segments, 2 volumes, 1 final
    calls.clear()
    assert book.main() == 0 and calls == []

    text = book.chapter_paths(project, 4)["final"].read_text(encoding="utf-8")
    middle = len(text) // 2
    put_chapter(project, 4, text[:middle] + "院里多了个人。" + text[middle:])
    assert not coordinator.book_review_gate_passed()
    assert book.main() == 0 and calls == [SEGMENT, VOLUME, FINAL]
    calls.clear()
    path = project / "reports/book_review/segments/segment_0003_0004.json"
    dump(path, {**book.load_json(path), "summary": "补充审查意见"})
    assert not coordinator.book_review_gate_passed()
    assert book.main() == 0 and calls == [VOLUME, FINAL]
    calls.clear()
    monkeypatch.setattr(book, "PROMPT_VERSION", "test-version")
    assert not coordinator.book_review_gate_passed()
    assert book.main() == 0 and calls == first
    calls.clear()
    cfg = book.load_json(project / "config.json")
    cfg["book_reviewer"]["temperature"] = 0.321
    dump(project / "config.json", cfg)
    assert not coordinator.book_review_gate_passed()
    assert book.main() == 0 and calls == first
    calls.clear()
    monkeypatch.setattr(sys, "argv", [*sys.argv, "--force"])
    assert book.main() == 0 and calls == first


@pytest.mark.parametrize("stage,change", [
    (SEGMENT, {"status": "failed"}), (VOLUME, {"range": "2-3"}),
    (FINAL, {"verdict": ""}), (FINAL, {"score": 12}), (FINAL, {"score": True}),
    (FINAL, {"score": float("nan")}), (FINAL, {"score": "9.5"}),
])
def test_incomplete_reports_never_publish_or_repair_even_with_old_success(ready, monkeypatch, stage, change):
    project, calls, overrides = ready
    assert book.main() == 0
    calls.clear()
    overrides[stage] = change
    monkeypatch.setattr(sys, "argv", [*sys.argv, "--force"])
    assert book.main() == 1
    if stage != FINAL:
        assert FINAL not in calls
    assert not coordinator.book_review_gate_passed()
    assert book.load_json(project / "reports/book_review/manifest.json")["status"] == "incomplete"
    monkeypatch.setattr(coordinator, "run_book_review", lambda **kw: 0)
    coordinator.CONFIG["book_reviewer"].update(repair_human_warmth_streaks_on_failure=True,
                                               repair_relationship_targets_on_failure=True)
    for name in ("repair_book_relationship_targets", "repair_book_human_warmth_streaks"):
        monkeypatch.setattr(coordinator, name, lambda **kw: pytest.fail("Incomplete review started repairs"))
    assert not coordinator.process_book_review_gate(push_on_failure=False)


@pytest.mark.parametrize("stage,change", [
    (FINAL, {"verdict": "修订后发布"}), (FINAL, {"verdict": "不建议发布"}),
    (FINAL, {"score": 8.4}), (SEGMENT, {"issues": [{"severity": "critical", "chapters": [4]}]}),
])
def test_completed_but_negative_review_cannot_publish(ready, stage, change):
    _, _, overrides = ready
    overrides[stage] = change
    assert book.main() == 0
    assert not coordinator.book_review_gate_passed()


@pytest.mark.parametrize("cause", ["missing", "duplicate", "stale", "state_pending", "pending_revisions"])
def test_missing_stale_or_blocked_chapter_halts_before_ai(ready, cause):
    project, calls, _ = ready
    paths = book.chapter_paths(project, 4)
    if cause == "missing":
        paths["final"].unlink()
    elif cause == "duplicate":
        put_chapter(project, 4, book.chapter_paths(project, 1)["final"].read_text(encoding="utf-8"))
    elif cause == "stale":
        paths["draft"].write_text("未审版本。", encoding="utf-8")
    else:
        dump(project / f"reports/{cause}/chapter_0004.json", {"status": "pending"})
    assert book.main() == 1 and calls == []
    assert not coordinator.book_review_gate_passed()


def test_range_isolated_through_both_entry_points(ready, monkeypatch):
    project, calls, _ = ready
    outside = book.chapter_paths(project, 1)["draft"]
    outside.write_text("范围外的未审稿。", encoding="utf-8")
    for name in ("summary_report.json", "story_flow_audit.json", "progress.json",
                 "book_review/manifest.json", "book_review/local_full_scan.json", "book_review/final_book_review.json"):
        dump(project / "reports" / name, {"old": True})
    before = {path: path.read_bytes() for path in (project / "reports").rglob("*.json")}
    monkeypatch.setattr(sys, "argv", [*sys.argv, "--start", "4", "--end", "5", "--force"])
    assert book.main() == 0 and calls == ["book_segment_0004_0005", "book_volume_0004_0005"]
    monkeypatch.setattr(sys, "argv", ["coordinator", "--project", str(project), "--skip-planner",
                                      "--start", "4", "--end", "5", "--force-book-review"])
    monkeypatch.setattr(coordinator, "run_serial_quality_workflow", lambda *a: True)
    for name in ("_push_task_complete", "process_book_review_gate", "run_story_flow_audit_report",
                 "ensure_wechat_pusher_process", "ensure_gate_watchdog_processes"):
        monkeypatch.setattr(coordinator, name, lambda *a, **kw: pytest.fail("Unexpected full-book operation"))
    assert coordinator.main() == 0
    summary = book.load_json(project / "reports/book_review_0004_0005/summary_report.json")
    assert summary["range"] == "4-5" and summary["total_chapters"] == summary["target_chapters"] == 2
    assert outside.read_text(encoding="utf-8") == "范围外的未审稿。"
    assert all(path.read_bytes() == content for path, content in before.items())


@pytest.mark.parametrize("change", [None, "pending", "manuscript"])
def test_whole_run_rechecks_before_notification(ready, monkeypatch, change):
    project, _, _ = ready
    assert book.main() == 0
    complete = []
    monkeypatch.setattr(coordinator, "run_serial_quality_workflow", lambda *a: True)
    monkeypatch.setattr(coordinator, "run_book_review", lambda **kw: 0)
    monkeypatch.setattr(coordinator, "_push_task_complete", lambda **data: complete.append(data))
    monkeypatch.setattr(coordinator, "_push_error", lambda **kw: pytest.fail("Unexpected notification"))

    def audit(*args):
        if change == "pending":
            dump(project / "reports/state_pending/chapter_0004.json", {"status": "pending"})
        elif change == "manuscript":
            put_chapter(project, 4, manuscript().replace("时辰", "名字"))

    monkeypatch.setattr(coordinator, "run_story_flow_audit_report", audit)
    monkeypatch.setattr(sys, "argv", ["coordinator", "--project", str(project), "--skip-planner"])
    assert coordinator.main() == (0 if not change else 1)
    assert len(complete) == (0 if change else 1)
    progress = book.load_json(project / "reports/progress.json")
    assert progress["last_final_chapter"] == (3 if change == "pending" else 5)


def test_standalone_repair_never_cleans_untargeted_chapters_or_uses_stale_report(ready, monkeypatch):
    project, _, overrides = ready
    paths = book.chapter_paths(project, 1)
    put_chapter(project, 1, manuscript().replace("林川", "沈博文"))
    before = {path: path.read_bytes() for path in paths.values()}
    overrides[FINAL] = {"issues": [{"chapters": [1], "severity": "critical"}]}
    assert book.main() == 0
    monkeypatch.setattr(sys, "argv", ["book_repair", "--project", str(project)])
    monkeypatch.setattr(repair, "call_patch_model", lambda *a: pytest.fail("Unexpected patch"))
    assert repair.main() == 0
    assert all(path.read_bytes() == value for path, value in before.items())
    dump(project / "reports/state_pending/chapter_0004.json", {"status": "pending"})
    monkeypatch.setattr(sys, "argv", [*sys.argv, "--from-review"])
    assert repair.main() == 1
    assert all(path.read_bytes() == value for path, value in before.items())


@pytest.mark.parametrize("mode", ["no-review", "unknown-verdict", "stale", "sync-failed", "published"])
def test_standalone_repair_publishes_only_fully_verified_candidate(ready, monkeypatch, mode):
    project, _, overrides = ready
    overrides[FINAL] = {"verdict": "修订后发布", "issues": [{"chapters": [4], "severity": "major"}]}
    assert book.main() == 0
    paths = book.chapter_paths(project, 4)
    before = {path: path.read_bytes() for path in paths.values()}
    updated = before[paths["final"]].decode().replace("林川留在原处。", "林川留在门外。")
    monkeypatch.setattr(repair, "call_patch_model", lambda *a: {
        "chapter": 4, "operations": [{"old": "林川留在原处。", "new": "林川留在门外。"}],
    })

    def review(stage, chapter, candidate, review_path):
        assert stage != project and mode != "no-review" and candidate.read_text(encoding="utf-8") == updated
        data = {**report(9.5, "未知" if mode == "unknown-verdict" else "通过"), "quality_gate": {"passed": True},
                "content_sha256": content_sha256("旧稿" if mode == "stale" else updated)}
        dump(review_path, data)
        return data

    def sync(stage, config, chapter, log):
        assert chapter == 4 and stage != project and mode in {"published", "sync-failed"}
        assert paths["final"].read_bytes() == before[paths["final"]]
        dump(stage / "reports/state_versions/chapter_0004.json", {"content_sha256": content_sha256(updated)})
        return mode == "published"

    monkeypatch.setattr(repair, "run_reviewer", review)
    monkeypatch.setattr(repair.chapter_state, "sync_chapter", sync)
    args = ["book_repair", "--project", str(project), "--from-review"]
    monkeypatch.setattr(sys, "argv", args + (["--no-review"] if mode == "no-review" else []))
    assert repair.main() == (0 if mode in {"no-review", "published"} else 1)
    candidate = project / "reports/book_repair/candidates/chapter_0004.txt"
    assert candidate.read_text(encoding="utf-8") == updated
    version = project / "reports/state_versions/chapter_0004.json"
    if mode == "published":
        assert paths["draft"].read_bytes() == paths["final"].read_bytes() == updated.encode()
        assert book.load_json(paths["review"])["content_sha256"] == book.load_json(version)["content_sha256"]
        backups = list((project / "reports/revisions").glob("*/chapters/final/chapter_0004.txt"))
        assert len(backups) == 1 and backups[0].read_bytes() == before[paths["final"]]
        assert not book.current_publication_review(project, coordinator.CONFIG)
    else:
        assert not version.exists()
        assert all(path.read_bytes() == value for path, value in before.items())
