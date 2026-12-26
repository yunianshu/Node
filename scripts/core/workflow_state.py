#!/usr/bin/env python3
"""小说生成工作流状态与质量门。"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Dict, Iterable

from core.novel_config import load_config
from core.review_quality import (
    content_sha256, evaluate_review_quality_gate, read_manuscript, review_matches_text,
    review_min_score_for_chapter,
)
from core.ai_flavor_detector import check_text_ai_gate, load_lexicon

MIN_CHAPTER_WORDS = 5000
MAX_CHAPTER_WORDS = 12000
WARN_MIN_CHAPTER_WORDS = 4800
WARN_MAX_CHAPTER_WORDS = 15000
HARD_FAIL_MIN_CHAPTER_WORDS = 3000
MIN_EXISTING_BYTES = 1000
MIN_PARAGRAPHS = 20
MAX_DUPLICATE_PARAGRAPH_RATIO = 0.25
MAX_SIMILAR_PARAGRAPH_RATIO = 0.20
SIMILAR_PARAGRAPH_THRESHOLD = 0.88
VALID_ENDINGS = tuple('。！？.!?…」”’）】』》\"\'*`')
FORBIDDEN_PHRASES = (
    "无法生成",
    "作为AI",
    "未完待续",
    "内容省略",
    "此处省略",
)
COMPLETED_REVIEW_REQUIRED_FIELDS = {
    "overall_score": (int, float),
    "verdict": str,
    "scores": dict,
    "summary": str,
    "strengths": list,
    "weaknesses": list,
    "suggestions": list,
    "continuity_issues": list,
    "edits": list,
}
DEFAULT_QUALITY_RULES = {
    "min_chapter_words": MIN_CHAPTER_WORDS,
    "max_chapter_words": MAX_CHAPTER_WORDS,
    "warn_min_chapter_words": WARN_MIN_CHAPTER_WORDS,
    "warn_max_chapter_words": WARN_MAX_CHAPTER_WORDS,
    "hard_fail_min_chapter_words": HARD_FAIL_MIN_CHAPTER_WORDS,
    "min_paragraphs": MIN_PARAGRAPHS,
    "max_duplicate_paragraph_ratio": MAX_DUPLICATE_PARAGRAPH_RATIO,
    "max_similar_paragraph_ratio": MAX_SIMILAR_PARAGRAPH_RATIO,
    "similar_paragraph_threshold": SIMILAR_PARAGRAPH_THRESHOLD,
    "title_required": False,
    "title_prefixes": ["第"],
    "title_keywords": ["章", "节", "回"],
}
CACHE_FILE_NAME = ".workflow_status_cache.json"


def chapters_dir(base_dir: Path) -> Path:
    return base_dir / "chapters"


def draft_dir(base_dir: Path) -> Path:
    return chapters_dir(base_dir) / "draft"


def final_dir(base_dir: Path) -> Path:
    return chapters_dir(base_dir) / "final"


def outline_dir(base_dir: Path) -> Path:
    return chapters_dir(base_dir) / "outline"


def review_dir(base_dir: Path) -> Path:
    return chapters_dir(base_dir) / "review"


def outline_review_dir(base_dir: Path) -> Path:
    return chapters_dir(base_dir) / "outline_review"


def outline_review_path(base_dir: Path, chapter: int) -> Path:
    return outline_review_dir(base_dir) / f"chapter_{chapter:04d}_review.json"


def reports_dir(base_dir: Path) -> Path:
    return base_dir / "reports"


def report_path(base_dir: Path, name: str) -> Path:
    return reports_dir(base_dir) / name


def status_cache_path(base_dir: Path) -> Path:
    return report_path(base_dir, CACHE_FILE_NAME)


def outline_chapter_path(base_dir: Path, chapter: int) -> Path:
    return outline_dir(base_dir) / f"chapter_{chapter:04d}.json"


def list_outline_chapters(base_dir: Path) -> list[dict]:
    """读取单章大纲文件并按章节号排序。"""
    results: list[dict] = []
    for chapter_file in sorted(outline_dir(base_dir).glob("chapter_*.json")):
        try:
            data = json.loads(chapter_file.read_text(encoding="utf-8"))
        except Exception as exc:
            continue
        if isinstance(data, dict) and isinstance(data.get("chapter_number"), int):
            results.append(data)
    return sorted(results, key=lambda item: item.get("chapter_number", 0))


def outline_exists(base_dir: Path, chapter: int) -> bool:
    """判断指定章节的单章大纲文件是否存在且可解析。"""
    chapter_file = outline_chapter_path(base_dir, chapter)
    if not chapter_file.exists():
        return False
    try:
        data = json.loads(chapter_file.read_text(encoding="utf-8"))
    except Exception as exc:
        return False
    return isinstance(data, dict) and data.get("chapter_number") == chapter


def outline_completed_count(base_dir: Path, start: int, end: int) -> int:
    return sum(1 for chapter in range(start, end + 1) if outline_exists(base_dir, chapter))


def outlines_complete(base_dir: Path, start: int, end: int) -> bool:
    return outline_completed_count(base_dir, start, end) == max(0, end - start + 1)


def load_outline_chapter(base_dir: Path, chapter: int) -> dict:
    chapter_file = outline_chapter_path(base_dir, chapter)
    if chapter_file.exists():
        try:
            return json.loads(chapter_file.read_text(encoding="utf-8"))
        except Exception as exc:
            return {}
    return {}


def write_outline_chapters(base_dir: Path, outline: dict, skip_existing: bool = False) -> None:
    chapters = outline.get("chapters", []) if isinstance(outline, dict) else []
    target_dir = outline_dir(base_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    for item in chapters:
        chapter_number = item.get("chapter_number")
        if isinstance(chapter_number, int):
            chapter_path = outline_chapter_path(base_dir, chapter_number)
            if skip_existing and chapter_path.exists():
                continue
            atomic_write_json(chapter_path, item)


@dataclass
class ChapterStatus:
    chapter: int
    draft_exists: bool = False
    draft_words: int = 0
    draft_grade: str = "missing"
    draft_ok: bool = False
    outline_review_exists: bool = False
    outline_review_status: str = "missing"
    outline_review_score: float | None = None
    outline_review_ok: bool = False
    review_exists: bool = False
    review_status: str = "missing"
    review_score: float | None = None
    review_ok: bool = False
    final_exists: bool = False
    final_words: int = 0
    final_grade: str = "missing"
    final_ok: bool = False
    failed_reason: str = ""
    draft_issues: list[str] | None = None
    outline_review_issues: list[str] | None = None
    review_issues: list[str] | None = None
    final_issues: list[str] | None = None
    updated_at: str = ""


def now_text() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def is_valid_chapter_text(text: str) -> bool:
    return analyze_chapter_text(text)[2]


def load_quality_rules(base_dir: Path | None = None, *, config: dict | None = None) -> dict:
    rules = dict(DEFAULT_QUALITY_RULES)
    if config is None:
        if base_dir is None:
            return rules
        config = load_config(base_dir)
    quality = config.get("quality", {})
    if isinstance(quality, dict):
        rules.update({key: value for key, value in quality.items() if value is not None})
    return rules


def _non_empty_lines(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if line.strip()]


def _has_chapter_title(lines: list[str], rules: dict | None = None) -> bool:
    if not lines:
        return False
    first = lines[0]
    rules = rules or DEFAULT_QUALITY_RULES
    prefixes = tuple(str(item) for item in rules.get("title_prefixes", ["第"]))
    keywords = tuple(str(item) for item in rules.get("title_keywords", ["章", "节", "回"]))
    head = first[:40].lstrip("# 　")
    return bool(head.startswith(prefixes) and any(keyword in head for keyword in keywords))


def _duplicate_paragraph_ratio(lines: list[str]) -> float:
    paragraphs = [line for line in lines if len(line) >= 20]
    if not paragraphs:
        return 0.0
    counts: dict[str, int] = {}
    for paragraph in paragraphs:
        counts[paragraph] = counts.get(paragraph, 0) + 1
    duplicate_count = sum(count - 1 for count in counts.values() if count > 1)
    return duplicate_count / len(paragraphs)


def _char_ngrams(text: str, size: int = 2) -> set[str]:
    compact = "".join(text.split())
    if len(compact) < size:
        return set()
    return {compact[index:index + size] for index in range(len(compact) - size + 1)}


def _is_similarity_candidate(line: str) -> bool:
    if len(line) < 40:
        return False
    compact = "".join(line.split())
    return bool(compact) and len(set(compact)) / len(compact) >= 0.12


def _jaccard_similarity(left: str, right: str) -> float:
    left_grams = _char_ngrams(left)
    right_grams = _char_ngrams(right)
    if not left_grams or not right_grams:
        return 0.0
    return len(left_grams & right_grams) / len(left_grams | right_grams)


def _similar_paragraph_ratio(lines: list[str], threshold: float = SIMILAR_PARAGRAPH_THRESHOLD) -> float:
    paragraphs = [line for line in lines if _is_similarity_candidate(line)]
    if len(paragraphs) < 2:
        return 0.0
    similar_pairs = 0
    for index, paragraph in enumerate(paragraphs[:-1]):
        for other in paragraphs[index + 1:index + 4]:
            if _jaccard_similarity(paragraph, other) >= threshold:
                similar_pairs += 1
                break
    return similar_pairs / max(1, len(paragraphs) - 1)


def analyze_chapter_text(text: str, exists: bool = True, rules: dict | None = None) -> tuple[int, str, bool, list[str]]:
    if not exists:
        return 0, "missing", False, ["missing"]
    rules = rules or DEFAULT_QUALITY_RULES
    stripped = text.strip()
    length = len(stripped)
    lines = _non_empty_lines(stripped)
    issues: list[str] = []

    min_words = int(rules.get("min_chapter_words", MIN_CHAPTER_WORDS))
    max_words = int(rules.get("max_chapter_words", MAX_CHAPTER_WORDS))
    hard_fail_min = int(rules.get("hard_fail_min_chapter_words", HARD_FAIL_MIN_CHAPTER_WORDS))
    min_paragraphs = int(rules.get("min_paragraphs", MIN_PARAGRAPHS))
    duplicate_ratio = float(rules.get("max_duplicate_paragraph_ratio", MAX_DUPLICATE_PARAGRAPH_RATIO))
    similar_ratio = float(rules.get("max_similar_paragraph_ratio", MAX_SIMILAR_PARAGRAPH_RATIO))
    similar_threshold = float(rules.get("similar_paragraph_threshold", SIMILAR_PARAGRAPH_THRESHOLD))

    if length < min_words:
        issues.append("length_too_short")
    elif length > max_words:
        issues.append("length_too_long")

    notes: list[str] = []
    if bool(rules.get("title_required", False)) and not _has_chapter_title(lines, rules):
        notes.append("missing_title")
    if len(lines) < min_paragraphs:
        notes.append("paragraphs_too_few")
    if stripped and not stripped.endswith(VALID_ENDINGS):
        issues.append("ending_maybe_truncated")
    for phrase in FORBIDDEN_PHRASES:
        if phrase in stripped:
            issues.append("forbidden_text")
            break
    if _duplicate_paragraph_ratio(lines) > duplicate_ratio:
        issues.append("duplicate_paragraphs")
    if _similar_paragraph_ratio(lines, similar_threshold) > similar_ratio:
        issues.append("similar_paragraphs")

    if not issues:
        return length, "ok", True, notes
    if length < hard_fail_min or any(
        issue in issues
        for issue in ("ending_maybe_truncated", "forbidden_text", "duplicate_paragraphs", "similar_paragraphs")
    ):
        return length, "hard_fail", False, issues
    return length, "warn", False, issues + notes


def read_text_length(path: Path) -> tuple[bool, int, bool]:
    if not path.exists():
        return False, 0, False
    try:
        text = read_manuscript(path)
    except Exception as exc:
        return True, 0, False
    length, _, ok, _ = analyze_chapter_text(text)
    return True, length, ok


def grade_chapter_words(length: int, exists: bool = True, rules: dict | None = None) -> str:
    rules = rules or DEFAULT_QUALITY_RULES
    if not exists:
        return "missing"
    if int(rules.get("min_chapter_words", MIN_CHAPTER_WORDS)) <= length <= int(rules.get("max_chapter_words", MAX_CHAPTER_WORDS)):
        return "ok"
    if length < int(rules.get("hard_fail_min_chapter_words", HARD_FAIL_MIN_CHAPTER_WORDS)):
        return "hard_fail"
    if int(rules.get("warn_min_chapter_words", WARN_MIN_CHAPTER_WORDS)) <= length <= int(rules.get("warn_max_chapter_words", WARN_MAX_CHAPTER_WORDS)):
        return "warn"
    return "hard_fail"


def load_text_quality(path: Path, rules: dict | None = None) -> tuple[bool, int, str, bool, list[str]]:
    _, structure = _scan_text(path, rules or DEFAULT_QUALITY_RULES)
    return structure[1] != "missing", *structure


def load_review_status(path: Path, min_score: float = 8.5) -> tuple[bool, str, float | None, bool]:
    if not path.exists():
        return False, "missing", None, False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        return True, "invalid_json", None, False

    return _review_status(data, min_score)


def _review_status(data: dict, min_score: float) -> tuple[bool, str, float | None, bool]:
    if not isinstance(data, dict):
        return True, "invalid_object", None, False
    status = data.get("status", "")
    score = data.get("overall_score")
    score_value = score if isinstance(score, (int, float)) else None
    verdict = data.get("verdict", "")
    schema_errors = validate_review_schema(data)
    if schema_errors:
        return True, "schema_" + schema_errors[0], score_value, False
    quality_gate = data.get("quality_gate")
    quality_gate_ok = isinstance(quality_gate, dict) and quality_gate.get("passed") is True
    if not quality_gate_ok:
        return True, "quality_gate_failed", score_value, False
    if status == "completed" and score_value is not None and score_value < min_score:
        return True, "score_below_threshold", score_value, False
    ok = (
        status == "completed"
        and verdict == "通过"
        and score_value is not None
        and score_value >= min_score
    )
    return True, status or "unknown", score_value, ok


def load_outline_review_status(
    path: Path,
    min_score: float = 8.5,
    require_quality_gate: bool = False,
    expected_chapter: int | None = None,
) -> tuple[bool, str, float | None, bool]:
    if not path.exists():
        return False, "missing", None, False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        return True, "invalid_json", None, False

    if not isinstance(data, dict):
        return True, "invalid_object", None, False
    status = data.get("status", "")
    score = data.get("overall_score")
    score_value = score if isinstance(score, (int, float)) else None
    verdict = data.get("verdict", "")
    quality_gate_ok = True
    if require_quality_gate:
        quality_gate = data.get("quality_gate")
        quality_gate_ok = (
            isinstance(quality_gate, dict)
            and quality_gate.get("passed") is True
            and data.get("design_gate_passed") is True
        )
    ok = (
        status == "completed"
        and verdict == "通过"
        and (expected_chapter is None or data.get("chapter_number") == expected_chapter)
        and data.get("design_gate_passed") is not False
        and type(score_value) in (float, int)
        and min_score <= score_value <= 10
        and quality_gate_ok
    )
    return True, status or "unknown", score_value, ok


def _is_older_than(path: Path, reference: Path, tolerance_seconds: float = 0.5) -> bool:
    if not path.exists() or not reference.exists():
        return False
    try:
        return path.stat().st_mtime + tolerance_seconds < reference.stat().st_mtime
    except OSError:
        return False


def validate_review_schema(data: dict) -> list[str]:
    if not isinstance(data, dict):
        return ["invalid_object"]
    if not isinstance(data.get("status"), str) or not data.get("status"):
        return ["missing_status"]
    if data.get("status") != "completed":
        return []
    errors: list[str] = []
    for field, expected_type in COMPLETED_REVIEW_REQUIRED_FIELDS.items():
        value = data.get(field)
        if value is None:
            errors.append(f"missing_{field}")
        elif not isinstance(value, expected_type):
            errors.append(f"invalid_{field}")
    import math
    score = data.get("overall_score")
    if type(score) not in (int, float) or not math.isfinite(score) or not 0 <= score <= 10:
        errors.append("invalid_score")
    if data.get("verdict") not in ("通过", "需修改", "需重写"):
        errors.append("invalid_verdict")
    if not isinstance(data.get("summary"), str) or not data["summary"].strip():
        errors.append("missing_summary")
    if data.get("review_contract_errors"):
        errors.append("contract_errors")
    return errors


def manuscript_review_issues(
    data: dict, text: str, chapter: int, config: dict, project: Path,
    *, structure: tuple[int, str, bool, list[str]] | None = None,
) -> list[str]:
    """按当前门槛、原文和本地规则复核已保存的报告，不信任历史通过标记。"""
    _, status, _, ok = _review_status(data, review_min_score_for_chapter(config, chapter))
    if not ok:
        return [status]
    if data.get("chapter_number") != chapter or not review_matches_text(data, text):
        return ["stale_review"]
    gate = evaluate_review_quality_gate(data, data.get("local_analysis"), config, chapter=chapter)
    if not gate["passed"]:
        return gate["reasons"]
    if structure is None:
        structure = analyze_chapter_text(text, rules=load_quality_rules(config=config))
    if not structure[2]:
        return structure[3]
    ai_gate = check_text_ai_gate(text, project=project)
    return [] if ai_gate["passed"] else (ai_gate["reasons"] or ["ai_gate_failed"])


def _scan_text(path: Path, rules: dict) -> tuple[str | None, tuple[int, str, bool, list[str]]]:
    try:
        text = read_manuscript(path)
    except FileNotFoundError:
        return None, (0, "missing", False, ["missing"])
    except (OSError, UnicodeError):
        return None, (0, "hard_fail", False, ["read_error"])
    return text, analyze_chapter_text(text, rules=rules)


def scan_one_chapter(base_dir: Path, chapter: int, rules: dict | None = None,
                     *, config: dict | None = None) -> ChapterStatus:
    if config is None:
        config = load_config(base_dir)
    rules = rules or load_quality_rules(config=config)
    draft_file = draft_dir(base_dir) / f"chapter_{chapter:04d}.txt"
    final_file = final_dir(base_dir) / f"chapter_{chapter:04d}.txt"
    review_file = review_dir(base_dir) / f"chapter_{chapter:04d}_review.json"
    outline_file = outline_chapter_path(base_dir, chapter)
    outline_review_file = outline_review_path(base_dir, chapter)
    outline_min_score = float(config.get("outline_reviewer", {}).get("min_score", 8.5))
    draft, draft_structure = _scan_text(draft_file, rules)
    final, final_structure = _scan_text(final_file, rules)
    draft_words, draft_grade, draft_ok, draft_issues = draft_structure
    final_words, final_grade, final_length_ok, final_issues = final_structure
    draft_exists = draft_grade != "missing"
    final_exists = final_grade != "missing"
    try:
        data = json.loads(review_file.read_text(encoding="utf-8"))
    except FileNotFoundError:
        review_exists, review_status, review_score, review_ok = False, "missing", None, False
    except (OSError, ValueError):
        review_exists, review_status, review_score, review_ok = True, "invalid_json", None, False
    else:
        review_exists, review_status, review_score, review_ok = _review_status(
            data, review_min_score_for_chapter(config, chapter)
        )
    gate_cfg = config.get("outline_quality_gate", {})
    require_outline_quality_gate = bool(
        isinstance(gate_cfg, dict) and gate_cfg.get("enabled", False)
    )
    outline_review_exists, outline_review_status, outline_review_score, outline_review_ok = load_outline_review_status(
        outline_review_file,
        outline_min_score,
        require_quality_gate=require_outline_quality_gate, expected_chapter=chapter,
    )
    if review_ok:
        manuscript = draft if draft_exists else final
        review_issues = manuscript_review_issues(
            data, manuscript, chapter, config, base_dir,
            structure=draft_structure if draft_exists else final_structure,
        ) if manuscript is not None else ["stale_review"]
        if review_issues:
            review_status = review_issues[0]
            review_ok = False
    else:
        review_issues = [review_status]
    if outline_review_ok and (not outline_exists(base_dir, chapter) or _is_older_than(outline_review_file, outline_file)):
        outline_review_status = "stale_outline_review"
        outline_review_ok = False

    final_matches_draft = (not draft_exists) or final == draft
    final_ok = final_exists and final_length_ok and review_ok and final_matches_draft

    failed_reason = ""
    if draft_exists and not draft_ok:
        failed_reason = "draft_" + ",".join(draft_issues)
    if review_exists and not review_ok:
        failed_reason = review_status
    outline_review_issues = [] if outline_review_ok else [outline_review_status]
    if final_exists and not final_length_ok:
        failed_reason = "final_" + ",".join(final_issues)
    if final_exists and draft_exists and not final_matches_draft:
        failed_reason = "final_stale_or_modified"

    return ChapterStatus(
        chapter=chapter,
        draft_exists=draft_exists,
        draft_words=draft_words,
        draft_grade=draft_grade,
        draft_ok=draft_ok,
        outline_review_exists=outline_review_exists,
        outline_review_status=outline_review_status,
        outline_review_score=outline_review_score,
        outline_review_ok=outline_review_ok,
        review_exists=review_exists,
        review_status=review_status,
        review_score=review_score,
        review_ok=review_ok,
        final_exists=final_exists,
        final_words=final_words,
        final_grade=final_grade,
        final_ok=final_ok,
        failed_reason=failed_reason,
        draft_issues=draft_issues,
        outline_review_issues=outline_review_issues,
        review_issues=review_issues,
        final_issues=final_issues if final_exists else ["missing"],
        updated_at=now_text(),
    )


def _chapter_inputs(base_dir: Path, start: int, end: int) -> dict[int, dict]:
    """一次枚举已有产物，避免对后面尚未开写的每章反复查询五个路径。"""
    result: dict[int, dict] = {}
    for directory, suffix in (
        (draft_dir(base_dir), ".txt"), (final_dir(base_dir), ".txt"),
        (review_dir(base_dir), "_review.json"), (outline_dir(base_dir), ".json"),
        (outline_review_dir(base_dir), "_review.json"),
    ):
        if not directory.is_dir():
            continue
        with os.scandir(directory) as entries:
            for entry in entries:
                if not entry.name.startswith("chapter_") or not entry.name.endswith(suffix):
                    continue
                number = entry.name[len("chapter_"):-len(suffix)]
                if (not number.isdecimal() or not start <= int(number) <= end
                        or number != f"{int(number):04d}"):
                    continue
                try:
                    stat = entry.stat()
                except FileNotFoundError:
                    continue
                result.setdefault(int(number), {})[directory.name] = [
                    stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size, stat.st_ino,
                ]
    return result


def _status_from_dict(data: dict) -> ChapterStatus:
    valid = set(ChapterStatus.__dataclass_fields__.keys())
    return ChapterStatus(**{key: value for key, value in data.items() if key in valid})


def scan_chapter_status(base_dir: Path, start: int, end: int, use_cache: bool = False) -> Dict[int, ChapterStatus]:
    config = load_config(base_dir)
    rules = load_quality_rules(config=config)
    if not use_cache:
        return {chapter: scan_one_chapter(base_dir, chapter, rules, config=config) for chapter in range(start, end + 1)}

    cache_file = status_cache_path(base_dir)
    # 不把原始配置（可能含密钥）写入缓存；版本号用于淘汰旧判定逻辑。
    policy = content_sha256(json.dumps([2, config, load_lexicon(base_dir)], sort_keys=True))
    try:
        cache = json.loads(cache_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cache = {}
    if not isinstance(cache, dict) or cache.get("policy") != policy or not isinstance(cache.get("chapters"), dict):
        cache = {"policy": policy, "chapters": {}}
    chapters = cache.setdefault("chapters", {})
    statuses: dict[int, ChapterStatus] = {}
    files = _chapter_inputs(base_dir, start, end)
    changed = False
    for chapter in range(start, end + 1):
        key = f"{chapter:04d}"
        inputs = files.get(chapter)
        if not inputs:
            statuses[chapter] = ChapterStatus(
                chapter, draft_issues=["missing"], final_issues=["missing"],
                review_issues=["missing"], outline_review_issues=["missing"], updated_at=now_text(),
            )
            if key in chapters:
                del chapters[key]
                changed = True
            continue
        cached = chapters.get(key)
        if (isinstance(cached, dict) and cached.get("inputs") == inputs
                and isinstance(cached.get("status"), dict) and cached["status"].get("chapter") == chapter):
            statuses[chapter] = _status_from_dict(cached["status"])
            continue
        status = scan_one_chapter(base_dir, chapter, rules, config=config)
        statuses[chapter] = status
        chapters[key] = {"inputs": inputs, "status": asdict(status)}
        changed = True
    if changed:
        atomic_write_json(cache_file, cache)
    return statuses


def highest_contiguous(statuses: Dict[int, ChapterStatus], start: int, attr: str) -> int:
    last = start - 1
    for chapter in range(start, max(statuses) + 1 if statuses else start):
        status = statuses.get(chapter)
        if not status or not getattr(status, attr):
            break
        last = chapter
    return last


def atomic_write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(
        f"{path.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex}.tmp"
    )
    lock = path.with_name(f"{path.name}.write.lock")
    lock_fd = None
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        while lock_fd is None:
            try:
                lock_fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                try:
                    if time.time() - lock.stat().st_mtime > 30:
                        lock.unlink(missing_ok=True)
                        continue
                except FileNotFoundError:
                    continue
                time.sleep(0.02)
        os.replace(tmp, path)
    finally:
        if lock_fd is not None:
            os.close(lock_fd)
            lock.unlink(missing_ok=True)
        tmp.unlink(missing_ok=True)


def write_status_file(base_dir: Path, statuses: Iterable[ChapterStatus]) -> None:
    data = {f"{s.chapter:04d}": asdict(s) for s in statuses}
    atomic_write_json(report_path(base_dir, "chapter_status.json"), data)


def _percentile(sorted_scores: list[float], q: float) -> float:
    """对已排序的分数列表计算分位数 q（0-1），使用线性插值法。"""
    if not sorted_scores:
        return 0.0
    if len(sorted_scores) == 1:
        return float(sorted_scores[0])
    pos = q * (len(sorted_scores) - 1)
    lower = int(pos)
    upper = min(lower + 1, len(sorted_scores) - 1)
    frac = pos - lower
    return float(sorted_scores[lower] * (1 - frac) + sorted_scores[upper] * frac)


def aggregate_review_scores(scores: Iterable[float], min_score: float = 8.5) -> dict:
    """对一组单章评分做分位数口径聚合。

    单章评分常被 prompt 软封顶在 8.5 附近，算术平均会被少数低分章节拖低，
    进而锚定整本终审。这里返回中位数与分位数，让高质量章节的占比得以体现。

    Args:
        scores: 单章 overall_score 列表（已过滤掉 None）。
        min_score: 通过门槛，用于计算 pass_rate。默认 8.5，与质量门一致。

    Returns:
        含 count/average/median/p75/p25/pass_rate/min/max 的 dict。
        空输入返回全 0 的安全结构，调用方无需特判。
    """
    valid = [float(s) for s in scores if isinstance(s, (int, float))]
    if not valid:
        return {
            "count": 0,
            "average": 0.0,
            "median": 0.0,
            "p75": 0.0,
            "p25": 0.0,
            "pass_rate": 0.0,
            "min": 0.0,
            "max": 0.0,
        }
    ordered = sorted(valid)
    count = len(ordered)
    return {
        "count": count,
        "average": round(sum(ordered) / count, 4),
        "median": round(_percentile(ordered, 0.5), 4),
        "p75": round(_percentile(ordered, 0.75), 4),
        "p25": round(_percentile(ordered, 0.25), 4),
        "pass_rate": round(sum(1 for s in ordered if s >= min_score) / count, 4),
        "min": float(ordered[0]),
        "max": float(ordered[-1]),
    }
