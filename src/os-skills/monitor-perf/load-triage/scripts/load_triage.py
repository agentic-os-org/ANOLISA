#!/usr/bin/env python3
"""One-shot Linux load triage: sample /proc once and name the dominant bottleneck.

Read-only by design. The only side effect is the sampling window sleep.
Python 3.6+ compatible, standard library only.
"""

import argparse
import json
import os
import sys
import time

# Single source of truth for every threshold in SKILL.md and references/quickref.md.
THRESHOLDS = {
    "steal_pct": 5.0,
    "iowait_pct": 20.0,
    "psi_io_some_avg10": 30.0,
    "mem_available_pct": 5.0,
    "psi_memory_full_avg10": 10.0,
    "swap_in_pages": 1,
    "cpu_busy_pct": 80.0,
    "runnable_factor": 2.0,
    "dirty_pct": 20.0,
    "pgscan_direct_pages": 1,
}

CPU_FIELDS = (
    "user", "nice", "system", "idle", "iowait",
    "irq", "softirq", "steal", "guest", "guest_nice",
)

MEMINFO_KEYS = {
    "MemTotal": "mem_total_kb",
    "MemAvailable": "mem_available_kb",
    "SwapTotal": "swap_total_kb",
    "SwapFree": "swap_free_kb",
    "Dirty": "dirty_kb",
    "Writeback": "writeback_kb",
}

VMSTAT_KEYS = ("pswpin", "pswpout", "pgscan_direct", "pgsteal_direct")

PSI_RESOURCES = ("cpu", "io", "memory")


def _read_text(path):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            return handle.read()
    except (OSError, IOError):
        return ""


def read_cpu_times(proc_root):
    """Return {field: ticks} from the aggregate 'cpu' line of /proc/stat."""
    text = _read_text(os.path.join(proc_root, "stat"))
    for line in text.splitlines():
        if not line.startswith("cpu "):
            continue
        parts = line.split()[1:]
        ticks = {}
        for index, name in enumerate(CPU_FIELDS):
            if index >= len(parts):
                break
            ticks[name] = _to_int(parts[index]) or 0
        return ticks
    return {}


def read_loadavg(proc_root):
    text = _read_text(os.path.join(proc_root, "loadavg")).split()
    result = {"load1": None, "load5": None, "load15": None,
              "procs_running": None, "procs_total": None}
    for index, key in enumerate(("load1", "load5", "load15")):
        if index < len(text):
            try:
                result[key] = float(text[index])
            except ValueError:
                result[key] = None
    if len(text) >= 4 and "/" in text[3]:
        running, total = text[3].split("/", 1)
        result["procs_running"] = _to_int(running)
        result["procs_total"] = _to_int(total)
    return result


def read_meminfo(proc_root):
    text = _read_text(os.path.join(proc_root, "meminfo"))
    raw = {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        key, rest = line.split(":", 1)
        parts = rest.strip().split(" ")
        if parts and parts[0].isdigit():
            raw[key] = int(parts[0])
    memory = {}
    for source, target in MEMINFO_KEYS.items():
        memory[target] = raw.get(source)
    total = memory.get("mem_total_kb")
    memory["available_pct"] = _pct(memory.get("mem_available_kb"), total)
    memory["dirty_pct"] = _pct(memory.get("dirty_kb"), total)
    swap_total = memory.get("swap_total_kb") or 0
    swap_free = memory.get("swap_free_kb")
    memory["swap_used_kb"] = None
    if swap_free is not None and swap_total:
        memory["swap_used_kb"] = max(swap_total - swap_free, 0)
    return memory


def read_psi(proc_root):
    """Return {resource: {kind: {field: value}}} or None when PSI is unavailable."""
    psi = {}
    for resource in PSI_RESOURCES:
        text = _read_text(os.path.join(proc_root, "pressure", resource))
        if not text:
            continue
        entry = {}
        for line in text.splitlines():
            parts = line.split()
            if not parts:
                continue
            kind = parts[0]
            values = {}
            for item in parts[1:]:
                if "=" not in item:
                    continue
                key, value = item.split("=", 1)
                try:
                    values[key] = float(value)
                except ValueError:
                    continue
            if values:
                entry[kind] = values
        if entry:
            psi[resource] = entry
    return psi or None


def read_vmstat(proc_root):
    text = _read_text(os.path.join(proc_root, "vmstat"))
    values = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) != 2 or parts[0] not in VMSTAT_KEYS:
            continue
        values[parts[0]] = _to_int(parts[1]) or 0
    return values


