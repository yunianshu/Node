"""隔离测试：统一审稿、发布、进度与返修依据，不调用真实模型。"""
import json
from unittest.mock import Mock

import pytest

from core import ai_flavor_detector as ai, workflow_state as state
from core.review_quality import content_sha256
from pipeline import coordinator, draft_gate, reviewer, writer
from tests.test_narrative_revision import dump, manuscript, project, report


def put_review(chapter, text, score=9.5):
    coordinator._draft_file(chapter).write_bytes(text.encode())
    data = dict(report(score), chapter_number=chapter, content_sha256=content_sha256(text),
                quality_gate={"passed": True, "reasons": []})
    dump(coordinator._review_file(chapter), data)
    return data


@pytest.mark.parametrize("chapter,score,passed", [(1, 8.8, False), (3, 9, True), (4, 8.5, True)])
def test_same_threshold_for_review_progress_and_publication(project, monkeypatch, chapter, score, passed):
    root, _ = project
    text = manuscript().rstrip("。") + "……"
    old = put_review(chapter, text, score)
    monkeypatch.setattr(reviewer, "call_llm", Mock(return_value=json.dumps(old)))
    rt = coordinator.runtime_context()
    assert state.scan_one_chapter(root, chapter).review_ok is passed
    assert draft_gate.draft_gate_passed(rt, chapter) is passed
    result = reviewer.review_chapter(chapter, force=True)
    assert result["quality_gate"]["passed"] is passed
    assert result["quality_gate"]["review_min_score"] == (9 if chapter <= 3 else 8.5)
    assert draft_gate.promote_draft_to_final(rt, chapter) is passed
    assert state.scan_one_chapter(root, chapter).final_ok is passed
    if passed:
        assert coordinator._final_file(chapter).read_bytes() == text.encode()
    else:
        assert result["revision_blocked"] and result["verdict"] == "需修改"


@pytest.mark.parametrize("problem", ["ending_maybe_truncated", "duplicate_paragraphs"])
def test_structure_invalidates_old_success_and_stops_without_edits(project, monkeypatch, problem):
    root, _ = project
    text = manuscript()[:-1] if problem == "ending_maybe_truncated" else "这是没有继续推动任何事情的重复段落，用于核对重复检查。\n" * 200
    put_review(4, text)
    rt = coordinator.runtime_context()
    assert not state.scan_one_chapter(root, 4).review_ok
    assert not draft_gate.promote_draft_to_final(rt, 4)
    assert problem in coordinator._load_json_file(coordinator._review_file(4))["quality_gate"]["reasons"]
    put_review(4, text)
    monkeypatch.setattr(reviewer, "call_llm", Mock(return_value=json.dumps(report(9.8))))
    monkeypatch.setattr(coordinator, "_push_gate_failure", Mock())
    calls = []

    def run(name, *args):
        calls.append(name)
        assert name == "reviewer.py" and "--force" in args
        return int(reviewer.review_chapter(4, force=True)["status"] != "completed")

    monkeypatch.setattr(coordinator, "run_script", run)
    assert not draft_gate.process_draft_gate(rt, 4)
    assert calls == ["reviewer.py"]
    assert problem in coordinator._load_json_file(coordinator._review_file(4))["quality_gate"]["reasons"]
    assert not coordinator._final_file(4).exists()
    assert coordinator._draft_file(4).read_bytes() == text.encode()


def test_only_latest_located_fact_goes_to_revision(project, monkeypatch):
    original = manuscript() + "\n钟声响了四下。"
    coordinator._draft_file(4).write_bytes(original.encode())
    edit = {"type": "replace", "old": "钟声响了四下。", "new": "钟声响了三下。"}
    suggestion = "把四下改为三下"
    result = report(8.2, "需修改", [edit])
    result.update(weaknesses=["钟声次数不对"], suggestions=[suggestion])
    model = Mock(return_value=json.dumps(result))
    monkeypatch.setattr(reviewer, "call_llm", model)
    current = reviewer.review_chapter(4)
    assert current["local_analysis"]["human_warmth_detection"]["passed"] is False
    assert "human_warmth_detection" not in model.call_args.args[1]
    earlier = dict(current, overall_score=8.4, suggestions=["旧稿建议"], content_sha256="outdated")
    reviews = [coordinator._review_feedback(data, 4, "draft", index, 1)
               for index, data in enumerate([earlier, current], 1)]
    feedback = coordinator._write_gate_feedback(4, "draft", reviews, 2)
    selected = writer._load_feedback_as_review(feedback, 4)
    assert selected["suggestions"] == [suggestion]
    assert selected["content_sha256"] == content_sha256(original)
    patch = Mock(return_value=json.dumps({"edits": [edit]}))
    monkeypatch.setattr(writer, "call_llm", patch)
    assert writer.generate_chapter(4, review_feedback=feedback) == "success"
    assert "旧稿建议" not in patch.call_args.args[1] and "补出关系" not in patch.call_args.args[1]
    assert coordinator._draft_file(4).read_bytes() == original.replace(edit["old"], edit["new"]).encode()
    assert writer.generate_chapter(4, review_feedback=feedback) == "failed"
    patch.assert_called_once()


