"""只用临时项目核对大纲、正文、终稿和全书审查的伏笔契约。"""
import json

import pytest

from core import foreshadowing_ledger as ledger
from core.review_quality import content_sha256
from maintenance import book_reviewer, foreshadowing_audit
from pipeline import outliner, writer
from tests.test_narrative_revision import dump, manuscript, project


def outline(root, chapter, value):
    dump(root / f"chapters/outline/chapter_{chapter:04d}.json",
         {"chapter_number": chapter, "foreshadowing": value})


def publish(root, chapter, text):
    final = root / f"chapters/final/chapter_{chapter:04d}.txt"
    final.parent.mkdir(parents=True, exist_ok=True)
    final.write_text(text, encoding="utf-8", newline="")
    return ledger.sync_final_ledger(root, chapter, text, 2000)


def test_lookahead_and_empty_entries_do_not_create_early_payoff(tmp_path):
    dump(tmp_path / "config.json", {"total_chapters": 2000})
    outline(tmp_path, 1, "[埋]山门失踪的黑剑（F001）")
    for i, value in enumerate([[], None, "无", "本章无新增伏笔", "暂无", "没有新伏笔", "本章未埋设伏笔"], 2):
        outline(tmp_path, i, value)
    for end in (20, 100):
        outline(tmp_path, end, [])
        result = ledger.rebuild_from_outlines(tmp_path)
        assert result["stats"]["total"] == 1
        assert result["threads"][0]["must_resolve_by"] == 1001
        assert not ledger.dangling_threads(result, as_of_chapter=11)
    assert not ledger.ledger_path(tmp_path).exists()


def test_projected_plans_are_not_evidence_even_when_repeated(tmp_path):
    outline(tmp_path, 1, "[埋]黑剑（F001）[埋]玉佩（F002）")
    outline(tmp_path, 2, "[收]F001 黑剑沉入河底；[收]F002 玉佩藏在屋里")
    outline(tmp_path, 3, ["[收]F002 玉佩藏在屋里"])
    result = ledger.rebuild_from_outlines(tmp_path, total_chapters=10)
    assert result["stats"]["claimed"] == 2
    assert [t["resolution_plan"] for t in result["threads"]] == ["黑剑沉入河底", "玉佩藏在屋里"]
    summary = book_reviewer._summarize_foreshadowing_ledger(result, 10)
    assert summary["resolved_total"] == 0
    assert summary["planted_total"] == summary["dangling_total"] == len(summary["dangling_detail"]) == 2


@pytest.mark.parametrize("text", [
    "他路过山门，兜里还剩三个铜板。", "黑剑仍旧下落不明。", "难道黑剑藏在塘底？", "黑剑藏在塘底？",
])
def test_mentions_do_not_pay_off_and_repaired_final_reopens(tmp_path, text):
    outline(tmp_path, 1, "[埋]山门失踪的黑剑（F001）")
    outline(tmp_path, 2, "[收]F001 黑剑藏在塘底")
    first = "他打开信纸。\r\n黑剑藏在塘底。"
    assert publish(tmp_path, 2, first)["verified"] == ["F001"]
    verified = ledger.load_ledger(tmp_path)["threads"][0]
    assert verified["evidence"] in first and verified["content_sha256"] == content_sha256(first)
    assert ledger.rebuild_from_outlines(tmp_path, total_chapters=2000)["stats"]["resolved"] == 1
    assert publish(tmp_path, 2, text)["failed"] == ["F001"]
    reopened = ledger.load_ledger(tmp_path)["threads"][0]
    assert not reopened["resolved_at"] and not reopened.get("evidence")
    assert reopened["unresolved_in_text"] and reopened["content_sha256"] == content_sha256(text)
    assert not publish(tmp_path, 2, text)["changed"]
    assert publish(tmp_path, 2, first)["verified"] == ["F001"]


def test_actions_preserve_independent_progress_across_lookahead(tmp_path):
    outline(tmp_path, 1, ["[埋]黑剑（F001）", "[埋]玉佩（F002）"])
    outline(tmp_path, 2, ["[提]F001 黑剑", "[进]F002 玉佩裂了一半"])
    outline(tmp_path, 3, "[收]F001 黑剑藏在塘底")
    publish(tmp_path, 2, "黑剑被人惦记。玉佩裂了一半。")
    current = ledger.load_ledger(tmp_path)
    assert [t["status"] for t in current["threads"]] == ["mentioned", "advanced"]
    assert current["stats"]["dangling"] == 2
    publish(tmp_path, 3, "黑剑藏在塘底。")
    assert ledger.load_ledger(tmp_path)["stats"]["resolved"] == 1
    outline(tmp_path, 3, [])
    publish(tmp_path, 3, "太阳落下。")
    assert ledger.load_ledger(tmp_path)["threads"] == current["threads"]


