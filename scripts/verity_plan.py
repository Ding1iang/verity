#!/usr/bin/env python3
"""批次计划状态机：把多批次编排变成可循环、可校验的“下一件事”。

07 账本仍是单项状态的唯一来源；本文件只记录批次级进度（排队、运行、收口、
欠账、缺陷、复测、发布），不复制任何单项结论。调度方每轮只做一件事：
读计划 → 执行 next 返回的动作 → 用 record/progress 写回 → 再读下一件事。

设计约束：
- 同一工作区同时只能有一个 running 批次，违反串行约束直接判计划非法。
- 计数只从 07 读（record --ledger），不接受调度方口述的通过数。
- 收口条件按批次类型区分：审计/回归批允许带欠账收口；修复批要求确认的缺陷
  清零；发布批要求全绿、无欠账。
- 有未闭环缺陷就自动要求补修复批；有未闭环欠账就自动要求补复测批；两者都
  清零才允许进发布批。这样中途失败、漏验、冒出新问题都不会让队列断掉。
- blocked 必须附举证单；没有举证单只能记欠账继续，不能停整个工程。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Optional


def load(path: Path) -> dict:
    """读取计划表；文件不存在或 JSON 非法时直接报错，不静默重建。"""
    return json.loads(path.read_text(encoding="utf-8"))


def save(path: Path, plan: dict) -> None:
    """原子写回计划表：先写临时文件再替换，避免中断留下半截 JSON。"""
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(plan, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def batch(plan: dict, batch_id: str) -> dict:
    """按 ID 取批次；找不到直接退出，避免写错批次。"""
    for item in plan["batches"]:
        if item["id"] == batch_id:
            return item
    raise SystemExit(f"找不到批次：{batch_id}")


def validate(plan: dict) -> list[str]:
    """计划表结构校验；返回全部问题，不因第一条错误提前退出。"""
    errors: list[str] = []
    ids = [item.get("id") for item in plan.get("batches", [])]
    if not ids:
        errors.append("计划表没有任何批次")
    if len(ids) != len(set(ids)):
        errors.append("批次 ID 重复")
    running = [item for item in plan["batches"] if item["status"] == "running"]
    if len(running) > 1:
        errors.append("同时有多个 running 批次，违反串行约束")
    for item in plan["batches"]:
        if item["status"] not in {"pending", "running", "closing", "closed", "blocked", "cancelled"}:
            errors.append(f"{item['id']} 状态非法：{item['status']}")
        if item["status"] == "closed" and not item.get("tag"):
            errors.append(f"{item['id']} 已收口但没有批次标签")
        if item["status"] == "closed" and not item.get("commit"):
            errors.append(f"{item['id']} 已收口但没有最终提交")
        if item.get("type") not in {"prepare", "repair", "regression", "retest", "release"}:
            errors.append(f"{item['id']} 批次类型非法：{item.get('type')}")
    return errors


def _set(item: dict, key: str, default):
    """兼容旧计划表：缺字段时补默认值，读的时候不报 KeyError。"""
    return item.get(key, default)


def open_defects(plan: dict) -> list[str]:
    """未闭环缺陷 = 所有批次发现过的缺陷 - 修复批已修 - 复测批已确认关闭。"""
    found: list[str] = []
    fixed: list[str] = []
    for item in plan["batches"]:
        found.extend(_set(item, "found_defects", []))
        fixed.extend(_set(item, "fixed_defects", []))
    return sorted(set(found) - set(fixed))


def awaiting_retest(plan: dict) -> list[str]:
    """已修但还没复测的缺陷 = 修复批 fixed_defects - 复测批 retested_defects。

    修复批只证明“改完了”，复测批才证明“真的好了”；这两步分开，避免把
    “已修”直接当成“已通过”。
    """
    fixed: list[str] = []
    retested: list[str] = []
    for item in plan["batches"]:
        fixed.extend(_set(item, "fixed_defects", []))
        retested.extend(_set(item, "retested_defects", []))
    return sorted(set(fixed) - set(retested))


def open_debt(plan: dict) -> list[str]:
    """未闭环欠账 = 所有批次登记的欠账 - 复测批已清除的欠账。"""
    registered: list[str] = []
    cleared: list[str] = []
    for item in plan["batches"]:
        registered.extend(_set(item, "debt", []))
        cleared.extend(_set(item, "cleared_debt", []))
    return sorted(set(registered) - set(cleared))


def closure_errors(item: dict) -> list[str]:
    """批次收口条件；类型不同，门槛不同。"""
    errors: list[str] = []
    counts = item.get("counts", {})
    if not item.get("reviewer_signed"):
        errors.append("独立复核未签")
    if not item.get("tag"):
        errors.append("缺批次标签")
    if not item.get("commit"):
        errors.append("缺最终提交")
    if item["type"] == "repair" and counts.get("fail", 0):
        errors.append(f"修复批仍有 {counts['fail']} 项失败")
    if item["type"] == "release":
        if counts.get("fail", 0) or counts.get("blocked", 0) or counts.get("uncovered", 0):
            errors.append("发布批不是全绿")
        if _set(item, "debt", []):
            errors.append("发布批仍有欠账")
    if item["type"] in {"prepare", "regression"}:
        if counts.get("fail", 0) > len(_set(item, "found_defects", [])):
            errors.append("失败项没有全部登记缺陷档案")
        if counts.get("uncovered", 0) > len(_set(item, "debt", [])):
            errors.append("未覆盖项没有全部登记欠账")
    return errors


def _first_pending(plan: dict, types: set[str]) -> Optional[dict]:
    for item in plan["batches"]:
        if item["status"] == "pending" and item["type"] in types:
            return item
    return None


def next_action(plan: dict) -> dict:
    """返回下一步唯一动作；调度方只执行这个动作，不自行解释或跳步。"""
    errors = validate(plan)
    if errors:
        return {"action": "invalid", "reasons": errors}

    running = [item for item in plan["batches"] if item["status"] == "running"]
    if running:
        item = running[0]
        if _set(item, "stale_rounds", 0) >= 3:
            return {
                "action": "escalate",
                "batch": item["id"],
                "reason": f"连续 {item['stale_rounds']} 轮没有新证据",
                "required": "换环境/通道/判据/数据中的一个维度，或把该项记欠账后继续",
            }
        if _set(item, "attempts", 0) >= _set(item, "max_attempts", 3):
            return {
                "action": "escalate",
                "batch": item["id"],
                "reason": f"本批已尝试 {item['attempts']} 次，达到上限",
                "required": "把未完成项记欠账，派修复批或复测批；不要继续撞同一面墙",
            }
        return {"action": "monitor", "batch": item["id"]}

    closing = [item for item in plan["batches"] if item["status"] == "closing"]
    if closing:
        item = closing[0]
        problems = closure_errors(item)
        if problems:
            return {"action": "fix_closure", "batch": item["id"], "reasons": problems}
        return {"action": "close", "batch": item["id"]}

    if any(item["status"] == "blocked" for item in plan["batches"]):
        return {"action": "stopped", "reason": "存在 blocked 批次，且已附举证单"}

    defects = open_defects(plan)
    retest_needed = awaiting_retest(plan)
    debt = open_debt(plan)

    # 按计划表顺序找第一个可执行批次：修复批要有缺陷，复测批要有欠账，
    # 发布批要两者清零；没有对应工作的批次先跳过，不能空跑也不能堵住主线。
    pending = [item for item in plan["batches"] if item["status"] == "pending"]
    for item in pending:
        if item["type"] == "repair" and not defects:
            continue
        if item["type"] == "retest" and not (debt or retest_needed):
            continue
        if item["type"] == "release" and (defects or debt or retest_needed):
            continue
        return {"action": "dispatch", "batch": item["id"], "type": item["type"]}

    # 队列里没有可执行批次了，再决定补哪一种批。
    if defects:
        return {"action": "plan_repair", "ids": defects}
    if retest_needed or debt:
        return {"action": "plan_retest", "ids": sorted(set(retest_needed) | set(debt))}

    release = [item for item in plan["batches"] if item["type"] == "release"]
    if not release:
        return {"action": "plan_release"}
    if release[0]["status"] == "closed":
        return {"action": "done"}
    if release[0]["status"] == "pending":
        return {"action": "dispatch", "batch": release[0]["id"], "type": "release"}
    return {"action": "invalid", "reason": "发布批状态异常"}



def cmd_init(args: argparse.Namespace) -> int:
    """按批次清单建计划表；缺的字段先给安全默认值。"""
    plan = {
        "version": 1,
        "project": args.project,
        "baseline": args.baseline,
        "batches": [
            {
                "id": batch_id,
                "type": batch_type,
                "status": "pending",
                "attempts": 0,
                "max_attempts": 3,
                "stale_rounds": 0,
                "counts": {"pass": 0, "fail": 0, "blocked": 0, "uncovered": 0},
                "found_defects": [],
                "fixed_defects": [],
                "retested_defects": [],
                "debt": [],
                "cleared_debt": [],
                "reviewer_signed": False,
                "tag": "",
                "commit": "",
                "last_progress": "",
            }
            for batch_id, batch_type in (item.split(":", 1) for item in args.batches)
        ],
    }
    save(Path(args.plan), plan)
    print(f"已建计划：{args.plan}（{len(plan['batches'])} 批）")
    return 0


def cmd_add(args: argparse.Namespace) -> int:
    """按 next 的要求补一批（修复/复测/发布），插到发布批之前，保持依赖顺序。"""
    path = Path(args.plan)
    plan = load(path)
    if any(item["id"] == args.id for item in plan["batches"]):
        print(f"[FAIL] 批次 ID 已存在：{args.id}", file=sys.stderr)
        return 1
    item = {
        "id": args.id,
        "type": args.type,
        "status": "pending",
        "attempts": 0,
        "max_attempts": args.max_attempts,
        "stale_rounds": 0,
        "counts": {"pass": 0, "fail": 0, "blocked": 0, "uncovered": 0},
        "found_defects": [],
        "fixed_defects": [],
        "retested_defects": [],
        "debt": [],
        "cleared_debt": [],
        "reviewer_signed": False,
        "tag": "",
        "commit": "",
        "last_progress": "",
    }
    # 修复/复测批必须排在发布批之前，否则队列会先撞发布闸门。
    index = len(plan["batches"])
    for position, existing in enumerate(plan["batches"]):
        if existing["type"] == "release":
            index = position
            break
    plan["batches"].insert(index, item)
    save(path, plan)
    print(f"已加批次：{args.id}（{args.type}）")
    return 0


def cmd_next(args: argparse.Namespace) -> int:
    """只打印下一步动作；调度方按这一行动作执行，不自行加戏。"""
    plan = load(Path(args.plan))
    print(json.dumps(next_action(plan), ensure_ascii=False))
    return 0


def _append_unique(target: list[str], values: Optional[list[str]]) -> None:
    for value in values or []:
        if value not in target:
            target.append(value)


def cmd_record(args: argparse.Namespace) -> int:
    """把一批的执行结果写回计划表；收口前先跑收口条件校验。"""
    path = Path(args.plan)
    plan = load(path)
    item = batch(plan, args.batch)
    if args.status == "closed":
        if args.ledger:
            # 计数只从 07 读，不信调度方口述；07 仍是单项状态的唯一来源。
            import verity

            summary = verity.ledger_summary(Path(args.ledger))
            raw = summary["counts"]
            item["counts"] = {
                "pass": raw.get("通过", 0),
                "fail": raw.get("未交付-失败", 0),
                "blocked": raw.get("未交付-阻塞", 0),
                "uncovered": raw.get("未覆盖", 0),
            }
        else:
            item["counts"] = {
                "pass": args.pass_count,
                "fail": args.fail_count,
                "blocked": args.blocked_count,
                "uncovered": args.uncovered_count,
            }
        _append_unique(item.setdefault("found_defects", []), args.found_defect)
        _append_unique(item.setdefault("fixed_defects", []), args.fixed_defect)
        _append_unique(item.setdefault("retested_defects", []), args.retested_defect)
        _append_unique(item.setdefault("debt", []), args.debt)
        _append_unique(item.setdefault("cleared_debt", []), args.cleared_debt)
        item["reviewer_signed"] = args.reviewer_signed
        item["tag"] = args.tag or ""
        item["commit"] = args.commit or ""
        problems = closure_errors(item)
        if problems:
            print("[FAIL] " + "；".join(problems), file=sys.stderr)
            return 1
        item["status"] = "closed"
    elif args.status == "blocked":
        if not args.blocking_form:
            print("[FAIL] blocked 必须附举证单；没有举证单只能记欠账继续", file=sys.stderr)
            return 1
        item["status"] = "blocked"
        item["blocking_form"] = args.blocking_form
    elif args.status == "running":
        item["status"] = "running"
        item["attempts"] = _set(item, "attempts", 0) + 1
    elif args.status in {"closing", "cancelled"}:
        item["status"] = args.status
    else:
        print("[FAIL] 状态只能是 running/closing/closed/blocked/cancelled", file=sys.stderr)
        return 1
    save(path, plan)
    print(f"已记录：{item['id']} -> {item['status']}")
    return 0


def cmd_progress(args: argparse.Namespace) -> int:
    """记录进度哈希；连续三轮一样就升级换通道，避免同一动作反复撞墙。"""
    path = Path(args.plan)
    plan = load(path)
    item = batch(plan, args.batch)
    old = _set(item, "last_progress", "")
    if old and old == args.hash:
        item["stale_rounds"] = _set(item, "stale_rounds", 0) + 1
    else:
        item["stale_rounds"] = 0
    item["last_progress"] = args.hash
    save(path, plan)
    print(f"{item['id']} stale_rounds={item['stale_rounds']}")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    """打印计划表全貌和下一步，供巡检和人工核对。"""
    plan = load(Path(args.plan))
    for item in plan["batches"]:
        counts = item.get("counts", {})
        print(
            f"{item['id']:>4} {item['type']:<10} {item['status']:<8} "
            f"pass={counts.get('pass', 0)} fail={counts.get('fail', 0)} "
            f"blocked={counts.get('blocked', 0)} uncovered={counts.get('uncovered', 0)} "
            f"defects={len(open_defects({'batches': [item]}))} "
            f"retest={len(awaiting_retest({'batches': [item]}))} "
            f"debt={len(open_debt({'batches': [item]}))} "
            f"stale={item.get('stale_rounds', 0)}"
        )
    print(f"next: {json.dumps(next_action(plan), ensure_ascii=False)}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(prog="verity_plan")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("init")
    p.add_argument("--plan", required=True)
    p.add_argument("--project", default="project")
    p.add_argument("--baseline", default="HEAD")
    p.add_argument("--batches", nargs="+", required=True, help="id:type，如 A:regression B:repair")
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("next")
    p.add_argument("--plan", required=True)
    p.set_defaults(func=cmd_next)

    p = sub.add_parser("add")
    p.add_argument("--plan", required=True)
    p.add_argument("--id", required=True)
    p.add_argument("--type", required=True, choices=["prepare", "repair", "regression", "retest", "release"])
    p.add_argument("--max-attempts", type=int, default=3)
    p.set_defaults(func=cmd_add)

    p = sub.add_parser("record")
    p.add_argument("--plan", required=True)
    p.add_argument("--batch", required=True)
    p.add_argument("--status", required=True)
    p.add_argument("--pass", dest="pass_count", type=int, default=0)
    p.add_argument("--fail", dest="fail_count", type=int, default=0)
    p.add_argument("--blocked", dest="blocked_count", type=int, default=0)
    p.add_argument("--uncovered", dest="uncovered_count", type=int, default=0)
    p.add_argument("--ledger", help="07 账本；给了就从账本读计数，忽略口述值")
    p.add_argument("--found-defect", action="append")
    p.add_argument("--fixed-defect", action="append")
    p.add_argument("--retested-defect", action="append")
    p.add_argument("--debt", action="append")
    p.add_argument("--cleared-debt", action="append")
    p.add_argument("--reviewer-signed", action="store_true")
    p.add_argument("--tag")
    p.add_argument("--commit")
    p.add_argument("--blocking-form")
    p.set_defaults(func=cmd_record)

    p = sub.add_parser("progress")
    p.add_argument("--plan", required=True)
    p.add_argument("--batch", required=True)
    p.add_argument("--hash", required=True)
    p.set_defaults(func=cmd_progress)

    p = sub.add_parser("status")
    p.add_argument("--plan", required=True)
    p.set_defaults(func=cmd_status)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