def _to_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _pct(part, whole):
    if part is None or not whole:
        return None
    return round(float(part) * 100.0 / float(whole), 1)


def _delta(before, after):
    if before is None or after is None:
        return None
    return after - before


def cpu_deltas(before, after):
    """Convert two /proc/stat cpu dicts into percentages over the window."""
    totals_before = sum(v for k, v in before.items() if k not in ("guest", "guest_nice"))
    totals_after = sum(v for k, v in after.items() if k not in ("guest", "guest_nice"))
    total = totals_after - totals_before
    result = {"window_ticks": total}
    for name in CPU_FIELDS:
        if name in ("guest", "guest_nice"):
            continue
        if total <= 0:
            result[name + "_pct"] = None
            continue
        diff = after.get(name, 0) - before.get(name, 0)
        result[name + "_pct"] = round(diff * 100.0 / total, 1)
    if total <= 0:
        result["busy_pct"] = None
        return result
    idle_like = (after.get("idle", 0) - before.get("idle", 0)) + \
                (after.get("iowait", 0) - before.get("iowait", 0))
    result["busy_pct"] = round((total - idle_like) * 100.0 / total, 1)
    return result


def sample(proc_root, interval):
    """Take two samples separated by `interval` seconds and build the resources block."""
    cpu_before = read_cpu_times(proc_root)
    vm_before = read_vmstat(proc_root)
    time.sleep(max(interval, 0.0))
    cpu_after = read_cpu_times(proc_root)
    vm_after = read_vmstat(proc_root)

    cpu = cpu_deltas(cpu_before, cpu_after) if cpu_before and cpu_after else {}
    vmstat_delta = {}
    for key in VMSTAT_KEYS:
        vmstat_delta[key] = _delta(vm_before.get(key), vm_after.get(key))

    load = read_loadavg(proc_root)
    load["cores"] = _cpu_cores()

    return {
        "cpu": cpu,
        "memory": read_meminfo(proc_root),
        "psi": read_psi(proc_root),
        "load": load,
        "vmstat_delta": vmstat_delta,
    }


def _cpu_cores():
    try:
        count = os.cpu_count()
    except NotImplementedError:
        count = None
    return count or 1


def _psi_avg(psi, resource, kind, field):
    block = (psi or {}).get(resource) or {}
    values = block.get(kind) or {}
    return values.get(field)


def _add(evidence, item):
    if item not in evidence:
        evidence.append(item)


