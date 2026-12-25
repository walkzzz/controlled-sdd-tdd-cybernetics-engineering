#!/usr/bin/env python3
"""追溯检查：工件 ID、规格—任务—测试映射、变更范围是否越界。

用法:
  python3 check_traceability.py --state assets/state.json [--changed a,b,c] [--ids REQ-1,TASK-1]
"""
import argparse, json, re, sys

ID_RE = re.compile(r"\b(REQ|DR|ADR|TASK|TEST|RISK|CR|INC)-\d+\b")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--state")
    ap.add_argument("--changed", default="")
    ap.add_argument("--ids", default="")
    args = ap.parse_args()

    problems = []
    ids = set(i.strip() for i in args.ids.split(",") if i.strip())

    if args.state:
        try:
            with open(args.state, encoding="utf-8") as f:
                state = json.load(f)
        except Exception as e:
            print(f"FAIL: 无法读取 state.json: {e}")
            return 2
        for key in ("task_id", "stage", "tier", "gates"):
            if key not in state:
                problems.append(f"state.json 缺字段: {key}")
        spec_ids = state.get("spec_ids") or []
        if not spec_ids:
            problems.append("state.json 未映射任何规格 ID（spec_ids 为空）")
        if state.get("task_id") and not spec_ids:
            problems.append(f"任务 {state['task_id']} 没有规格映射，不得开工")
        if state.get("stage") == "INIT":
            problems.append("状态仍为 INIT：未完成 DISCOVER/SPECIFY，不得作为门禁有效证据")
        for g in ("G0", "G1", "G2"):
            if str(state.get("gates", {}).get(g, "")).strip().lower() not in ("pass", "passed", "approved"):
                problems.append(f"前置控制门 {g} 未通过")
        allowed = set(state.get("allowed_paths") or [])
        forbidden = set(state.get("forbidden_paths") or [])
        # '.' 或 './' 视为全仓放行（不等于未授权）
        allow_all = any(a in (".", "./", "") for a in allowed)
        norm_allowed = {("" if a in (".", "./") else a.rstrip("/")) for a in allowed}
        norm_forbidden = {f.rstrip("/") for f in forbidden}
        changed = [c.strip() for c in args.changed.split(",") if c.strip()]
        for c in changed:
            # 禁止路径优先级最高，任何情况下都不得命中
            if norm_forbidden and any(
                c == f or c.startswith(f + "/") for f in norm_forbidden
            ):
                problems.append(f"越界变更（命中禁止路径）: {c}")
            elif (
                not allow_all
                and norm_allowed
                and not any(c == a or c.startswith(a + "/") for a in norm_allowed)
            ):
                problems.append(f"越界变更（不在授权路径）: {c}")

    for i in ids:
        if not ID_RE.fullmatch(i):
            problems.append(f"ID 形不合规范: {i}（建议 REQ-/DR-/ADR-/TASK-/TEST-/RISK-/CR-/INC- + 数字）")

    if problems:
        print("FAIL")
        for p in problems:
            print(" -", p)
        return 1
    print("PASS: 追溯检查通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
