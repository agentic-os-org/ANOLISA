# Copyright 2026 Alibaba Cloud
# Licensed under the Apache License, Version 2.0.
"""报告内部的测量行；未知值与零值分开，输入指纹参与配对。"""

import hashlib
import json
import math
from codecs import BOM_UTF8
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path

from .terms import COMPONENT_OPERATIONS, DISPOSITIONS, OPERATIONS, RECOVERY


class ReportError(ValueError):
    """输入或输出不能满足报告可信度要求。"""


def json_input_bytes(path: Path) -> bytes:
    """读取和识别同一采集窗口时都忽略单个 UTF-8 签名，保留其余字节。"""
    return path.read_bytes().removeprefix(BOM_UTF8)


def read_json(path):
    try:
        return json.loads(json_input_bytes(Path(path)).decode("utf-8"))
    except (OSError, ValueError) as error:
        # 文件可能含身份信息，错误只报告类型，不展示内容或绝对路径。
        raise ReportError(f"输入文件不可读取：{type(error).__name__}") from error


def number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value if math.isfinite(value) else None


def count(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass
class Row:
    """仅存报告需要的事实，不复制原文、主机环境或凭据。"""

    layer: str
    side: str
    mode: str
    sample: str
    category: str
    before: int | None
    after: int | None
    input_hash: str | None = None
    output_hash: str | None = None
    dataset: str = ""
    tokenizer: str = "unknown"
    disposition: str = "unknown"
    recovery: str = "unknown"
    mechanism: str = "unknown"
    latency_ms: list[float] = field(default_factory=list)
    facts: tuple[int, int] | None = None
    output_hashes: list[str] = field(default_factory=list)
    observations: int = 1
    semantic: dict = field(default_factory=dict)
    task: dict = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    processing_condition: str = ""
    evidence_kind: str = "row"
    source_aggregate: dict = field(default_factory=dict)
    applicable: bool = True
    source_run: str = ""
    resolved_set_hash: str | None = None
    # 目录级导入状态不属于任何测量行的成绩或限制。
    unbound_score_directories: list[tuple[str, int]] = field(default_factory=list)

    @property
    def rate(self):
        if (
            self.evidence_kind != "row"
            or not self.applicable
            or count(self.before) is None
            or count(self.after) is None
            or self.before == 0
        ):
            return None
        return 1 - self.after / self.before

    @property
    def key(self):
        return (
            self.layer,
            self.dataset,
            self.side,
            self.mode,
            self.sample,
            self.category,
            self.processing_condition,
            self.evidence_kind,
            self.applicable,
            self.source_run,
            self.input_hash,
            self.tokenizer,
        )

    @property
    def independent_key(self):
        return (
            self.layer,
            self.dataset,
            self.side,
            self.mode,
            self.category,
            self.processing_condition,
            self.applicable,
            self.source_run,
            self.input_hash if self.input_hash is not None else ("sample", self.sample),
            self.tokenizer,
        )

    @property
    def pair_key(self):
        return (
            self.layer,
            self.dataset,
            self.source_run,
            self.category,
            self.input_hash,
            self.tokenizer,
        )


def operation_keys(row):
    """按报告展示顺序返回已识别的处理方式，忽略组件的诊断文本。"""
    markers = row.mechanism
    if row.layer == "l1" and row.side == "tokenless" and isinstance(markers, str):
        component, _, details = markers.partition(" [")
        tags, separator, _ = details.partition("]:")
        aliases = COMPONENT_OPERATIONS.get(component)
        if aliases and separator:
            markers = {aliases.get(tag, tag) for tag in tags.split("+")}
    if row.layer in ("l1", "l2") and not isinstance(markers, set):
        # Do not match a known operation inside an unrecognized identifier.
        if not isinstance(markers, str):
            return ()
        markers = {part.strip() for part in markers.split(" + ")}
    return tuple(key for key in OPERATIONS if key in markers)


def _canonical_keys(choices):
    """同一展示名使用词表中的首个键，例如 compressed 与 applied。"""
    first = {}
    return {key: first.setdefault(title, key) for key, title in choices.items()}


_PROCESSING_LABELS = (
    ("recovery", _canonical_keys(RECOVERY), "可恢复状态"),
    ("disposition", _canonical_keys(DISPOSITIONS), "处理结果"),
)


def _known_labels(value, keys):
    """只保留已知键及复合值中存在未知部分的事实，不复制原始标记。"""
    if not isinstance(value, str):
        return (), False
    parts = {part.strip() for part in value.split(" + ")} - {""}
    known = tuple(sorted({keys[part] for part in parts if part in keys}))
    return known, bool(known and parts - keys.keys())


def _merge_processing(existing, row):
    def merge(attribute, first, later, title, partial=False):
        if first and later and first != later:
            raise ReportError(f"{row.layer.upper()} 同一测量的{title}不一致")
        if first or later:
            labels = first or later
            if partial:
                labels += ("unknown",)
            setattr(existing, attribute, " + ".join(labels))

    for attribute, keys, title in _PROCESSING_LABELS:
        first, first_partial = _known_labels(getattr(existing, attribute), keys)
        later, later_partial = _known_labels(getattr(row, attribute), keys)
        merge(attribute, first, later, title, first_partial or later_partial)
    merge("mechanism", operation_keys(existing), operation_keys(row), "处理方式")


def combine(rows):
    """同输入重复计时不增加样本数；不同输出仍显示并记录不一致。"""
    grouped = {}
    for row in rows:
        key = (*row.key, row.output_hash, row.before, row.after)
        if key not in grouped:
            grouped[key] = deepcopy(row)
        else:
            existing = grouped[key]
            if existing.facts is None:
                existing.facts = row.facts
            elif row.facts is not None and existing.facts != row.facts:
                raise ReportError(
                    f"{row.layer.upper()} 同一测量的重要信息检查计数不一致："
                    f"{existing.facts[0]}/{existing.facts[1]} 与 {row.facts[0]}/{row.facts[1]}"
                )
            if row.layer in ("l1", "l2") and row.evidence_kind == "row":
                _merge_processing(existing, row)
            existing.latency_ms.extend(row.latency_ms)
            existing.observations += row.observations
            existing.notes = list(dict.fromkeys([*existing.notes, *row.notes]))
            existing.unbound_score_directories = list(
                dict.fromkeys([*existing.unbound_score_directories, *row.unbound_score_directories])
            )
            if row.layer == "l4":
                first, later = existing.task.get("resolved"), row.task.get("resolved")
                conflicting_ids = (
                    existing.resolved_set_hash is not None
                    and row.resolved_set_hash is not None
                    and existing.resolved_set_hash != row.resolved_set_hash
                )
                if first is not None and later is not None and (first != later or conflicting_ids):
                    raise ReportError("L4 同一输入窗口的评分证据不一致")
                if later is not None and (first is None or row.task.get("status") == "scored"):
                    existing.task = deepcopy(row.task)
                    existing.resolved_set_hash = row.resolved_set_hash
                if existing.task.get("status") != "unscored":
                    existing.notes = [
                        note
                        for note in existing.notes
                        if note != "选定任务保留在分母清单中；未完成评分不发布解决率"
                    ]
    windows = {}
    for row in grouped.values():
        if row.layer == "l4":
            windows.setdefault((row.source_run, row.side, row.mode, row.sample), set()).add(
                row.input_hash
            )
    for row in grouped.values():
        if row.layer == "l4":
            if row.observations > 1:
                row.notes.append("同一采集窗口被多次导入；任务与计量仅计一次")
            if len(windows.get((row.source_run, row.side, row.mode, row.sample), ())) > 1:
                row.notes.append("同一运行存在不同采集窗口；任务与计量不可直接累加")
    outputs = {}
    for row in grouped.values():
        if row.input_hash is not None and row.output_hash is not None:
            outputs.setdefault(row.independent_key, set()).add(row.output_hash)
    for row in grouped.values():
        row.output_hashes = sorted(outputs.get(row.independent_key, []))
        if len(row.output_hashes) > 1:
            row.notes.append("同一输入观察到不同输出；不能声明确定性")
    return sorted(
        grouped.values(),
        key=lambda row: tuple(str(part) for part in (*row.key, row.output_hash)),
    )
