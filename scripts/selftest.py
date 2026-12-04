#!/usr/bin/env python3
"""verity 检查器自测。

在临时目录里造一个合规账本作为好样本，再分别造“缺证据 / 假路径 /
旧结论词 / 重复状态源”四类坏样本，逐个调用 check_evidence.py。

四类坏样本覆盖任务要求的四类拦截；其中前三类各是一个独立坏样本，
第四类用同目录第二份 07 账本触发。任何一类没被拦住，退出码为 1。

只使用 Python 标准库。退出码：0 = 全部符合预期；1 = 有样本不符合预期；
2 = 检查器缺失或无法执行。
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile

import anti_examples
import check_reviewer
import verity
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

CHECKER = Path(__file__).resolve().parent / "check_evidence.py"
REVIEWER = Path(__file__).resolve().parent / "check_reviewer.py"
CLI = Path(__file__).resolve().parent / "verity.py"

BATCH_INFO = """## 批次信息

| 字段 | 内容 |
|---|---|
| 任务卡 | task-card.md v1 |
| 被测版本 | commit abc1234 |
| 环境 | Python 3.13 / macOS |
| 执行者 / 复核者 | 执行者甲 / 复核者乙 |
| 收口时间 | 2026-11-06 14:30 |
"""

HEADER = """## 账本

| ID | 验收项 | 判据 | 最低证据 | 证据等级 | 证据（文件或命令读数） | 状态 | 复核 |
|---|---|---|---|---|---|---|---|
"""


def make_ledger(
    rows: list[list[str]],
    conclusion: str = "通过",
    counts: str = "通过 2 / 未通过 0 / 阻塞 0 / 不适用 1",
) -> str:
    """拼出一份完整账本；rows 每项固定八列。"""
    body = "\n".join("| " + " | ".join(row) + " |" for row in rows)
    return (
        "# 07 验收回归清单：自测样本\n\n"
        + BATCH_INFO
        + "\n"
        + HEADER
        + body
        + "\n\n## 收口\n\n"
        + f"- 结论：{conclusion}\n"
        + f"- 计数：{counts}\n"
        + "- 举证单：无\n"
    )


def good_rows() -> list[list[str]]:
    """合规样本的三行账本：两条通过、一条不适用。"""
    return [
        [
            "AC-1",
            "自测脚本可运行",
            "给定 python3 scripts/selftest.py，应输出全部通过并退出 0",
            "A",
            "A",
            "`evidence/ac1.log`",
            "通过",
            "复核人甲",
        ],
        [
            "AC-2",
            "两路证据互证",
            "给定两条不同通道的观察，应得到同一结论",
            "B+B",
            "B+B",
            "`evidence/ac2-ui.txt`；`evidence/ac2-db.txt`",
            "通过",
            "复核人甲",
        ],
        [
            "AC-3",
            "发布检查",
            "发布检查对本次脚本任务不成立，理由已写明",
            "—",
            "—",
            "理由：本次不涉及发布，任务卡范围已排除",
            "不适用",
            "任务卡作者",
        ],
    ]


@dataclass
class Case:
    """一个自测样本。expected_codes 为空表示应通过。"""

    slug: str
    label: str
    rows: list[list[str]]
    conclusion: str = "通过"
    expected_codes: tuple[str, ...] = ()
    copy_ledger: bool = False

    @property
    def should_pass(self) -> bool:
        return not self.expected_codes


def build_case(root: Path, case: Case) -> Path:
    """把样本写到独立目录，并补齐证据文件。"""
    case_dir = root / case.slug
    case_dir.mkdir(parents=True)
    (case_dir / "evidence").mkdir()
    (case_dir / "evidence" / "ac1.log").write_text("selftest: 5/5 passed, exit 0\n", encoding="utf-8")
    (case_dir / "evidence" / "ac2-ui.txt").write_text("界面读数：通过\n", encoding="utf-8")
    (case_dir / "evidence" / "ac2-db.txt").write_text("库读数：通过\n", encoding="utf-8")
    (case_dir / "07-验收回归清单.md").write_text(
        make_ledger(case.rows, case.conclusion), encoding="utf-8"
    )
    if case.copy_ledger:
        shutil.copyfile(
            case_dir / "07-验收回归清单.md",
            case_dir / "07-验收回归清单-副本.md",
        )
    return case_dir


def run_checker(case_dir: Path) -> subprocess.CompletedProcess[str]:
    """在样本目录中运行检查器；相对路径与真实用法一致。"""
    return subprocess.run(
        [sys.executable, str(CHECKER), "07-验收回归清单.md"],
        cwd=case_dir,
        text=True,
        capture_output=True,
        check=False,
    )


def check_scope_parser() -> tuple[bool, str]:
    """回归：范围锁一格写多个路径时必须拆开，否则真实改动会被误判越界。"""
    card = """## 范围锁