@pytest.mark.parametrize("dialogue", ["“就这样？”", "「就这样？」", '"就这样？"', "“就这些？”"])
def test_dialogue_is_not_a_narrative_summary(project, dialogue):
    text = manuscript() + f"\n{dialogue}她问，把剩下的半张饼递了回去。"
    put_review(4, text)
    assert draft_gate.promote_draft_to_final(coordinator.runtime_context(), 4)
    assert not ai.check_text_ai_gate(text + "\n故事才刚刚开始。")["passed"]
    assert not ai.check_text_ai_gate(text + "\n以下是正文。")["passed"]


def test_ambiguous_narrative_markers_are_advisory():
    text = "他既怕风又怕雨，还得守着这几箱书。就这样熬到了天亮。"
    result = ai.detect_ai_flavor(text)
    assert {issue["type"] for issue in result["issues"]} >= {"parallel_sentiment", "summary_ending"}
    assert ai.evaluate_ai_gate(result)["passed"]


def test_invalid_anchor_reaudits_same_text_before_revision(project, monkeypatch):
    text = manuscript()
    coordinator._draft_file(4).write_bytes(text.encode())
    reviewer.CONFIG["reviewer"]["semantic_retries"] = 1
    bad = report(8.2, "需修改", [{"type": "delete", "old": "这一段的记号"}])
    bad.update(weaknesses=["重复"], suggestions=["只删除多余的说明"])
    model = Mock(side_effect=[json.dumps(bad), json.dumps(report(9.1))])
    monkeypatch.setattr(reviewer, "call_llm", model)
    result = reviewer.review_chapter(4)
    assert model.call_count == 2
    assert "锚点不唯一" in model.call_args.args[0]
    assert result["content_sha256"] == content_sha256(text) and result["quality_gate"]["passed"]
    assert coordinator._draft_file(4).read_bytes() == text.encode()


def test_cache_invalidates_changed_chapter_then_policy_and_lexicon(project, monkeypatch):
    root, _ = project
    for chapter in (4, 5):
        put_review(chapter, manuscript())
        coordinator._final_file(chapter).write_bytes(manuscript().encode())
    scan = Mock(wraps=state.scan_one_chapter)
    monkeypatch.setattr(state, "scan_one_chapter", scan)

    def cached():
        return state.scan_chapter_status(root, 1, 5, use_cache=True)

    assert cached()[4].final_ok
    scan.reset_mock()
    assert cached()[4].final_ok and not scan.called
    valid_outline_review = {"status": "completed", "overall_score": 9.5, "verdict": "通过", "chapter_number": 4}
    dump(state.outline_review_path(root, 4), dict(valid_outline_review, chapter_number=5))
    assert not cached()[4].outline_review_ok
    scan.reset_mock()
    dump(state.outline_review_path(root, 4), valid_outline_review)
    assert cached()[4].outline_review_ok
    assert [call.args[1] for call in scan.call_args_list] == [4]
    dump(root / "config.json", {"total_chapters": 5, "quality": {"critical_dimension_min_scores": {"pacing": 9.8}}})
    assert not cached()[4].final_ok
    dump(root / "config.json", {"total_chapters": 5})
    assert cached()[4].final_ok
    dump(root / "ai_flavor_lexicon.json", {"meta_narration": ["林川留在原处"]})
    assert not cached()[4].final_ok
    (root / "ai_flavor_lexicon.json").unlink()
    assert cached()[4].final_ok
    coordinator._final_file(5).write_bytes(manuscript().replace("林川", "李四").encode())
    updated = cached()
    assert updated[4].final_ok and not updated[5].final_ok
