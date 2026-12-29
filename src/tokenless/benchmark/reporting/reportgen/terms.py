# Copyright 2026 Alibaba Cloud
# Licensed under the Apache License, Version 2.0.
"""全文使用直白展示名，保留原模式标识用于对应输入记录。"""

PRODUCTS = {"tokenless": "Tokenless", "headroom": "Headroom", "baseline": "未压缩对照"}
L3_NATIVE = "l3-native"
L3_OVERLAY = "l3-capability-overlay"
L3_ORIGINS = {L3_NATIVE: "原生场景", L3_OVERLAY: "能力补充场景"}
MODES = {
    "default": "默认配置",
    "direct-default": "单组件默认配置",
    "no-stash": "关闭原文恢复存储",
    "no-recovery": "不启用原文恢复",
    "recovery": "启用原文恢复",
    "diff-opt-in": "差异片段处理配置",
    "router": "含内容分类分派流程",
    "pure_stage": "基础会话处理流程",
    "arm-a": "未压缩对照",
    "arm-b": "工具输出处理组",
    "arm-c": "上下文处理默认组",
    "arm-d": "工具结果拦截组",
    "arm-e": "显式代码处理组",
    "arm-f": "显式缓存处理组",
}
CATEGORIES = {
    "json": "结构化文本",
    "schema": "工具参数说明",
    "toon": "紧凑结构化编码",
    "search": "搜索结果",
    "search-results": "搜索结果",
    "search_results": "搜索结果",
    "paths": "路径列表",
    "path-list": "路径列表",
    "tabular": "表格数据",
    "buildlog": "构建日志",
    "build-log": "构建日志",
    "html": "网页正文",
    "command": "命令执行结果",
    "grep": "文本搜索命中",
    "diff": "差异片段",
    "code": "代码与文档",
    "source_code": "程序源码",
    "text": "普通文本",
    "agent-task": "完整任务",
    "agentic": "多步工具会话",
    "logs": "日志",
    "rag": "资料检索会话",
    "plain_text": "普通文本",
    "unclassified": "尚未分类的内容",
}
DISPOSITIONS = {
    "applied": "采用处理结果",
    "compressed": "采用处理结果",
    "passthrough": "原样保留",
    "no_savings": "没有有效节省，保留原文",
    "tool_error": "工具失败，保留原文",
    "no-entry": "当前规则不适用",
    "expanded": "处理后更长",
    "recoverability_unavailable": "缺少原文恢复条件，未采用",
    "candidate-rejected": "尝试结果未采用",
    "timeout": "处理超时，保留原文",
    "not_certified": "压缩效果未认证",
}
RECOVERY = {
    "lossless": "规则声明内容完整，仍需检查",
    "retrievable": "原文可从存储找回，需要调用",
    "unrecoverable": "移除的内容无法找回",
    "inline": "留在正文",
    "offloaded-with-marker": "原文放在存储，正文留恢复标记",
    "unrecoverable-deletion": "内容删除且不能找回",
}
# component_cases.rs emits compressor-specific IDs between brackets.
# Map only explicit IDs to existing report labels, never the diagnostic text.
COMPONENT_OPERATIONS = {
    "JsonCompressor": {
        "json-cleanup": "json_cleanup",
        "json-record-reduction": "json_record_reduction",
    },
    "BuildLogCompressor": {"build-log-reduction": "build_log_reduction"},
    "TabularCompressor": {"Compaction": "tabular_compaction"},
}
OPERATIONS = {
    "json_cleanup": "结构化文本格式整理",
    "json_record_reduction": "精简结构化记录",
    "search_path_sharing": "搜索路径共享前缀",
    "build_log_reduction": "构建日志进度折叠",
    "html_extraction": "网页正文抽取",
    "tabular_compaction": "表格格式精简",
    "hook": "工具调用前后处理",
    "context-engine": "模型上下文处理",
    "baseline": "未压缩对照",
}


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


def glossary():
    rows = [
        ("Token", "模型处理文本的单位，不等于字数或字节数；必须用同一种计数工具比较。"),
        (
            "总 Token 节省率（旧称加权节省）",
            "全部输入与输出Token各自相加后算减少比例；大输入影响更大。不是身份鉴权。",
        ),
        (
            "样本平均节省率（旧称等权节省）",
            "各样本先算节省比例再平均，每个样本各算一次。100Token省40%、1000Token省10%：样本平均25%，总量节省12.7%。",
        ),
        (
            "信息答对保持率（旧称 S）",
            "只看原文已答对的信息题，处理后还能答对多少。原文会答10题，仍答对8题就是80%，不是全部字句保留80%。",
        ),
        (
            "只读压缩正文 / 允许找回原文",
            "前者不提供恢复调用，后者允许模型按恢复标记读取存储原文；允许不等于每次都成功找回。",
        ),
        (
            "任务答对保持率（旧称条件保留）",
            "只看用原文已经做对的任务题，处理后仍能做对的比例；与所有任务题的答对率不同。",
        ),
        (
            "重要信息检查",
            "程序核对从原文选出的错误码、路径、字段等信息；通过数/检查总数不等于原文全部信息保留。",
        ),
        (
            "压缩处理时延",
            "处理步骤花的时间，通常不含模型、网络、整个任务；原输入计时范围另核对，不把路径不同的时延当同一指标。",
        ),
        (
            "中位时延 / 95%边界",
            "中位是排序中间值；95%边界表示95%的已有测量不超过该值。剩余约5%更慢，不是平均值。",
        ),
        (
            "结果波动 / 95%估计范围",
            "标准差表示样本波动；估计范围用已有样本重复抽样，不是新增实测，也不是95%的样本都在此范围。",
        ),
        (
            "输入指纹",
            "内容计算的标识；名称相同但指纹不同不是同一份数据，不能借用另一输入的模型成绩。",
        ),
        (
            "来源运行 / 输入窗口 / 采集",
            "来源运行是成绩对应的原测试；输入窗口是一次收集到的文件状态，不一定是一次独立运行。不同窗口缺稳定运行标识时不能跨采集关联或直接累加用量。",
        ),
        (
            "匿名名称 / 已有测量次数",
            "匿名名称用于隐藏原始标识，不是运行身份认证；测量次数包括同一窗口的重复导入或后补评分，不增加独立任务数或用量。",
        ),
        (
            "原文恢复存储（Stash/CCR）",
            "把原文移出正文并存储，正文只留恢复标记；有原文不代表模型已经读取。",
        ),
        (
            "默认/恢复配置",
            "只是原测试记录的配置名称，不能凭旧名称推断最新发布版本的默认行为。",
        ),
        (
            "L1–L4",
            "分别测单组件、实际工具处理入口、静态会话和完整任务；未运行的层不产生零值或结论。",
        ),
        (
            "L3 原生场景 / 能力补充场景",
            "原生场景来自 Headroom 自带的测试样本，能力补充场景由本项目添加。两类单独统计，来源未记录的场景另列。",
        ),
        (
            "官方任务解决率（SWE-bench）",
            "补丁让原失败测试通过，并保持原通过测试仍通过才算解决。分母是全部选定任务，不是产出补丁数。",
        ),
        (
            "未测/未评分",
            "表示缺数据、不可适用或不能验证，不是0费用、0时延、满分或没有问题。",
        ),
    ]
    return (
        ["## 读表说明与名词速查", "", "| 名称 | 含义与例子 |", "|---|---|"]
        + [f"| {name} | {meaning} |" for name, meaning in rows]
        + [""]
    )
