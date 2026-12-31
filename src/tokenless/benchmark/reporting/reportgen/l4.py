# Copyright 2026 Alibaba Cloud
# Licensed under the Apache License, Version 2.0.
"""L4 实例账本与官方评分；缺失任务、未知计量和未认证结果分别处理。"""

import hashlib
import json
import re
from datetime import datetime
from pathlib import Path

from .model import ReportError, Row, count, digest, json_input_bytes, number, read_json


def valid_end_time(value: object) -> bool:
    # Keep in sync with analyze_solve_rate.py. Check the hour and offset
    # before fromisoformat normalizes 24:00 (Python 3.14+) or offset minutes.
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt ](?:[01][0-9]|2[0-3]):[0-9]{2}:[0-9]{2}"
        r"(?:\.[0-9]+)?(?:[Zz]|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])?",
        value,
    ):
        return False
    try:
        # Only the calendar and clock need parsing. This also works before
        # Python 3.11, which rejects Z and some fractional precisions.
        datetime.fromisoformat(value[:19])
    except ValueError:
        return False
    return True


def selected_ids(arm):
    for path in (arm / "selection.json", arm / "run" / "run_metadata.json"):
        if path.is_file():
            doc = read_json(path)
            ids = doc.get("instance_ids")
            if (
                not isinstance(ids, list)
                or not ids
                or not all(isinstance(i, str) and i for i in ids)
                or len(set(ids)) != len(ids)
            ):
                raise ReportError("L4 选定任务集缺失、重复或格式错误")
            return set(ids), (
                doc.get("attempt_complete") is True
                if path.name == "selection.json"
                else valid_end_time(doc.get("ended_at"))
            )
    return None, False


def read_predictions(path):
    if not path.is_file():
        return set(), None
    try:
        # .eval-complete 绑定评分器收到的原始预测文件，独立于采集窗口的去重规则。
        raw = path.read_bytes()
        doc = json.loads(raw)
    except (OSError, ValueError) as error:
        raise ReportError("L4 predictions 无法读取或解析") from error
    if not isinstance(doc, (dict, list)):
        raise ReportError("L4 predictions 必须是对象或数组")
    # 这里只核对提交身份，空补丁的判定交给官方评分。
    submitted = set()
    for key, record in doc.items() if isinstance(doc, dict) else enumerate(doc):
        if not isinstance(record, dict):
            raise ReportError("L4 predictions 记录必须是对象")
        nested = record.get("instance_id")
        if isinstance(doc, dict):
            iid = nested if isinstance(nested, str) and nested else key
        else:
            iid = nested
        if not isinstance(iid, str) or not iid.strip():
            raise ReportError("L4 predictions 任务 ID 缺失或格式错误")
        if iid in submitted:
            raise ReportError(f"L4 predictions 任务 ID 重复或冲突: {iid}")
        submitted.add(iid)
    return submitted, hashlib.sha256(raw).hexdigest()


def _validated_id_list(report, key):
    values = report.get(key)
    if values is None:
        return []
    if (
        not isinstance(values, list)
        or not all(isinstance(iid, str) and iid for iid in values)
        or len(set(values)) != len(values)
    ):
        raise ReportError(f"L4 评分报告 {key} 格式错误")
    return values


def _verified_score_with_note(root, repeat, arm, selected, submitted, predictions_hash):
    evaluation = root / "eval" / f"repeat-{repeat}-arm-{arm.name.split('-', 1)[1]}"
    marker = evaluation / ".eval-complete"
    if not marker.is_file() or predictions_hash is None:
        return None, None
    completed = marker.read_text(encoding="utf-8").split()
    if (
        len(completed) != 2
        or not re.fullmatch(r"[A-Za-z0-9_-]+", completed[1])
        or completed[0] != predictions_hash
    ):
        return None, None
    matches = list((evaluation / "evaluate").glob(f"*.{completed[1]}.json"))
    if len(matches) != 1:
        raise ReportError("L4 完成标记没有唯一对应的评分报告")
    report = read_json(matches[0])
    if selected is None:
        raise ReportError("L4 选定任务集缺失")
    resolved = report.get("resolved_ids")
    if (
        not isinstance(resolved, list)
        or not all(isinstance(iid, str) and iid for iid in resolved)
        or len(set(resolved)) != len(resolved)
        or not set(resolved) <= selected
    ):
        raise ReportError("L4 评分任务与选定任务集不一致")
    if not set(resolved) <= submitted:
        if not submitted <= selected:
            raise ReportError("L4 predictions 包含选定任务集之外的任务")
        raise ReportError("L4 评分将未提交预测的任务标记为已解决")
    unresolved_ids = _validated_id_list(report, "unresolved_ids")
    unresolved_set = set(unresolved_ids)
    if not unresolved_set <= selected:
        raise ReportError("L4 评分报告 unresolved_ids 与选定任务集不一致")
    empty_patch_ids = _validated_id_list(report, "empty_patch_ids")
    empty_patch_set = set(empty_patch_ids)
    if not empty_patch_set <= selected:
        raise ReportError("L4 评分报告 empty_patch_ids 与选定任务集不一致")
    error_ids = _validated_id_list(report, "error_ids")
    error_set = set(error_ids)
    if not error_set <= selected:
        raise ReportError("L4 评分报告 error_ids 与选定任务集不一致")
    resolved_set = set(resolved)
    if error_set & resolved_set:
        raise ReportError("L4 评分报告 resolved_ids 与 error_ids 冲突")
    if resolved_set & unresolved_set:
        raise ReportError("L4 评分报告 resolved_ids 与 unresolved_ids 冲突")
    if resolved_set & empty_patch_set:
        raise ReportError("L4 评分报告 resolved_ids 与 empty_patch_ids 冲突")
    if unresolved_set & empty_patch_set:
        raise ReportError("L4 评分报告 unresolved_ids 与 empty_patch_ids 冲突")
    submitted_selected = submitted & selected
    if error_set & submitted_selected:
        return None, None
    verdicted = resolved_set | unresolved_set | empty_patch_set
    missing_verdict_ids = sorted(submitted_selected - verdicted)
    if missing_verdict_ids:
        return None, f"已提交补丁缺少评分判定：{', '.join(missing_verdict_ids)}"
    return sorted(resolved), None