def judge(resources):
    """Map a resources block onto a single verdict, evidence list and next steps."""
    cpu = resources.get("cpu") or {}
    memory = resources.get("memory") or {}
    psi = resources.get("psi") or {}
    load = resources.get("load") or {}
    vmstat_delta = resources.get("vmstat_delta") or {}

    evidence = []
    verdict = "no-bottleneck"
    summary = "未发现本机资源瓶颈"

    steal = cpu.get("steal_pct")
    if steal is not None and steal > THRESHOLDS["steal_pct"]:
        verdict = "cpu-steal"
        summary = "虚拟化抢占：steal %.1f%%" % steal
        _add(evidence, "cpu.steal_pct=%s" % steal)

    if verdict == "no-bottleneck":
        iowait = cpu.get("iowait_pct")
        psi_io = _psi_avg(psi, "io", "some", "avg10")
        if iowait is not None and iowait > THRESHOLDS["iowait_pct"]:
            verdict = "io-saturated"
            summary = "I/O 饱和：iowait %.1f%%" % iowait
            _add(evidence, "cpu.iowait_pct=%s" % iowait)
        elif psi_io is not None and psi_io > THRESHOLDS["psi_io_some_avg10"]:
            verdict = "io-saturated"
            summary = "I/O 饱和：io PSI some avg10 %.1f%%" % psi_io
        if verdict == "io-saturated" and psi_io is not None:
            _add(evidence, "psi.io.some_avg10=%s" % psi_io)

    if verdict == "no-bottleneck":
        available_pct = memory.get("available_pct")
        psi_mem_full = _psi_avg(psi, "memory", "full", "avg10")
        swap_in = vmstat_delta.get("pswpin")
        hit = False
        if available_pct is not None and available_pct < THRESHOLDS["mem_available_pct"]:
            hit = True
            summary = "内存压力：MemAvailable %.1f%%" % available_pct
            _add(evidence, "memory.available_pct=%s" % available_pct)
        elif psi_mem_full is not None and psi_mem_full > THRESHOLDS["psi_memory_full_avg10"]:
            hit = True
            summary = "内存压力：memory PSI full avg10 %.1f%%" % psi_mem_full
        elif swap_in is not None and swap_in >= THRESHOLDS["swap_in_pages"]:
            hit = True
            summary = "内存压力：窗口内换入 %d 页" % swap_in
            _add(evidence, "vmstat_delta.pswpin=%s" % swap_in)
        if hit:
            verdict = "memory-pressure"
            if psi_mem_full is not None:
                _add(evidence, "psi.memory.full_avg10=%s" % psi_mem_full)
            if memory.get("swap_used_kb") is not None:
                _add(evidence, "memory.swap_used_kb=%s" % memory.get("swap_used_kb"))

    if verdict == "no-bottleneck":
        busy = cpu.get("busy_pct")
        running = load.get("procs_running")
        cores = load.get("cores") or 1
        if busy is not None and busy > THRESHOLDS["cpu_busy_pct"]:
            verdict = "cpu-saturated"
            if running is not None and running > cores * THRESHOLDS["runnable_factor"]:
                summary = "CPU 饱和：busy %.1f%%，可运行队列 %d（%d 核）" % (busy, running, cores)
                _add(evidence, "load.procs_running=%s" % running)
            else:
                summary = "CPU 饱和：busy %.1f%%，队列未积压（疑似单线程或低并发打满）" % busy
            _add(evidence, "cpu.busy_pct=%s" % busy)

    if verdict == "no-bottleneck":
        dirty_pct = memory.get("dirty_pct")
        direct_scan = vmstat_delta.get("pgscan_direct")
        if dirty_pct is not None and dirty_pct > THRESHOLDS["dirty_pct"]:
            verdict = "writeback-pressure"
            summary = "回写压力：脏页占内存 %.1f%%" % dirty_pct
            _add(evidence, "memory.dirty_pct=%s" % dirty_pct)
        elif direct_scan is not None and direct_scan >= THRESHOLDS["pgscan_direct_pages"]:
            verdict = "writeback-pressure"
            summary = "回写压力：窗口内直接回收 %d 页" % direct_scan
            _add(evidence, "vmstat_delta.pgscan_direct=%s" % direct_scan)

    if verdict == "no-bottleneck":
        if cpu.get("busy_pct") is not None:
            _add(evidence, "cpu.busy_pct=%s" % cpu.get("busy_pct"))
        if cpu.get("iowait_pct") is not None:
            _add(evidence, "cpu.iowait_pct=%s" % cpu.get("iowait_pct"))
        if load.get("load1") is not None:
            _add(evidence, "load.load1=%s" % load.get("load1"))

    return verdict, summary, evidence, next_steps_for(verdict)


