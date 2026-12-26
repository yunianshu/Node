"""在独立项目完成返修。先备份并写恢复日志，逐文件原子替换，终稿最后发布。"""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import shutil
import uuid

from core.novel_config import ensure_project_structure
from core.workflow_state import atomic_write_json


def pending_path(project: Path, chapter: int) -> Path:
    return project / "reports/pending_revisions" / f"chapter_{chapter:04d}.json"


def _files(chapter: int, *, full: bool = True) -> list[Path]:
    name = f"chapter_{chapter:04d}"
    paths = [Path(f"chapters/outline/{name}.json"), Path(f"chapters/outline_review/{name}_review.json")]
    if full:
        paths.extend([
            Path(f"chapters/draft/{name}.txt"), Path(f"chapters/review/{name}_review.json"),
            Path(f"chapters/draft/{name}_best.txt"), Path(f"chapters/draft/{name}_best.json"),
            *(Path(f"chapters/{kind}_states/{name}.json") for kind in ("character", "arc", "relationship")),
            Path(f"reports/state_versions/{name}.json"), Path(f"reports/state_pending/{name}.json"),
            Path("reports/foreshadowing_ledger.json"), pending_path(Path(), chapter),
            Path(f"reports/state_pending/chapter_{chapter+1:04d}.json"),
            Path(f"chapters/final/{name}.txt"),
        ])
    return paths


def _digest(path: Path):
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None


def baseline(project: Path, chapter: int) -> dict:
    # 前一章提交时会更新共享台账和待补抽标志，它们只在正文候选生成期间锁定版本。
    return {p.as_posix(): _digest(project / p) for p in _files(chapter) if p.parts[0] == "chapters"}


def load_pending(project: Path, chapter: int) -> dict | None:
    path = pending_path(project, chapter)
    if not path.exists():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    if (not isinstance(data, dict) or data.get("baseline") != baseline(project, chapter)
            or data.get("chapter") != chapter or not isinstance(data.get("outline"), dict)
            or data["outline"].get("chapter_number") != chapter or not isinstance(data.get("review"), dict)):
        raise ValueError(f"第{chapter}章候选无效或旧稿已变化，请重新审核大纲")
    return data


def _copy(src: Path, dst: Path):
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)


def prepare(project: Path, stage: Path, chapter: int, pending: dict | None):
    ensure_project_structure(stage)
    for name in ("config.json", "characters.json", "world.json", "premise.txt", "volume_outline.json",
                 "reports/foreshadowing_ledger.json", "ai_flavor_lexicon.json"):
        if (project / name).is_file():
            _copy(project / name, stage / name)
    if (project / "origin").is_dir():
        shutil.copytree(project / "origin", stage / "origin", dirs_exist_ok=True)
    for folder in ("outline", "character_states", "relationship_states", "arc_states"):
        for path in (project / "chapters" / folder).glob("chapter_*.json"):
            number = path.stem.removeprefix("chapter_")
            if number.isdecimal() and (folder == "outline" or int(number) < chapter):
                _copy(path, stage / path.relative_to(project))
    for rel in (Path(f"chapters/final/chapter_{chapter-1:04d}.txt"),
                Path(f"reports/state_versions/chapter_{chapter+1:04d}.json"),
                Path(f"reports/state_pending/chapter_{chapter+1:04d}.json")):
        if (project / rel).exists():
            _copy(project / rel, stage / rel)
    if pending:
        outline, review = _files(chapter, full=False)
        atomic_write_json(stage / outline, pending["outline"])
        atomic_write_json(stage / review, pending["review"])
    else:
        # 只有正文需要重审，候选应以现有草稿为基础。
        for rel in _files(chapter):
            if rel.parts[0] == "chapters" and rel.parts[1] in ("draft", "outline_review", "review"):
                if (project / rel).exists():
                    _copy(project / rel, stage / rel)
        # 迁移来的项目可能只保留终稿；重审也必须以它为底稿，不能另写一章。
        draft = stage / f"chapters/draft/chapter_{chapter:04d}.txt"
        final = project / f"chapters/final/chapter_{chapter:04d}.txt"
        if not draft.exists() and final.exists():
            _copy(final, draft)


def fingerprint(project, chapter):
    return {rel.as_posix(): _digest(project / rel) for rel in _files(chapter)}


@contextmanager
def _exclusive(root):
    root.mkdir(parents=True, exist_ok=True)
    with (root / "publish.lock").open("a+b") as handle:
        if os.name == "nt":
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        yield  # 进程中断也会随文件描述符关闭而释放锁。


def _replace(source, target):
    if not source.exists():
        target.unlink(missing_ok=True)
        return
    tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
    try:
        _copy(source, tmp)
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)


def _rollback(project, journal):
    data = json.loads(journal.read_text(encoding="utf-8"))
    backup = journal.parent / uuid.UUID(data["backup"]).hex
    files = _files(int(data["chapter"]), full=data["full"])
    if not backup.is_dir() or any(_digest(backup / rel) != data["before"][rel.as_posix()] for rel in files):
        raise RuntimeError("返修备份不完整，停止恢复")
    for rel in files:
        _replace(backup / rel, project / rel)
    journal.unlink()


def recover(project: Path):
    journal = project / "reports/revisions/active.json"
    if journal.exists():
        with _exclusive(journal.parent):
            if journal.exists():
                _rollback(project, journal)


def publish(project: Path, stage: Path, chapter: int, expected: dict, *, full: bool = True):
    root = project / "reports/revisions"
    journal = root / "active.json"
    with _exclusive(root):
        if journal.exists() or fingerprint(project, chapter) != expected:
            raise RuntimeError("返修期间原稿或台账发生变化，已停止替换")
        files = _files(chapter, full=full)
        backup = root / uuid.uuid4().hex
        backup.mkdir()
        for rel in files:
            if (project / rel).is_file():
                _copy(project / rel, backup / rel)
        if any(_digest(backup / rel) != expected[rel.as_posix()] for rel in files):
            raise RuntimeError("返修备份校验失败")
        info = {"chapter": chapter, "full": full, "backup": backup.name, "before": expected}
        atomic_write_json(backup / "manifest.json", info)
        atomic_write_json(journal, info)
        try:
            for rel in files:
                _replace(stage / rel, project / rel)
            if any(_digest(project / rel) != _digest(stage / rel) for rel in files):
                raise RuntimeError("返修文件落盘校验失败")
            journal.unlink()
        except BaseException:
            _rollback(project, journal)
            raise