_LAST_UNSCORED_DETAIL: str | None = None


def verified_score(root, repeat, arm, selected, submitted, predictions_hash):
    global _LAST_UNSCORED_DETAIL
    resolved, detail = _verified_score_with_note(
        root, repeat, arm, selected, submitted, predictions_hash
    )
    _LAST_UNSCORED_DETAIL = detail
    return resolved


def usage(arm, selected=None):
    path = arm / "report.json"
    if not path.is_file():
        return None, None, "未记录模型计量"
    report = read_json(path)
    instances = report.get("instances")
    if (
        not isinstance(instances, dict)
        or not instances
        or selected is None
        or not selected <= set(instances)
    ):
        return None, None, "选定任务的实例计量缺失"
    disagreeing = set()
    if "totals" in report:
        report_totals = report["totals"]
        if not isinstance(report_totals, dict):
            return None, None, "计量字段缺失或非法，不作为零费用"
        if "instances_with_disagreeing_aggregate" in report_totals:
            disputed = report_totals["instances_with_disagreeing_aggregate"]
            if not isinstance(disputed, list) or not all(
                isinstance(iid, str) and iid for iid in disputed
            ):
                return None, None, "计量字段缺失或非法，不作为零费用"
            disagreeing = set(disputed)
    totals = {
        "input_tokens": 0,
        "cache_read_tokens": 0,
        "output_tokens": 0,
        "requests": 0,
    }
    for iid in sorted(selected):
        instance = instances[iid]
        if not isinstance(instance, dict):
            return None, None, "计量字段缺失或非法，不作为零费用"
        aggregate_agrees = instance.get("aggregate_agrees")
        if aggregate_agrees is not None and not isinstance(aggregate_agrees, bool):
            return None, None, "aggregate_agrees 字段非法，计量不可用"
        if aggregate_agrees is False or iid in disagreeing:
            return None, None, "逐回合计量与总量不一致"
        for field in totals:
            value = count(instance.get(field))
            if value is None:
                return None, None, "计量字段缺失或非法，不作为零费用"
            totals[field] += value
    return (
        totals["input_tokens"] + totals["cache_read_tokens"],
        totals["requests"],
        "实例计量可读；不认证完整费用"
        + (
            f"；未选中任务计量已排除：{len(set(instances) - selected)}"
            if set(instances) - selected
            else ""
        ),
    )


def input_window_hash(arm, locator=None, *, predictions_hash):
    # A later read could label the verified score with a replacement patch.
    # None records that predictions were absent when we checked the score.
    fingerprints = {"run/preds.json": predictions_hash}
    for relative in (
        "selection.json",
        "run/run_metadata.json",
        "report.json",
        "tool-results.json",
    ):
        path = arm / relative
        fingerprints[relative] = (
            hashlib.sha256(json_input_bytes(path)).hexdigest() if path.is_file() else None
        )
    if not any(fingerprints.values()):
        prefix = f"L4 {locator}" if locator is not None else "L4 arm 目录"
        raise ReportError(f"{prefix}没有已识别的采集证据")
    return digest(json.dumps(fingerprints, sort_keys=True))


def _duration_timestamp(value: str) -> datetime:
    if isinstance(value, str) and value.endswith("z"):
        value = value[:-1] + "Z"
    instant = datetime.fromisoformat(value)
    # fromisoformat checks the total offset but carries +00:60 into +01:00.
    # Check the original minute and second fields before subtracting instants.
    if instant.tzinfo is not None and not re.search(
        r"(?:Z|[+-][0-9]{2}(?::?[0-5][0-9]){0,2}(?:[.,][0-9]+)?)\Z", value
    ):
        raise ValueError("invalid UTC offset")
    return instant