| 类型 | 路径 |
|---|---|
| 做 | `examples/05-release/`、VERSION、CHANGELOG.md |
| 不做 | docs/、dist/ |
"""
    do_paths, dont_paths = verity.parse_scope_lock(card)
    expected_do = ["examples/05-release/", "VERSION", "CHANGELOG.md"]
    expected_dont = ["docs/", "dist/"]
    matched = verity._scope_match("examples/05-release/manifest.json", "examples/05-release/")
    placeholder = """## 范围锁

| 类型 | 路径 |
|---|---|
| 做 | <src/...、tests/...、docs/...> |
"""
    placeholder_paths, _ = verity.parse_scope_lock(placeholder)
    ok = (
        do_paths == expected_do
        and dont_paths == expected_dont
        and matched
        and placeholder_paths == []
    )
    return ok, f"做={do_paths}，不做={dont_paths}，目录前缀匹配={matched}，占位符={placeholder_paths}"


def check_manifest_require_tracked() -> tuple[bool, str]:
    """回归：适配层开关默认严格，显式 false 才放宽，坏 JSON 仍按严格处理。"""
    with tempfile.TemporaryDirectory(prefix="verity-adapter-") as temporary:
        root = Path(temporary)
        strict = root / "strict.json"
        strict.write_text('{"schema":"verity-adapter/v1","schema_version":1}', encoding="utf-8")
        relaxed = root / "relaxed.json"
        relaxed.write_text(
            json.dumps(
                {"schema": "verity-adapter/v1", "schema_version": 1, "manifest": {"require_tracked": False}},
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        broken = root / "broken.json"
        broken.write_text("not-json", encoding="utf-8")
        checks = {
            "无适配层": verity.manifest_require_tracked(None) is True,
            "默认严格": verity.manifest_require_tracked(strict) is True,
            "显式放宽": verity.manifest_require_tracked(relaxed) is False,
            "坏 JSON 仍严格": verity.manifest_require_tracked(broken) is True,
        }
        ok = all(checks.values())
        return ok, "，".join(f"{name}={'通过' if value else '失败'}" for name, value in checks.items())


def _write_fixture(root: Path, relative: str, text: str) -> Path:
    """在自测临时目录里写一个样本文件。"""
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _run_scan(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """跑 scan 子命令；样本都放在临时目录，不触碰仓库文件。"""
    return subprocess.run(
        [sys.executable, str(CLI), "scan", "--root", str(root), *args],
        text=True,
        capture_output=True,
        check=False,
    )


def _scan_file_count(output: str) -> int:
    """从 scan 摘要里读实际扫描文件数；读不到返回 -1。"""
    match = re.search(r"verity scan：(\d+) 个文件", output)
    return int(match.group(1)) if match else -1


def _assignment_text(key: str, value: str, template: str = "const {key} = '{value}';") -> str:
    """拼出赋值样本；键名通过占位符传入，避免测试源码自己触发凭据规则。"""
    return template.format(key=key, value=value)


def check_scan(root: Path) -> list[tuple[str, bool, str]]:
    """发布扫描回归：真密钥要抓、误报不抓、排除目录不扫。

    凭据值在运行时拼接，避免测试源码本身被仓库外的密钥扫描器命中。
    """
    results: list[tuple[str, bool, str]] = []
    password_value = "Tr0ub" + "4dor&3"
    api_key_value = "sk-" + "A1b2C3d4E5f6G7h8I9j0K1l2"
    github_value = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2"
    private_header = "-----BEGIN " + "RSA PRIVATE KEY-----"
    phone_value = "138" + "00138000"
    email_value = "someone" + "@" + "qq.com"

    clean = root / "scan-clean"
    false_positive_file = _write_fixture(
        clean,
        "src/Feature.ets",
        "\n".join(
            [
                "// 令牌名、CSS 变量名和错误常量名都不是凭据值。",
                "const bindings = [{ webToken: 'strike' }];",
                "const LOCATE_TOKEN = '--editor-task-locate-color';",
                "const SEL_TOKEN = '--editor-selection-color';",
                "const ERR_WRONG_BACKUP_PASSWORD = 'RK_ERR_WRONG_BACKUP_PASSWORD';",
                "",
            ]
        ),
    )
    for relative, text in (
        ("build/generated.js", _assignment_text("password", password_value) + "\n"),
        ("dist/bundle.js", _assignment_text("password", password_value) + "\n"),
        ("node_modules/pkg/index.js", _assignment_text("password", password_value) + "\n"),
        ("oh_modules/pkg/index.ets", _assignment_text("password", password_value) + "\n"),
        (".hvigor/cache/state.json", '{"' + "token" + '": "' + github_value + '"}\n'),
        (".git/config", _assignment_text("password", password_value, "{key} = {value}") + "\n"),
        (".agents/worktree/secret.txt", _assignment_text("password", password_value, "{key} = {value}") + "\n"),
        (
            "docs/history.md",
            "历史记录 " + _assignment_text("password", password_value) + "，联系 " + phone_value + "。\n",
        ),
        ("evidence/acceptance.log", _assignment_text("password", password_value) + "\n"),
        ("perf/evidence/log.txt", "手机号 " + phone_value + "\n"),
    ):
        _write_fixture(clean, relative, text)

    # 1) 默认排除：只剩交付源码 1 个文件，且没有任何凭据命中。
    process = _run_scan(clean, "--release")
    output = process.stdout + process.stderr
    ok = process.returncode == 0 and _scan_file_count(output) == 1 and "0 个发布阻断项" in output
    results.append(
        (
            "scan-default-exclude",
            ok,
            f"退出 {process.returncode}，扫描 {_scan_file_count(output)} 个文件",
        )
    )

    # 2) 关掉默认排除后，docs/build 里的样本必须被扫到并阻断，证明不是漏扫。
    process = _run_scan(clean, "--release", "--no-default-excludes")
    output = process.stdout + process.stderr
    hit_docs = "docs/history.md" in output
    hit_build = "build/generated.js" in output
    results.append(
        (
            "scan-no-default-excludes",
            process.returncode == 1 and hit_docs and hit_build,
            f"退出 {process.returncode}，docs={hit_docs}，build={hit_build}",
        )
    )

    # 3) 误报规则：webToken / LOCATE_TOKEN / SEL_TOKEN / 错误常量都不应命中。
    findings = verity.scan_secrets([false_positive_file])
    detail = "、".join(finding.label for finding in findings) or "0 命中"
    results.append(("scan-false-positive", not findings, detail))

    # 4) 真凭据：密码、API key、GitHub token、私钥必须逐类抓到。
    _write_fixture(clean, "src/real-password.ets", _assignment_text("password", password_value) + "\n")
    _write_fixture(
        clean,
        "src/real-password-typed.ets",
        _assignment_text("password", password_value, "const {key}: string = '{value}';") + "\n",
    )
    _write_fixture(clean, "src/real-api-key.env", "API_" + "KEY=" + api_key_value + "\n")
    _write_fixture(clean, "src/real-db-password.env", 'DB_PASSWORD="' + password_value + '"\n')
    _write_fixture(clean, "src/real-github.ets", _assignment_text("token", github_value) + "\n")
    _write_fixture(clean, "src/real-private.pem", f"{private_header}\nMIIB\n")
    process = _run_scan(clean, "--release")
    output = process.stdout + process.stderr
    required = {
        "real-password.ets": "命中明文凭据",
        "real-password-typed.ets": "命中明文凭据",
        "real-api-key.env": "命中API key",
        "real-db-password.env": "命中明文凭据",
        "real-github.ets": "命中GitHub token",
        "real-private.pem": "命中私钥",
    }
    missing = [name for name, label in required.items() if name not in output or label not in output]
    results.append(
        (
            "scan-real-secret",
            process.returncode == 1 and not missing,
            f"退出 {process.returncode}，缺失={missing or '无'}",
        )
    )

    # 5) 自定义排除：--exclude 追加的目录不扫描。
    excluded = root / "scan-excluded"
    _write_fixture(excluded, "src/ok.ets", "const label = 'not-a-secret';\n")
    _write_fixture(excluded, "legacy/old.ets", _assignment_text("password", password_value) + "\n")
    process = _run_scan(excluded, "--release", "--exclude", "legacy/**")
    output = process.stdout + process.stderr
    ok = process.returncode == 0 and _scan_file_count(output) == 1 and "legacy/old.ets" not in output
    results.append(
        (
            "scan-custom-exclude",
            ok,
            f"退出 {process.returncode}，扫描 {_scan_file_count(output)} 个文件",
        )
    )

    # 6) 公开联系方式默认只提醒；--strict-pii 才阻断发布。
    pii = root / "scan-pii"
    _write_fixture(
        pii,
        "src/Contact.ets",
        "export const CONTACT_EMAIL: string = '" + email_value + "';\n"
        + "export const CONTACT_PHONE = '" + phone_value + "';\n",
    )
    normal = _run_scan(pii, "--release")
    normal_output = normal.stdout + normal.stderr
    strict = _run_scan(pii, "--release", "--strict-pii")
    strict_output = strict.stdout + strict.stderr
    ok = (
        normal.returncode == 0
        and "提醒，不阻断发布" in normal_output
        and strict.returncode == 1
        and "个发布阻断项" in strict_output
    )
    results.append(
        (
            "scan-pii",
            ok,
            f"默认退出 {normal.returncode}，严格退出 {strict.returncode}",
        )
    )
    return results


def make_v1_cases(root: Path) -> list[tuple[str, Path, str]]:
    """用 v2 合规底样造五类“通过但账本自相矛盾”的坏样本。

    这些规则只存在于 v1/v2 账本，legacy 八列自测覆盖不到；直接复用
    anti_examples.v2_case，避免在自测里再维护一套 v2 夹具生成逻辑。
    """
    cases: list[tuple[str, Path, str]] = []
    cases.append(
        (
            "bad-v1-debt-in-pass",
            anti_examples.v2_case(
                root,
                "bad-v1-debt-in-pass",
                lambda text: text.replace(
                    "## 欠账\n\n无欠账。",
                    "## 欠账\n\nF-003 Ctrl+F 真实键盘复测失败，仍未闭合。",
                    1,
                ),
            ),
            "E_DEBT_IN_PASS",
        )
    )
    cases.append(
        (
            "bad-v1-blocking-in-pass",
            anti_examples.v2_case(
                root,
                "bad-v1-blocking-in-pass",
                extra={
                    "blocking-form.md": "# 阻塞举证单\n\n当前状态：open\n\n## 历史记录\n\n无。\n"
                },
            ),
            "E_BLOCKING_IN_PASS",
        )
    )

    def duplicate_review(text: str) -> str:
        row = next(
            line for line in text.splitlines() if line.startswith("| AC-01 | supports |")
        )
        return text.replace(row, row + "\n" + row, 1)

    cases.append(
        (
            "bad-v1-duplicate-review",
            anti_examples.v2_case(root, "bad-v1-duplicate-review", duplicate_review),
            "E_REVIEW_MISMATCH",
        )
    )

    stale_text = "HAP SHA-256: " + "a" * 64 + "\nHEAD: " + "1" * 40 + "\n"

    def stale_hap(text: str) -> str:
        text = text.replace(
            "| 被测版本 |",
            "| 产品构建 | entry-default-signed.hap；SHA-256 " + "b" * 64 + "；9,641,508B |\n| 被测版本 |",
            1,
        )
        return text.replace(
            "| REL-01 | AC-01 | J-01 / 步骤 1 | 07 包结论为通过，且没有未通过或阻塞行 | 日志 | README.md（EV-01） |",
            "| REL-01 | AC-01 | J-01 / 步骤 1 | 07 包结论为通过，且没有未通过或阻塞行 | 日志 | evidence/old-build.txt（EV-01） |",
            1,
        )

    cases.append(
        (
            "bad-v1-old-hap",
            anti_examples.v2_case(
                root,
                "bad-v1-old-hap",
                stale_hap,
                {"evidence/old-build.txt": stale_text},
            ),
            "E_ARTIFACT_STALE",
        )
    )

    def audit_contradiction(text: str) -> str:
        return text.replace(
            "| 07 包结论为通过，且没有未通过或阻塞行 | AC-01 | `python3 scripts/check_evidence.py examples/05-release/07-验收回归清单.md` | example-05-build | 退出 0；账本行通过 | README.md |",
            "| 07 包结论为通过，且没有未通过或阻塞行 | AC-01 | `python3 scripts/check_evidence.py examples/05-release/07-验收回归清单.md` | example-05-build | 退出 0；未进入搜索态 | README.md |",
            1,
        )

    cases.append(
        (
            "bad-v1-audit-contradiction",
            anti_examples.v2_case(root, "bad-v1-audit-contradiction", audit_contradiction),
            "E_AUDIT_CONTRADICTION",
        )
    )

    def uncovered(debt: bool):
        """把 REL-01 改成未覆盖；debt=True 时补一条合规欠账，验证新规则不过度拦截。"""

        def mutate(text: str) -> str:
            lines = text.splitlines()
            for index, line in enumerate(lines):
                if line.startswith("| REL-01 |"):
                    lines[index] = line[: line.rfind("| 通过 |")] + "| 未覆盖 |"
            text = "\n".join(lines)
            text = text.replace("- 交付结论：通过", "- 交付结论：未交付（失败）", 1)
            text = text.replace(
                "| 协作模式 | 单代理 |",
                "| 协作模式 | 单代理 |\n| 批次类型 | 回归 |\n| 收口规则版本 | 2 |",
                1,
            )
            if debt:
                text = text.replace(
                    "## 欠账\n\n无欠账。",
                    "## 欠账\n\n| 欠账 ID | 验收项 | 原因分类 | 已试维度 | 解锁条件 | 复测批次 | 风险 |\n"
                    "|---|---|---|---|---|---|---|\n"
                    "| D-01 | AC-01 | 通道 | 环境、通道、数据 | 平板软键盘可用后重测 | B | 低 |",
                    1,
                )
            return text

        return mutate

    cases.append(
        (
            "bad-v1-uncovered-no-debt",
            anti_examples.v2_case(root, "bad-v1-uncovered-no-debt", uncovered(False)),
            "E_DEBT_TABLE",
        )
    )
    cases.append(
        (
            "good-v1-uncovered-with-debt",
            anti_examples.v2_case(root, "good-v1-uncovered-with-debt", uncovered(True)),
            "",
        )
    )
    return cases


def main() -> int:
    if not CHECKER.is_file():
        print(f"自测失败：找不到检查器 {CHECKER}", file=sys.stderr)
        return 2

    missing_evidence = good_rows()
    missing_evidence[1][5] = ""

    fake_path = good_rows()
    fake_path[1][5] = "`evidence/not-there.log`"

    old_words = good_rows()
    old_words[0][7] = "基本可用"

    cases = [
        Case("good", "好样本", good_rows()),
        Case(
            "bad-missing-evidence",
            "坏样本·缺证据",
            missing_evidence,
            expected_codes=("E_MISSING_EVIDENCE",),
        ),
        Case(
            "bad-fake-path",
            "坏样本·假路径",
            fake_path,
            expected_codes=("E_EVIDENCE_PATH",),
        ),
        Case(
            "bad-old-words",
            "坏样本·旧结论词",
            old_words,
            expected_codes=("E_OLD_WORD",),
        ),
        Case(
            "bad-duplicate-source",
            "坏样本·重复状态源",
            good_rows(),
            expected_codes=("E_DUP_SOURCE",),
            copy_ledger=True,
        ),
    ]

    print("verity 自测")
    print(f"检查器：{CHECKER}")
    passed = 0
    failures: list[str] = []

    with tempfile.TemporaryDirectory(prefix="verity-selftest-") as temp:
        root = Path(temp)
        for case in cases:
            case_dir = build_case(root, case)
            process = run_checker(case_dir)
            output = process.stdout + process.stderr

            if case.should_pass:
                ok = process.returncode == 0 and "结论=通过" in process.stdout
                detail = f"退出 {process.returncode}，未给出通过摘要"
            else:
                hit = all(code in output for code in case.expected_codes)
                ok = process.returncode != 0 and hit
                detail = (
                    f"退出 {process.returncode}，"
                    f"{'命中 ' if hit else '未命中 '}{'/'.join(case.expected_codes)}"
                )

            if ok:
                passed += 1
                print(f"[PASS] {case.label}：{detail if not case.should_pass else '退出 0，结论=通过'}")
            else:
                print(f"[FAIL] {case.label}：{detail}")
                failures.append(case.label)
                for line in output.splitlines():
                    print(f"       {line}")

        v1_cases = make_v1_cases(root)
        for label, ledger, expected in v1_cases:
            process = run_checker(ledger.parent)
            output = process.stdout + process.stderr
            if expected:
                hit = expected in output
                ok = process.returncode != 0 and hit
                detail = f"退出 {process.returncode}，{'命中 ' if hit else '未命中 '}{expected}"
            else:
                ok = process.returncode == 0
                detail = f"退出 {process.returncode}，未交付账本带欠账表按结构合规放行"
            if ok:
                passed += 1
                print(f"[PASS] {label}：{detail}")
            else:
                print(f"[FAIL] {label}：{detail}")
                failures.append(label)
                for line in output.splitlines():
                    print(f"       {line}")
        # 复核会话核验：临时目录造两个会话，真 id 通过、伪造 id 失败。
        reviewer_sessions = root / "reviewer-sessions"
        reviewer_real = check_reviewer.build_selftest_case(
            root,
            "reviewer-real",
            "verifier-selftest-real",
            sessions_root=reviewer_sessions,
        )
        reviewer_forged = check_reviewer.build_selftest_case(
            root,
            "reviewer-forged",
            "verifier-selftest-forged",
            create_session=False,
            sessions_root=reviewer_sessions,
        )
        reviewer_cases = [
            ("reviewer-real", reviewer_real, 0, ""),
            ("reviewer-forged", reviewer_forged, 1, "没有同名会话目录"),
        ]
        for label, ledger_path, expected_code, expected_text in reviewer_cases:
            process = subprocess.run(
                [
                    sys.executable,
                    str(REVIEWER),
                    "--ledger",
                    str(ledger_path),
                    "--sessions-root",
                    str(reviewer_sessions),
                    "--project-key",
                    "verity",
                ],
                text=True,
                capture_output=True,
                check=False,
            )
            output = process.stdout + process.stderr
            hit = expected_text in output if expected_text else True
            ok = process.returncode == expected_code and hit
            if ok:
                passed += 1
                print(
                    f"[PASS] {label}：退出 {process.returncode}，"
                    + ("四项核验通过" if expected_code == 0 else "命中伪造会话")
                )
            else:
                print(f"[FAIL] {label}：期望退出 {expected_code}，实际 {process.returncode}")
                failures.append(label)
                for line in output.splitlines():
                    print(f"       {line}")

        # 批次计划状态机：单独跑 25 个转换用例，失败时把它的输出带出来。
        plan_process = subprocess.run(
            [sys.executable, str(Path(__file__).resolve().parent / "plan_selftest.py")],
            text=True,
            capture_output=True,
            check=False,
        )
        plan_ok = plan_process.returncode == 0
        plan_output = (plan_process.stdout + plan_process.stderr).strip().splitlines()

        # 发布扫描：真凭据、误报规则和目录排除各留回归样本。
        scan_results = check_scan(root)
        total = len(cases) + len(v1_cases) + len(reviewer_cases) + 1 + len(scan_results)
        for label, ok, detail in scan_results:
            if ok:
                passed += 1
                print(f"[PASS] {label}：{detail}")
            else:
                failures.append(label)
                print(f"[FAIL] {label}：{detail}")

        if plan_ok:
            passed += 1
            print("[PASS] plan-machine：25/25 转换")
        else:
            failures.append("plan-machine")
            print("[FAIL] plan-machine：批次计划状态机自测失败")
            for line in plan_output[-25:]:
                print(f"       {line}")

        scope_ok, scope_detail = check_scope_parser()
        total += 1
        if scope_ok:
            passed += 1
            print(f"[PASS] scope-multi-path：{scope_detail}")
        else:
            failures.append("scope-multi-path")
            print(f"[FAIL] scope-multi-path：{scope_detail}")
        tracked_ok, tracked_detail = check_manifest_require_tracked()
        total += 1
        if tracked_ok:
            passed += 1
            print(f"[PASS] manifest-require-tracked：{tracked_detail}")
        else:
            failures.append("manifest-require-tracked")
            print(f"[FAIL] manifest-require-tracked：{tracked_detail}")
        print(f"结果：{passed}/{total} 通过")
    if failures:
        print("未通过的样本：" + "、".join(failures), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
