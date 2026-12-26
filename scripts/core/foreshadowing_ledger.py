#!/usr/bin/env python3
"""全书级伏笔台账：登记、回收、dangling 查询。

台账文件位置：projects/<book>/reports/foreshadowing_ledger.json
foreshadowing 字段约定（机器可解析）：
  埋设：[埋]描述文字（F00X）
  提及与推进：[提]F00X 再现 / [进]F00X 进展
  计划回收：[收]F00X 具体答案（只有终稿中存在证据时才算兑现）
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

from core.review_quality import content_sha256, read_manuscript
from core.workflow_state import (
    atomic_write_json, final_dir, list_outline_chapters, outline_chapter_path, report_path,
)

LEDGER_FILENAME = "foreshadowing_ledger.json"

# 伏笔类别 → 最迟回收偏移（占全书总章数比例）
CATEGORY_RESOLVE_RATIO = {
    "character_internal": 0.40,   # 角色内心线：埋设后 40% 章数内回收
    "plot_mystery": 0.50,          # 剧情谜团：埋设后半本书内
    "world_rule": 0.95,            # 世界观规则：finale 前回收
    "power_system": 0.60,          # 力量体系：60% 内回收
    "relationship": 0.25,          # 关系线：快速回收
}
DEFAULT_CATEGORY = "plot_mystery"
DEFAULT_PRIORITY = "major"
DEFAULT_LAYER = "meso"  # G7: 默认中观悬念
VALID_PRIORITIES = {"critical", "major", "minor"}
VALID_LAYERS = {"macro", "meso", "micro"}  # G7: 宏观(贯穿全书)/中观(数十章)/微观(章末钩子)
VALID_STATUSES = {"planted", "mentioned", "advanced", "claimed", "resolved", "dangling"}
THREAD_ID_RE = re.compile(r"^F(\d{3,})$")


def ledger_path(project: Path) -> Path:
    return report_path(project, LEDGER_FILENAME)


def empty_ledger(book_id: str = "", total_chapters: int = 0) -> dict:
    return {
        "version": 2,
        "book_id": book_id,
        "total_chapters": total_chapters,
        "threads": [],
        "stats": {"total": 0, "resolved": 0, "dangling": 0, "critical_dangling": 0},
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }


def load_ledger(project: Path) -> dict:
    path = ledger_path(project)
    if not path.exists():
        return empty_ledger()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) and "threads" in data else empty_ledger()
    except Exception as exc:
        return empty_ledger()


def save_ledger(project: Path, ledger: dict) -> None:
    recompute_stats(ledger)
    ledger["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    atomic_write_json(ledger_path(project), ledger)


def _next_thread_id(ledger: dict) -> str:
    max_num = 0
    for t in ledger.get("threads", []):
        m = THREAD_ID_RE.match(str(t.get("id", "")))
        if m:
            max_num = max(max_num, int(m.group(1)))
    return f"F{max_num + 1:03d}"


def compute_must_resolve_by(planted_at: int, total_chapters: int,
                            category: str = DEFAULT_CATEGORY) -> int:
    ratio = CATEGORY_RESOLVE_RATIO.get(category, CATEGORY_RESOLVE_RATIO[DEFAULT_CATEGORY])
    offset = max(1, round(total_chapters * ratio))
    return min(planted_at + offset, total_chapters)


def register_thread(ledger: dict, *, planted_at: int, setup: str,
                    category: str = DEFAULT_CATEGORY, priority: str = DEFAULT_PRIORITY,
                    total_chapters: int | None = None,
                    must_resolve_by: int | None = None,
                    thread_id: str | None = None,
                    layer: str = DEFAULT_LAYER,
                    audience_knows: bool = True,
                    character_knows: bool = False, _unique: bool = False) -> str:
    if category not in CATEGORY_RESOLVE_RATIO:
        category = DEFAULT_CATEGORY
    if priority not in VALID_PRIORITIES:
        priority = DEFAULT_PRIORITY
    if layer not in VALID_LAYERS:
        layer = DEFAULT_LAYER
    setup = str(setup or "").strip()
    if not setup:
        raise ValueError("setup 不能为空")
    tc = total_chapters if total_chapters is not None else ledger.get("total_chapters", 0)
    if must_resolve_by is None:
        must_resolve_by = compute_must_resolve_by(planted_at, tc, category)
    if thread_id is None:
        thread_id = _next_thread_id(ledger)
    # 若 id 已存在则跳过（幂等）
    if not _unique and any(t.get("id") == thread_id for t in ledger.get("threads", [])):
        return thread_id
    ledger.setdefault("threads", []).append({
        "id": thread_id,
        "planted_at": planted_at,
        "setup": setup,
        "category": category,
        "priority": priority,
        "layer": layer,  # G7: macro/meso/micro
        "audience_knows": audience_knows,  # G7: 读者是否已知此悬念存在
        "character_knows": character_knows,  # G7: 角色是否已知此悬念存在
        "status": "planted",
        "must_resolve_by": must_resolve_by,
        "resolved_at": None,
        "resolution_plan": "",
        "resolved_in_outline": False,
    })
    return thread_id


def claim_thread(ledger: dict, thread_id: str, *, claimed_at: int,
                 resolution: str = "") -> bool:
    """大纲只能计划回收，重复声明也不能转为已兑现。"""
    for t in ledger.get("threads", []):
        if t.get("id") == thread_id and t.get("status") not in {"resolved", "claimed"}:
            t.update(status="claimed", claimed_at=claimed_at, resolution_plan=resolution.strip(),
                     resolved_in_outline=True)
            return True
    return False


def _proof(text: str, setup: str, plan: str, kind: str) -> dict:
    """保守的字面证据：同一句中须同时出现铺垫和具体结果；改写难以判断时保留待核实。"""
    proof = {"setup": setup, "kind": kind, "content_sha256": content_sha256(text), "evidence": ""}
    anchors = {setup[i:i + 2] for i in range(len(setup) - 1) if setup[i:i + 2].isalnum()}
    anchors -= {"主角", "故事", "情节", "内容", "事件", "问题", "之后", "随后", "突然", "发现", "原来"}
    if not anchors:
        return proof
    result = plan.strip(" 。！？；")
    if kind != "mentioned" and (len(result) < 4 or result in setup):
        return proof
    for match in re.finditer(r"[^。！？!?\r\n]+", text):
        sentence = match.group()
        if result not in sentence:
            continue
        if kind == "resolved" and (
            text[match.end():match.end() + 1] in {"?", "？"} or
            re.search(r"未必|并非|并不|不是|尚未|没有|不曾|难道|或许|可能|猜测|怀疑", sentence)
        ):
            continue
        begin = max(0, sentence.find(result) - 60)
        evidence = sentence[begin:begin + 400]
        if any(anchor in evidence for anchor in anchors):
            proof.update(evidence=evidence, offset=match.start() + begin)
            break
    return proof


def _apply_proof(thread: dict, chapter: int, proof: dict) -> None:
    thread["content_sha256"] = proof["content_sha256"]
    if proof["evidence"]:
        thread.update(status="resolved", resolved_at=chapter, evidence=proof["evidence"])
        thread.pop("unresolved_in_text", None)
        thread.pop("failed_verify_at", None)
    else:
        thread.update(status="claimed", resolved_at=None, unresolved_in_text=True, failed_verify_at=chapter)
        thread.pop("evidence", None)


def verify_resolution_in_text(ledger: dict, chapter: int, text: str) -> dict:
    """只在内存中核验；由 sync_final_ledger 负责校验文件版本和持久化。"""
    verified, failed = [], []
    changed = False
    for t in ledger.get("threads", []):
        if chapter not in (t.get("claimed_at"), t.get("resolved_at"), t.get("failed_verify_at")):
            continue
        prior = t.copy()
        proof = _proof(text, t["setup"], t.get("resolution_plan", ""), "resolved")
        _apply_proof(t, chapter, proof)
        (verified if proof["evidence"] else failed).append(t["id"])
        changed |= prior != t
    recompute_stats(ledger)
    return {"verified": verified, "failed": failed, "changed": changed}


def recompute_stats(ledger: dict) -> dict:
    threads = ledger.get("threads", [])
    total = len(threads)
    resolved = sum(1 for t in threads if t.get("status") == "resolved")
    claimed = sum(1 for t in threads if t.get("status") == "claimed")
    failed_verify = sum(1 for t in threads if t.get("unresolved_in_text"))
    # dangling 包含所有未真正 resolved 的（planted/claimed/dangling）
    dangling = total - resolved
    critical_dangling = sum(
        1 for t in threads
        if t.get("status") != "resolved" and t.get("priority") == "critical"
    )
    ledger["stats"] = {
        "total": total, "resolved": resolved,
        "claimed": claimed,
        "claimed_unverified": claimed,
        "failed_verify": failed_verify,
        "dangling": dangling, "critical_dangling": critical_dangling,
    }
    return ledger["stats"]


def dangling_threads(ledger: dict, *, as_of_chapter: int | None = None) -> list[dict]:
    """返回所有未回收的线程；若给 as_of_chapter，进一步要求已过 must_resolve_by。"""
    out = []
    for t in ledger.get("threads", []):
        if t.get("status") == "resolved":
            continue
        if as_of_chapter is not None:
            mrb = int(t.get("must_resolve_by", 0) or 0)
            if mrb and as_of_chapter < mrb:
                continue
        out.append(t)
    return out


def parse_foreshadowing_field(value: Any) -> dict:
    """兼容旧的纯文本/多行及新数组；每个标记仅消费本条内容。"""
    result = {"planted": [], "mentioned": [], "advanced": [], "resolved": [], "has_marker": False}
    for raw in value if isinstance(value, list) else [value]:
        if not isinstance(raw, str):
            continue
        for part in re.split(r"(?=\[[埋收提进]\])|[\r\n]+", raw):
            part = part.strip(" ；;，,。\t")
            marker = re.match(r"\[([埋收提进])\]", part)
            if marker:
                result["has_marker"] = True
                part = part[3:].strip()
            kind = marker.group(1) if marker else "埋"
            ids = re.findall(r"F\d{3,}", part)
            note = re.sub(r"[（(]?F\d{3,}[）)]?", "", part).strip(" ：:、，,；;。")
            if (kind == "埋" and not note) or re.fullmatch(
                r"(?:本章|本回|本节)?(?:暂无|无|没有|未|不)(?:任何)?(?:新增|新|埋设|埋下|设置|回收|变化|推进|新设|新埋)?"
                r"(?:的)?(?:伏笔|线索)?(?:与回收|或回收|及回收)?|\[\]|none|null|n/a|[-—]+", note, re.I,
            ):
                continue
            field = {"埋": "planted", "收": "resolved", "提": "mentioned", "进": "advanced"}[kind]
            for tid in ids or ([""] if kind == "埋" else []):
                result[field].append((tid, note[:300]))
    return result


def writer_directive(value: Any) -> str:
    """不向作者暴露内部编号、计划外的揭晓或后章信息。"""
    parsed = parse_foreshadowing_field(value)
    lines = []
    for key, label in (("planted", "铺设"), ("mentioned", "再现"), ("advanced", "推进"), ("resolved", "揭晓")):
        for _, note in parsed[key]:
            if note:
                lines.append(f"- {label}：{note}")
    if not lines:
        return ""
    return "## 本章可写的线索（仅揭晓标明的答案，不照抄标签）\n" + "\n".join(lines)


def _chapter_event(value: Any) -> dict:
    parsed = parse_foreshadowing_field(value)
    # JSON 原生类型保证落盘前后相等。
    return {k: [list(pair) for pair in pairs] for k, pairs in parsed.items()
            if k != "has_marker" and pairs}


def _outline_events(chapters: list[dict]) -> dict:
    return {str(ch["chapter_number"]): event for ch in chapters
            if ch.get("chapter_number", 0) > 0 and (event := _chapter_event(ch.get("foreshadowing")))}


def _project_events(events: dict, total: int, old: dict, chapter: int | None = None, text: str = "") -> dict:
    """按章重放紧凑事件；改稿只替换本章记录，不用重读全书终稿。"""
    ledger = empty_ledger(old.get("book_id", ""), total)
    metadata = {(t["id"], t.get("planted_at"), t.get("setup")): t for t in old.get("threads", [])}
    ledger["events"] = events
    reserved = {tid for event in events.values() for tid, _ in event.get("planted", []) if tid}
    next_id = 1
    threads = {}
    for key in sorted(events, key=int):
        num, event = int(key), events[key]
        for tid, setup in event.get("planted", []):
            if not tid:
                while f"F{next_id:03d}" in reserved:
                    next_id += 1
                tid = f"F{next_id:03d}"
                next_id += 1
            if tid not in threads:
                prior = metadata.get((tid, num, setup), {})
                attributes = {k: prior[k] for k in ("category", "priority", "layer", "audience_knows", "character_knows")
                              if k in prior}
                register_thread(ledger, planted_at=num, setup=setup, thread_id=tid, _unique=True, **attributes)
                threads[tid] = ledger["threads"][-1]
        for kind in ("mentioned", "advanced", "resolved"):
            for tid, plan in event.get(kind, []):
                t = threads.get(tid)
                if not t:
                    continue
                if num == chapter:
                    proof = _proof(text, t["setup"], plan, kind)
                    event.setdefault("proof", {})[kind + tid] = proof
                if t["status"] == "resolved":
                    continue
                if kind == "resolved":
                    t.update(status="claimed", claimed_at=num, resolution_plan=plan, resolved_in_outline=True)
                proof = event.get("proof", {}).get(kind + tid)
                if not proof or proof["setup"] != t["setup"] or proof["kind"] != kind:
                    continue
                if kind == "resolved":
                    _apply_proof(t, num, proof)
                elif proof["evidence"]:
                    t.update(status=kind, last_progress_at=num, evidence=proof["evidence"],
                             content_sha256=proof["content_sha256"])
    recompute_stats(ledger)
    return ledger


def rebuild_from_outlines(project: Path, *, book_id: str = "", total_chapters: int | None = None,
                          chapters: list[dict] | None = None) -> dict:
    """投影当下章纲和已核验终稿证据；前瞻窗口大小不能代替全书章数。"""
    from core.novel_config import load_config
    if not total_chapters:
        total_chapters = int(load_config(project)["total_chapters"])
    old = load_ledger(project)
    old["book_id"] = book_id or old.get("book_id") or project.name
    events = _outline_events(list_outline_chapters(project) if chapters is None else chapters)
    for key, event in events.items():
        previous = old.get("events", {}).get(key, {})
        if "proof" not in previous or event != {k: v for k, v in previous.items() if k != "proof"}:
            continue
        # 候选工作区只含邻章终稿；维护重建/终审在原项目中按摘要核实证据是否仍有效。
        if chapters is None:
            final = final_dir(project) / f"chapter_{int(key):04d}.txt"
            if not final.is_file():
                continue
            digest = content_sha256(read_manuscript(final))
            if any(p.get("content_sha256") != digest for p in previous["proof"].values()):
                continue
        event["proof"] = previous["proof"]
    return _project_events(events, total_chapters, old)


def sync_final_ledger(project: Path, chapter: int, text: str, total_chapters: int) -> dict:
    """仅在终稿发布并验收后调用。重复同步相同内容不改写台账。"""
    final = final_dir(project) / f"chapter_{chapter:04d}.txt"
    if not text.strip() or read_manuscript(final) != text:
        raise ValueError("伏笔台账更新前终稿已变更")
    path = ledger_path(project)
    old = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    outline_file = outline_chapter_path(project, chapter)
    outline = json.loads(outline_file.read_text(encoding="utf-8")) if outline_file.exists() else {}
    if outline and outline.get("chapter_number") != chapter:
        raise ValueError("伏笔台账与大纲章号不匹配")
    if old.get("version") == 2 and "events" in old:
        events = dict(old["events"])
    else:
        events = _outline_events([c for c in list_outline_chapters(project) if c["chapter_number"] <= chapter])
    key = str(chapter)
    event = _chapter_event(outline.get("foreshadowing"))
    if event:
        events[key] = event
    else:
        events.pop(key, None)
    ledger = _project_events(events, total_chapters, old, chapter, text)
    changed = (old.get("version") != 2 or old.get("total_chapters") != total_chapters
               or ledger["threads"] != old.get("threads") or old.get("events") != events)
    if changed:
        save_ledger(project, ledger)
    return {
        "verified": [t["id"] for t in ledger["threads"] if t.get("resolved_at") == chapter],
        "failed": [t["id"] for t in ledger["threads"] if t.get("failed_verify_at") == chapter],
        "changed": changed,
    }


def _selftest() -> None:
    led = empty_ledger("test", total_chapters=60)
    f1 = register_thread(led, planted_at=7, setup="战无双杀气失控",
                         category="character_internal", priority="critical")
    assert f1 == "F001", f1
    assert led["threads"][0]["must_resolve_by"] == 7 + round(60 * 0.40)
    f2 = register_thread(led, planted_at=12, setup="第四元缺陷", category="plot_mystery")
    assert f2 == "F002"
    assert len(dangling_threads(led)) == 2
    assert dangling_threads(led, as_of_chapter=5) == []  # 都没过最迟章
    assert len(dangling_threads(led, as_of_chapter=60)) == 2
    assert claim_thread(led, "F001", claimed_at=26, resolution="杀气被稳定")
    verify_resolution_in_text(led, 26, "战无双的杀气被稳定。")
    assert led["stats"]["resolved"] == 1 and led["stats"]["dangling"] == 1
    parsed = parse_foreshadowing_field("[埋]战无双杀气失控（F007）\n[收]F003 身世揭晓——他是混沌投射")
    assert parsed["planted"] == [("F007", "战无双杀气失控")], parsed["planted"]
    assert parsed["resolved"] == [("F003", "身世揭晓——他是混沌投射")], parsed["resolved"]
    # rebuild 覆盖测试
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        proj = Path(td)
        odir = proj / "chapters" / "outline"
        odir.mkdir(parents=True)
        for num, foreshadow in [
            (7, "[埋]战无双杀气失控（F101）"),
            (12, "[埋]第四元缺陷（F102）"),
            (26, "[收]F101 杀气失控被姬雪潇稳定"),
        ]:
            (odir / f"chapter_{num:04d}.json").write_text(
                json.dumps({"chapter_number": num, "foreshadowing": foreshadow},
                           ensure_ascii=False), encoding="utf-8")
        led2 = rebuild_from_outlines(proj, total_chapters=60)
        ids = {t["id"]: t for t in led2["threads"]}
        assert ids["F101"]["status"] == "claimed", ids["F101"]
        assert ids["F102"]["status"] == "planted", ids["F102"]
        assert led2["stats"]["dangling"] == 2, led2["stats"]
    print("foreshadowing_ledger selftest OK")


if __name__ == "__main__":
    _selftest()