def load(path, input_index=1):
    path = Path(path)
    roots = (
        [path]
        if (path / "out").is_dir()
        else sorted(
            child for child in path.iterdir() if child.is_dir() and (child / "out").is_dir()
        )
    )
    if not roots:
        raise ReportError("L4 输入没有 out/repeat-N/arm-X 运行目录")
    rows = []
    for root_index, root in enumerate(roots, 1):
        for repeat_index, repeat_path in enumerate(sorted((root / "out").glob("repeat-*")), 1):
            if not repeat_path.is_dir():
                continue
            repeat = repeat_path.name.split("-", 1)[1]
            for arm in sorted(repeat_path.glob("arm-*")):
                if not arm.is_dir():
                    continue
                letter = arm.name.split("-", 1)[1]
                if letter not in tuple("abcdef"):
                    raise ReportError("L4 arm 标识不在已知配置集合中")
                side = "baseline" if letter == "a" else "tokenless" if letter == "b" else "headroom"
                selected, finished = selected_ids(arm)
                preds = arm / "run" / "preds.json"
                submitted_ids, predictions_hash = read_predictions(preds)
                global _LAST_UNSCORED_DETAIL
                _LAST_UNSCORED_DETAIL = None
                resolved_ids = verified_score(
                    root, repeat, arm, selected, submitted_ids, predictions_hash
                )
                unscored_detail = _LAST_UNSCORED_DETAIL
                resolved = len(resolved_ids) if resolved_ids is not None else None
                submitted = len(submitted_ids) if predictions_hash is not None or finished else None
                no_predictions = finished and submitted == 0
                if resolved is None and no_predictions and selected is not None:
                    resolved = 0
                    resolved_ids = []
                prompt, requests, meter_note = usage(arm, selected)
                metadata_path = arm / "run" / "run_metadata.json"
                meta = read_json(metadata_path) if metadata_path.is_file() else {}
                duration = None
                if meta.get("started_at") and meta.get("ended_at"):
                    try:
                        duration = (
                            _duration_timestamp(meta["ended_at"])
                            - _duration_timestamp(meta["started_at"])
                        ).total_seconds()
                    except (ValueError, TypeError) as error:
                        raise ReportError("L4 时间记录不可解析") from error
                    if duration < 0:
                        duration = None
                capture_path = arm / "tool-results.json"
                capture = read_json(capture_path) if capture_path.is_file() else {}
                run_id = meta.get("run_id")
                if run_id is None:
                    run_id = meta.get("id")
                if run_id is not None and (not isinstance(run_id, str) or not run_id):
                    raise ReportError("L4 run_id/id 必须是非空字符串")
                identified = run_id is not None

                # 元数据是可变累计窗口；摘要只能定位输入，不能冒充生产端记录的运行身份。
                repeat_label = (
                    f"repeat-{repeat}"
                    if re.fullmatch(r"[0-9]+", repeat)
                    else f"重复目录 {repeat_index}"
                )
                locator = f"输入 {input_index}/运行根 {root_index}/{repeat_label}/arm-{letter} "
                window_hash = input_window_hash(arm, locator, predictions_hash=predictions_hash)
                identity = run_id if identified else "input-window:" + window_hash
                row = Row(
                    "l4",
                    side,
                    f"arm-{letter}",
                    digest(identity)[:12] + f"/repeat-{repeat}",
                    "agent-task",
                    None,
                    None,
                    dataset="end-to-end",
                    disposition="not_certified",
                    recovery="unobserved",
                    mechanism="hook"
                    if side == "tokenless"
                    else "context-engine"
                    if side == "headroom"
                    else "baseline",
                )
                row.source_run = digest(run_id) if identified else window_hash
                row.input_hash = window_hash
                if resolved_ids is not None:
                    row.resolved_set_hash = digest(json.dumps(resolved_ids))
                row.task = {
                    "selected": len(selected) if selected is not None else None,
                    "resolved": resolved,
                    "submitted": submitted,
                    "status": "completed_no_predictions"
                    if no_predictions
                    else "scored"
                    if resolved is not None
                    else "unscored",
                    "prompt_tokens": prompt,
                    "requests": requests,
                    "duration_s": number(duration),
                    "changed_results": count(capture.get("changed_results")),
                    "unpaired_tool_results": count(capture.get("unpaired_tool_results")),
                }
                row.notes = [
                    meter_note,
                    "官方评分只证明补丁任务结果；不证明压缩已生效或语义保持率",
                ]
                if not identified:
                    row.notes.append("运行标识未记录；仅作本次输入定位，不能跨采集关联")
                    row.notes.append(
                        "输入标识由采集证据的字节摘要派生（忽略开头的单个 UTF-8 BOM），仅用于定位输入窗口"
                    )
                if count(meta.get("run_count")) is not None and meta["run_count"] > 1:
                    row.notes.append("该输入目录合并了多次运行；本行是累计窗口，不是单次运行")
                if row.task["status"] == "unscored":
                    row.notes.append("选定任务保留在分母清单中；未完成评分不发布解决率")
                    if unscored_detail is not None:
                        row.notes.append(unscored_detail)
                rows.append(row)
    return rows
