#!/usr/bin/env python3
"""批次计划状态机自测：覆盖收口、欠账、缺陷、复测、发布、阻塞和升级。

只使用标准库；在临时目录里跑真实 CLI，不碰仓库文件。退出码 0 = 全部符合预期。
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CLI = Path(__file__).resolve().parent / "verity_plan.py"
PASS = 0
FAIL = 0
FAILURES: list[str] = []


def run(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, str(CLI), *args], text=True, capture_output=True, check=False)


def check(name: str, ok: bool, detail: str = "") -> None:
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"[PASS] {name}" + (f"：{detail}" if detail else ""))
    else:
        FAIL += 1
        FAILURES.append(name)
        print(f"[FAIL] {name}" + (f"：{detail}" if detail else ""))


def next_action(plan: Path) -> dict:
    result = run("next", "--plan", str(plan))
    try:
        return json.loads(result.stdout.strip().splitlines()[-1])
    except Exception:
        return {"action": "parse-error", "raw": result.stdout + result.stderr}


def record(plan: Path, *args: str) -> tuple[int, str]:
    result = run("record", "--plan", str(plan), *args)
    return result.returncode, (result.stdout + result.stderr).strip()


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="verity-plan-") as temporary:
        root = Path(temporary)
        plan = root / "plan.json"

        result = run("init", "--plan", str(plan), "--batches", "A:regression", "B:repair", "C:release")
        check("init", result.returncode == 0, result.stdout.strip())
        action = next_action(plan)
        check("派第一批", action.get("action") == "dispatch" and action.get("batch") == "A", str(action))

        code, output = record(plan, "--batch", "A", "--status", "closed", "--pass", "1", "--fail", "1", "--uncovered", "1", "--tag", "v-a", "--commit", "abc1234")
        check("没复核不能收口", code == 1 and "复核" in output, output)

        code, output = record(plan, "--batch", "A", "--status", "closed", "--pass", "1", "--fail", "1", "--uncovered", "1", "--reviewer-signed", "--tag", "v-a", "--commit", "abc1234")
        check("失败没缺陷档案不能收口", code == 1 and "缺陷" in output, output)

        code, output = record(plan, "--batch", "A", "--status", "closed", "--pass", "1", "--fail", "1", "--uncovered", "1", "--reviewer-signed", "--tag", "v-a", "--commit", "abc1234", "--found-defect", "DEF-1")
        check("未覆盖没欠账不能收口", code == 1 and "欠账" in output, output)

        code, output = record(plan, "--batch", "A", "--status", "closed", "--pass", "1", "--fail", "1", "--uncovered", "1", "--reviewer-signed", "--tag", "v-a", "--commit", "abc1234", "--found-defect", "DEF-1", "--debt", "D-01")
        check("回归批带缺陷和欠账可收口", code == 0, output)

        action = next_action(plan)
        check("有缺陷先派修复批", action.get("action") == "dispatch" and action.get("batch") == "B", str(action))

        record(plan, "--batch", "B", "--status", "running")
        for _ in range(4):
            run("progress", "--plan", str(plan), "--batch", "B", "--hash", "same")
        action = next_action(plan)
        check("连续三轮无进展升级", action.get("action") == "escalate", str(action))

        code, output = record(plan, "--batch", "B", "--status", "closed", "--pass", "5", "--fail", "1", "--reviewer-signed", "--tag", "v-b", "--commit", "def5678")
        check("修复批还有失败不能收口", code == 1 and "修复批" in output, output)

        code, output = record(plan, "--batch", "B", "--status", "closed", "--pass", "6", "--fail", "0", "--reviewer-signed", "--tag", "v-b", "--commit", "def5678", "--fixed-defect", "DEF-1")
        check("修复批清缺陷可收口", code == 0, output)

        action = next_action(plan)
        check(
            "已修缺陷和欠账都要复测",
            action.get("action") == "plan_retest"
            and "D-01" in action.get("ids", [])
            and "DEF-1" in action.get("ids", []),
            str(action),
        )

        result = run("add", "--plan", str(plan), "--id", "R", "--type", "retest")
        check("可以补复测批", result.returncode == 0, result.stdout.strip())
        action = next_action(plan)
        check("复测批排在发布前", action.get("action") == "dispatch" and action.get("batch") == "R", str(action))

        code, output = record(plan, "--batch", "R", "--status", "closed", "--pass", "1", "--fail", "0", "--reviewer-signed", "--tag", "v-r", "--commit", "aaa1111", "--retested-defect", "DEF-1", "--cleared-debt", "D-01")
        check("复测清欠账可收口", code == 0, output)

        action = next_action(plan)
        check("欠账清零后进发布批", action.get("action") == "dispatch" and action.get("batch") == "C", str(action))

        code, output = record(plan, "--batch", "C", "--status", "closed", "--pass", "10", "--fail", "0", "--uncovered", "1", "--reviewer-signed", "--tag", "v-c", "--commit", "bbb2222")
        check("发布批不是全绿不能收口", code == 1 and "全绿" in output, output)

        code, output = record(plan, "--batch", "C", "--status", "closed", "--pass", "10", "--fail", "0", "--uncovered", "0", "--reviewer-signed", "--tag", "v-c", "--commit", "bbb2222")
        check("发布批全绿可收口", code == 0, output)
        action = next_action(plan)
        check("全清后完成", action.get("action") == "done", str(action))

        # 阻塞必须有举证单；没有就只能记欠账继续。
        blocked_plan = root / "blocked.json"
        run("init", "--plan", str(blocked_plan), "--batches", "A:regression")
        code, output = record(blocked_plan, "--batch", "A", "--status", "blocked")
        check("没有举证单不能标阻塞", code == 1 and "举证单" in output, output)
        code, output = record(blocked_plan, "--batch", "A", "--status", "blocked", "--blocking-form", "blocking-form.md")
        check("有举证单可以标阻塞", code == 0, output)
        action = next_action(blocked_plan)
        check("阻塞后停止", action.get("action") == "stopped", str(action))

        # 同一批连续尝试达到上限要升级，不能无限重试。
        retry_plan = root / "retry.json"
        run("init", "--plan", str(retry_plan), "--batches", "A:regression")
        for _ in range(3):
            record(retry_plan, "--batch", "A", "--status", "running")
        action = next_action(retry_plan)
        check("尝试次数到上限升级", action.get("action") == "escalate", str(action))

        # 计数必须从 07 读；示例 05 是 5 项通过。
        ledger_plan = root / "ledger.json"
        run("init", "--plan", str(ledger_plan), "--batches", "C:release")
        code, output = record(
            ledger_plan, "--batch", "C", "--status", "closed",
            "--ledger", str(ROOT / "examples/05-release/07-验收回归清单.md"),
            "--reviewer-signed", "--tag", "v-ledger", "--commit", "ccc3333",
        )
        check("计数从 07 读并可收口", code == 0, output)
        action = next_action(ledger_plan)
        check("账本驱动的发布完成", action.get("action") == "done", str(action))

        # 重复批次 ID 必须拒绝。
        result = run("add", "--plan", str(plan), "--id", "A", "--type", "repair")
        check("重复批次 ID 被拒绝", result.returncode != 0, (result.stdout + result.stderr).strip())

    print(f"结果：{PASS} 通过 / {FAIL} 失败")
    if FAILURES:
        print("失败项：" + "、".join(FAILURES))
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