def test_empty_sync_no_rescan_or_write_and_rejects_stale_text(tmp_path, monkeypatch):
    assert publish(tmp_path, 1, "夜色渐深。")["changed"]
    path = ledger.ledger_path(tmp_path)
    before = path.stat().st_mtime_ns
    monkeypatch.setattr(ledger, "list_outline_chapters", lambda *a: pytest.fail("重复扫描大纲"))
    assert not publish(tmp_path, 2, "雨停了。")["changed"]
    with pytest.raises(ValueError, match="终稿已变更"):
        ledger.sync_final_ledger(tmp_path, 2, "旧版本", 2000)
    assert path.stat().st_mtime_ns == before


def test_writer_candidate_can_only_see_this_chapter_and_cannot_update_ledger(project, monkeypatch):
    root, current = project
    outline(root, 1, "[埋]山门失踪的黑剑（F001）")
    publish(root, 1, "黑剑不见了。")
    current["foreshadowing"] = ["[进]F001 剑鞘被遗弃在船头"]
    dump(root / "chapters/outline/chapter_0004.json", current)
    outline(root, 5, "[收]F001 黑剑藏在塘底")
    before = ledger.ledger_path(root).read_bytes()
    prompts = []
    def generate(system, prompt, **kwargs):
        prompts.append(prompt)
        return manuscript()
    monkeypatch.setattr(writer, "call_llm", generate)
    assert writer.generate_chapter(4, output_file=root / "candidate.txt") == "success"
    assert "剑鞘被遗弃在船头" in prompts[0]
    assert "黑剑藏在塘底" not in prompts[0] and "本章必须回收" not in prompts[0]
    assert ledger.ledger_path(root).read_bytes() == before


@pytest.mark.parametrize("candidate", [True, False])
def test_volume_mismatch_rejected_before_write(project, monkeypatch, candidate):
    root, current = project
    dump(root / "volume_outline.json", {"volumes": [{"start_chapter": 1, "end_chapter": 5, "climax_chapter": 4}]})
    original = root / "chapters/outline/chapter_0004.json"
    before = original.read_bytes()
    new = dict(current, title="失败的候选", foreshadowing=["[埋]黑剑（F001）"])
    monkeypatch.setattr(outliner, "call_llm", lambda *a, **kw: json.dumps({"chapters": [new]}, ensure_ascii=False))
    target = root / "candidate.json" if candidate else None
    assert outliner.generate_outline_range(4, 4, chapter=4, candidate_file=target) is False
    assert original.read_bytes() == before
    assert not ledger.ledger_path(root).exists()
    if candidate:
        assert not target.exists()


def test_maintenance_only_plans_once_and_cannot_modify_published_outlines(tmp_path, monkeypatch):
    outline(tmp_path, 1, "[埋]黑剑（F001）")
    outline(tmp_path, 2, [])
    calls = []
    def plan(*args):
        calls.append(1)
        return {"status": "completed", "target_chapter": 2, "foreshadowing_update": "[收]F001 黑剑藏在塘底"}
    monkeypatch.setattr(foreshadowing_audit, "generate_resolution_patch", plan)
    result = foreshadowing_audit.run_audit(tmp_path, {"total_chapters": 2}, apply_patches=True,
                                         max_rounds=3, block_threshold=0)
    assert len(calls) == 1 and result["stats"]["claimed"] == 1 and not result["stats"]["resolved"]
    publish(tmp_path, 2, "黑剑藏在塘底。")
    assert not foreshadowing_audit.apply_patch(tmp_path, {"target_chapter": 2, "foreshadowing_update": "错误"})


def test_rebuild_checks_final_bytes_and_does_not_relabel_legacy_threads(tmp_path):
    outline(tmp_path, 1, ["海边断掉的玉佩", "[埋]山门失踪的黑剑（F001）"])
    outline(tmp_path, 2, "[收]F001 黑剑藏在塘底")
    publish(tmp_path, 2, "黑剑藏在塘底。")
    current = ledger.rebuild_from_outlines(tmp_path, total_chapters=2000)
    assert {t["id"]: t["status"] for t in current["threads"]} == {"F001": "resolved", "F002": "planted"}
    # 终稿被手工换掉但尚未重跑同步，终审或审计重建不能沿用原文证据。
    (tmp_path / "chapters/final/chapter_0002.txt").write_text("空空如也。", encoding="utf-8")
    rebuilt = ledger.rebuild_from_outlines(tmp_path, total_chapters=2000)
    assert rebuilt["stats"]["resolved"] == 0 and rebuilt["stats"]["claimed"] == 1
