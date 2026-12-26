"""跨章节事实、版本、角色口吻与失败重试。只替换外部模型响应。"""
from copy import deepcopy
import json
from unittest.mock import Mock

import pytest

from core import arc_state, chapter_state, character_state, relationship_state
from core.llm_client import LLMError
from core.novel_config import DEFAULT_CONFIG, resolved_role_models, validate_model_separation
from core.review_quality import content_sha256
from maintenance import draft_lane
from pipeline import coordinator, writer
from tests.test_narrative_revision import dump, manuscript, project, report


def models(monkeypatch):
    responses = {
        character_state: {"characters": {"周叔": {"status": "死亡", "evidence": "老周死了。"}}},
        arc_state: {"current_stage": "origin"},
        relationship_state: {"relationships": []},
    }
    calls = []
    for module, response in responses.items():
        model = Mock(return_value=json.dumps(response))
        monkeypatch.setattr(module, "call_llm", model)
        calls.append(model)
    return calls


def test_last_scene_and_dependencies(project, monkeypatch):
    root, _ = project
    calls = models(monkeypatch)
    dump(root / "characters.json", {"characters": [{"name": "老周", "aliases": ["周叔"]}]})
    text = "林川继续等。" * 1200 + "老周死了。"
    final = coordinator._final_file(4)
    final.write_bytes(text.encode())
    assert coordinator._extract_post_chapter_states(4)
    assert all("老周死了。" in model.call_args.args[4] for model in calls)
    state = character_state.load_state(root, 4)["characters"]["老周"]
    assert state["sources"]["status"] == {"chapter": 4, "evidence": "老周死了。"}
    assert coordinator._extract_post_chapter_states(4)
    assert [c.call_count for c in calls] == [1, 1, 1]
    coordinator.CONFIG["arc_state"]["temperature"] = 0.24
    assert coordinator._extract_post_chapter_states(4)
    assert [c.call_count for c in calls] == [1, 2, 1]
    relationship_state.relationship_file(root, 4).write_bytes(b"{}")
    assert coordinator._extract_post_chapter_states(4)
    assert [c.call_count for c in calls] == [1, 2, 2]
    final.write_bytes(("清晨。" + text).encode())
    assert coordinator._extract_post_chapter_states(4)
    assert [c.call_count for c in calls] == [2, 3, 3]


@pytest.mark.parametrize("failure", ["{}", "[]", "invalid", '{"current_stage":"origin"', LLMError("timeout")])
def test_draft_lane_stops_and_retries_only_failed_channel(project, monkeypatch, failure):
    root, _ = project
    text = manuscript()
    coordinator._final_file(4).write_bytes(text.encode())
    coordinator._draft_file(4).write_bytes(text.encode())
    dump(coordinator._review_file(4), dict(report(), quality_gate={"passed": True},
                                           content_sha256=content_sha256(text)))
    calls = models(monkeypatch)
    calls[1].side_effect = [failure, '{"current_stage":"origin"}']
    assert not draft_lane.process_chapter_with_shared_gate(root, 4)[0]
    assert json.loads(chapter_state.marker(root, 4).read_text())["failed"] == ["arc_state"]
    assert not coordinator.complete_chapter(5)
    assert draft_lane.process_chapter_with_shared_gate(root, 4)[0]
    assert not chapter_state.marker(root, 4).exists()
    assert coordinator.complete_chapter(4)
    assert [c.call_count for c in calls] == [1, 2, 1]


def test_returning_character_keeps_facts_and_alias_voice(project, monkeypatch):
    root, outline = project
    profiles = [{"name": f"旁人{i}", "identity": "无关档案秘密"} for i in range(10)]
    profiles.append({"name": "老周", "aliases": ["周叔"], "character_id": "c11",
                     "language_fingerprint": {"speaking_style": "倒装短句", "tone": "沙哑", "signature_words": ["成嘞"]}})
    dump(root / "characters.json", {"characters": profiles})
    dump(character_state.state_file(root, 1), {"chapter": 1, "characters": {"老周": {
        "injury": "右臂负伤", "knows": "渡口已封", "status": "死亡"}}})
    for i in range(2, 12):
        dump(character_state.state_file(root, i), {"chapter": i, "characters": {"旁人1": {"knows": "无关人物秘密"}}})
    dump(root / "chapters/outline/chapter_0012.json", dict(outline, chapter_number=12,
         summary="规划者秘密", story_beat="midpoint", characters_involved=["周叔"]))
    dump(root / "chapters/outline/chapter_0013.json", {"chapter_number": 13, "summary": "后续秘密"})
    coordinator._draft_file(11).write_text("未审草稿", encoding="utf-8")
    coordinator._final_file(11).write_text("可信终稿", encoding="utf-8")
    response = Mock(return_value=manuscript())
    monkeypatch.setattr(writer, "call_llm", response)
    assert writer.generate_chapter(12) == "success"
    prompt = response.call_args.args[1]
    for present in ("老周", "右臂负伤", "渡口已封", "死亡", "倒装短句", "沙哑", "成嘞", "可信终稿"):
        assert present in prompt
    for absent in ("无关档案秘密", "无关人物秘密", "规划者秘密", "后续秘密", "midpoint", "未审草稿"):
        assert absent not in prompt


def test_book_model_separation_accounts_for_environment_and_aliases(monkeypatch):
    cfg = deepcopy(DEFAULT_CONFIG)
    models_by_role = resolved_role_models(cfg)
    assert models_by_role["writer"] != models_by_role["book_reviewer"]
    cfg["writer"].update(provider="kimi", model="new-model")
    monkeypatch.setenv("NOVEL_BOOK_REVIEWER_PROVIDER", "moonshot")
    monkeypatch.setenv("NOVEL_BOOK_REVIEWER_MODEL", "NEW-MODEL")
    with pytest.raises(ValueError, match="book_reviewer"):
        validate_model_separation(cfg)
    cfg["book_reviewer"]["enabled"] = False
    validate_model_separation(cfg)

def test_state_change_makes_dependent_chapter_pending_until_verified(project, monkeypatch):
    root, _ = project
    calls = models(monkeypatch)
    for ch in (4, 5):
        coordinator._final_file(ch).write_text("老周死了。", encoding="utf-8")
        assert coordinator._extract_post_chapter_states(ch)
    assert not chapter_state.first_pending(root, 6)
    coordinator._final_file(4).write_text("渡口已封。", encoding="utf-8")
    calls[0].return_value = json.dumps({"characters": {"林川": {"knows": "渡口已封"}}})
    assert coordinator._extract_post_chapter_states(4)
    assert chapter_state.first_pending(root, 6) == 5
    assert coordinator._extract_post_chapter_states(5)
    assert not chapter_state.first_pending(root, 6)
    assert [c.call_count for c in calls] == [4, 3, 3]
