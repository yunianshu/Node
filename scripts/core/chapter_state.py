"""终稿的派生状态。先写待补抽标记；只在三路快照和伏笔台账全部落盘后清除。"""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path

from core import arc_state, character_state, relationship_state, foreshadowing_ledger
from core.llm_client import resolve_base_url, resolve_model, resolve_provider
from core.review_quality import content_sha256, read_manuscript
from core.workflow_state import atomic_write_json


def marker(project, chapter):
    return project / "reports/state_pending" / f"chapter_{chapter:04d}.json"


def manifest_path(project, chapter):
    return project / "reports/state_versions" / f"chapter_{chapter:04d}.json"


def _read(path: Path):
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path.name} 不是合法对象")
    return data


def _digest(data):
    return content_sha256(json.dumps(data, sort_keys=True, ensure_ascii=False))


def first_pending(project: Path, before: int) -> int | None:
    pending = []
    for folder in ("state_pending", "pending_revisions"):
        for path in (project / "reports" / folder).glob("chapter_*.json"):
            num = path.stem.removeprefix("chapter_")
            if num.isdecimal() and int(num) < before:
                pending.append(int(num))
    return min(pending, default=None)


def sync_chapter(project: Path, config: dict, chapter: int, log) -> bool:
    final = project / "chapters/final" / f"chapter_{chapter:04d}.txt"
    pending = marker(project, chapter)
    version = manifest_path(project, chapter)
    atomic_write_json(pending, {"chapter": chapter, "status": "syncing"})
    try:
        text = read_manuscript(final)
        if not text.strip():
            raise ValueError("缺少终稿正文")
        source = content_sha256(text)
        meta = _read(project / "characters.json")
        try:
            previous = _read(version)
        except ValueError:
            previous = {}
        channels = (
            ("character_state", character_state.state_file, character_state.latest_state_before,
             character_state.extract_character_states),
            ("arc_state", arc_state.arc_file, arc_state.latest_arc_before, arc_state.extract_arc_progress),
            ("relationship_state", relationship_state.relationship_file,
             relationship_state.latest_relationships_before, relationship_state.extract_relationship_states),
        )

        def sync_one(channel):
            name, filename, prior, extract = channel
            target = filename(project, chapter)
            provider = resolve_provider(config, name)
            key = _digest([1, source, meta, prior(project, chapter), config.get(name, {}),
                           provider, resolve_model(config, name), resolve_base_url(config, name, provider)])
            old = previous.get(name)
            if (isinstance(old, dict) and old.get("input") == key and target.is_file()
                    and old.get("output") == content_sha256(read_manuscript(target))):
                return old
            result = extract(project, config, chapter, text, meta)
            if not isinstance(result, dict) or "error" in result or result.get("chapter") != chapter:
                raise ValueError("抽取失败或结果无效")
            if not target.exists() or _read(target) != result:
                raise ValueError("快照写入后复核失败")
            return {"input": key, "output": content_sha256(read_manuscript(target))}

        manifest = {"chapter": chapter, "content_sha256": source}
        failed = []
        with ThreadPoolExecutor(max_workers=3) as executor:
            tasks = {channel[0]: executor.submit(sync_one, channel) for channel in channels}
            for name, task in tasks.items():
                try:
                    manifest[name] = task.result()
                except Exception as exc:
                    failed.append(name)
                    log(f"[Coordinator] 第{chapter}章 {name} 待补抽：{type(exc).__name__}")
        if read_manuscript(final) != text:
            raise ValueError("抽取期间终稿已变更")
        # 先标记下游依赖，防止写入版本后进程中断或台账失败，重试时丢失失效信号。
        following = manifest_path(project, chapter + 1)
        if following.exists() and any(previous.get(c[0]) != manifest.get(c[0]) for c in channels):
            atomic_write_json(marker(project, chapter + 1), {"changed_predecessor": chapter})
        if manifest != previous:
            atomic_write_json(version, manifest)
        if failed:
            atomic_write_json(pending, {"chapter": chapter, "failed": failed, "content_sha256": source})
            return False
        foreshadowing_ledger.sync_final_ledger(project, chapter, text, int(config["total_chapters"]))
        pending.unlink()
        log(f"[Coordinator] 第{chapter}章终稿、三路状态及伏笔台账已核对")
        return True
    except Exception as exc:
        atomic_write_json(pending, {"chapter": chapter, "error": type(exc).__name__})
        log(f"[Coordinator] 第{chapter}章状态未完成，待补抽：{type(exc).__name__} {exc}")
        return False