def next_steps_for(verdict):
    steps = {
        "cpu-steal": [
            "top -H -b -n1 | head -20 看热点线程是否自身算力问题",
            "对比云平台同宿主机邻居实例监控，确认是否为超卖导致的 steal",
            "若是容器，确认 cpu.shares/cpu.quota 是否把可用 CPU 压得过低",
        ],
        "io-saturated": [
            "iostat -x 1 3 看 await 与 %util 最高的设备",
            "pidstat -d 1 3 定位写放大进程",
            "mount | grep -E 'nfs|cifs' 排除网络存储抖动",
        ],
        "memory-pressure": [
            "ps aux --sort=-rss | head -10 定位 RSS 大头",
            "vmstat 1 5 看 si/so 是否持续换页",
            "核对 cgroup memory.current 与 memory.max，判断是否容器限额过低",
        ],
        "cpu-saturated": [
            "top -b -n1 | head -15 定位 CPU 大头进程",
            "ps -eo pid,comm,pcpu --sort=-pcpu | head 看是否单线程打满",
            "确认线程数与核数是否匹配，必要时先降并发再谈扩容",
        ],
        "writeback-pressure": [
            "grep -E 'Dirty|Writeback' /proc/meminfo 跟踪脏页回落",
            "vmstat 1 5 看 bo 与 wa 是否同步升高",
            "确认是否定时任务、备份或日志刷盘造成的集中写入",
        ],
        "no-bottleneck": [
            "ss -s 看连接堆积与 TIME_WAIT",
            "journalctl -n 50 -p warning 看应用与内核告警",
            "确认延迟来自下游依赖（数据库、外部 API）而非本机资源",
        ],
    }
    return steps.get(verdict, [])


def build_report(resources, interval, proc_root):
    verdict, summary, evidence, steps = judge(resources)
    report_resources = {
        "cpu": resources.get("cpu") or {},
        "memory": resources.get("memory") or {},
        "psi": resources.get("psi") or {},
        "load": resources.get("load") or {},
        "vmstat_delta": resources.get("vmstat_delta") or {},
    }
    return {
        "verdict": verdict,
        "summary": summary,
        "evidence": evidence,
        "resources": report_resources,
        "next_steps": steps,
        "meta": {
            "interval_s": interval,
            "proc_root": proc_root,
            "psi_available": bool(report_resources["psi"]),
            "kernel": _read_text(os.path.join(proc_root, "version")).strip()[:80] or None,
        },
    }


def render_human(report):
    lines = ["【结论】%s — %s" % (report["verdict"], report["summary"])]
    if report["evidence"]:
        lines.append("证据：")
        for item in report["evidence"]:
            lines.append("  - %s" % item)
    if report["next_steps"]:
        lines.append("下一步（只读）：")
        for index, step in enumerate(report["next_steps"], 1):
            lines.append("  %d. %s" % (index, step))
    meta = report["meta"]
    lines.append("采样窗口 %.1fs · PSI %s" % (
        meta["interval_s"], "可用" if meta["psi_available"] else "不可用（内核未开启或容器未暴露）"))
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="One-shot Linux load triage: name the dominant bottleneck from /proc.")
    parser.add_argument("--interval", type=float, default=1.0,
                        help="sampling window in seconds (default: 1.0)")
    parser.add_argument("--json", action="store_true", help="print the JSON report only")
    parser.add_argument("--from", dest="from_file", default=None,
                        help="analyse a saved JSON report instead of sampling")
    parser.add_argument("--proc", default="/proc", help="proc filesystem root (default: /proc)")
    args = parser.parse_args(argv)

    if args.from_file:
        try:
            with open(args.from_file, "r", encoding="utf-8") as handle:
                saved = json.load(handle)
        except (OSError, IOError, ValueError) as error:
            sys.stderr.write("cannot read snapshot %s: %s\n" % (args.from_file, error))
            return 2
        resources = saved.get("resources") or {}
        report = build_report(resources, saved.get("meta", {}).get("interval_s", 0), args.proc)
    else:
        if not os.path.isdir(args.proc):
            sys.stderr.write("proc root not found: %s\n" % args.proc)
            return 2
        resources = sample(args.proc, args.interval)
        report = build_report(resources, args.interval, args.proc)

    if args.json:
        sys.stdout.write(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    else:
        sys.stdout.write(render_human(report) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
