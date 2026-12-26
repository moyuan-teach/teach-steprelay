"""按章节运行本地练习，完整验收沿用 verify.py 的评分和报告。"""
import argparse
from importlib.util import find_spec
import os
from pathlib import Path
import subprocess
import sys

import verify

ROOT = Path(__file__).resolve().parent.parent
CHAPTERS = (
    ("执行契约与预算", "src/contracts.py",
     "schema_validation or explicit_state_machine",
     "核对任务约束与状态枚举，检查执行前需要满足的条件。"),
    ("参数与角色授权", "src/registry.py",
     "schema_validation or unauthorized_role or owner_scope",
     "核对调用者、资源归属与参数声明，确认拒绝发生在执行之前。"),
    ("状态与幂等记录", "src/state_machine.py",
     "explicit_state_machine or idempotent_replay or cancel_tombstone or budget_guard_terminates",
     "对照首次调用、重复调用和取消后的台账变化。"),
    ("重试与熔断降级", "src/executor.py",
     "retry_with or circuit_breaker",
     "分别观察短暂故障、连续失败和恢复探测的调用次数。"),
    ("回放与质量评测", "src/executor.py · src/evaluator.py",
     "replay_log or golden_evaluator",
     "核对事件顺序，并区分单次延迟与一组样本的分位数。"),
    ("验收与交付报告", "verify.py",
     "verify_script",
     "查看报告字段和通过条件。报告格式通过后仍需全量验收。"),
    ("审批与任务恢复", "src/approval.py",
     "hitl_approval",
     "核对审批前后参数是否一致，观察过期与重复恢复的结果。"),
    ("故障与灰度发布", "src/chaos_sla.py",
     "chaos_fault or canary_rollout",
     "比较正常、超时和重试放大时的发布决定。"),
)
# 评分维度会跨章，按原报告的 ID 查询复习范围。
REVIEW = {
    "schema-rbac-guard": ("授权与参数", "02"),
    "state-machine-idempotency": ("状态与审批", "03、07、08"),
    "retry-circuit-replay": ("重试与回放", "04、05"),
    "golden-evaluation": ("评测与发布", "05、06、08"),
}
STEPS = [str(i) for i in range(1, len(CHAPTERS) + 1)] + ["all"]


def show_report(target):
    name = "verification-report.json" if target == "starter" else "verification-report.reference.json"
    report = verify.run_verification(ROOT / name, target=target)
    state = "通过" if report["passed"] else "未通过"
    print(f"\n  验收{state}    {report['score']:g} / 100 分    {report['passed_tests']}/{report['total_tests']} 项通过")
    retry = None
    for row in report["rubric_results"]:
        title, chapters = REVIEW.get(row["id"], (row["id"], ""))
        if not row["passed"] and not retry and chapters:
            retry = int(chapters.split("、")[0])
        passed, total = row["passed_tests"], row["total_tests"]
        bar = round(12 * passed / total) if total else 0
        status = "通过" if row["passed"] else "复查" if total else "缺项"
        print(f"  {status}  {'█' * bar}{'░' * (12 - bar)}  {passed:2}/{total:<2}  {title}  {chapters}")
    print(f"\n  {name}  ·  行末为对应章号")
    if report["collected_tests"] < report["expected_min_tests"]:
        print("  测试未完整运行，请查看报告中的 stdout_tail 排查环境或导入错误。")
    elif not report["passed"] and retry:
        print(f"  从首个待复查维度开始  python3 starter/guide.py {retry} --target {target}")
        print("  可按右侧章号逐项排查。若报 NotImplementedError，请先补齐相关 TODO。")
    return 0 if report["passed"] else 1


def check(chapter, target):
    title, path, selector, hint = CHAPTERS[chapter - 1]
    print(f"\n  {chapter:02}  {title}  ·  {target}/{path}\n  {hint}\n", flush=True)
    if chapter == 1 and target == "starter":
        from src.contracts import ExecutionBudget, ExecutionState

        budget = ExecutionBudget()
        budget.validate()
        print(f"预置契约已加载 · {len(ExecutionState)} 种状态 · {budget.max_steps} 步 · {budget.max_tokens} 个令牌")
        return 0
    env = dict(os.environ, MOYUAN_TEST_TARGET=target)
    env.pop("MOYUAN_IN_VERIFY", None)
    env.pop(verify.PROJECT_SLUG.upper().replace("-", "_") + "_SRC_DIR", None)
    cmd = [sys.executable, "-m", "pytest", f"tests/{verify.TEST_FILENAME}", "-k", selector, "-xq", "--tb=short"]
    return subprocess.run(cmd, cwd=ROOT, env=env).returncode


def main():
    parser = argparse.ArgumentParser(description="Controlled Agent · 运行单章测试或完整验收")
    parser.add_argument("step", nargs="?", choices=STEPS, type=lambda s: s.lstrip("0"))
    parser.add_argument("--target", choices=["starter", "reference"], default="starter")
    args = parser.parse_args()
    print(f"\n  Controlled Agent    /    {args.target}\n  工具请求 → 权限校验 → 状态与预算 → 审批 → 执行与回放")
    if not (ROOT / args.target).is_dir() or not (ROOT / "tests" / verify.TEST_FILENAME).is_file():
        parser.error(f"请确认同一项目下包含 {args.target}/ 和 tests/。学员包请选择 starter。")
    step = args.step
    if not step:
        print(f"\n  章节  学习目标        代码位置（{args.target}/）")
        for i, (title, path, _, _) in enumerate(CHAPTERS, 1):
            print(f"   {i:02}   {title}    {path}")
        suffix = " --target reference" if args.target == "reference" else ""
        print(f"\n  python3 starter/guide.py 2{suffix}    检查第 2 章")
        print(f"  python3 starter/guide.py all{suffix}  完整验收并写入报告")
        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            return 0
        try:
            step = input("\n  选择 1–8 或 all，回车退出 › ").strip()
        except (EOFError, KeyboardInterrupt):
            return 0
        if not step:
            return 0
        step = step.lstrip("0")
        if step not in STEPS:
            parser.error("请输入 1 至 8 的章号或 all。")
    if find_spec("pytest") is None:
        parser.error("当前环境缺少 pytest，请使用 python3 -m pip install pytest 安装。")
    if step == "all":
        return show_report(args.target)
    result = check(int(step), args.target)
    print("\n  单章检查通过，请在交付前运行 all。" if not result else "\n  请从首个报错位置开始复查，然后重跑本章。")
    return result


if __name__ == "__main__":
    raise SystemExit(main())
