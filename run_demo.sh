#!/usr/bin/env bash
# 一键复跑：生成/校验夹具 -> 单元验收 -> 2184 全情景演练 -> 2185 配捐清算 -> 重开查询/导入。
# 仅依赖 Python 3 标准库。用法：./run_demo.sh
set -u
cd "$(dirname "$0")"

mkdir -p out
LOG=out/demo_output.txt
: > "$LOG"

run() {
  printf '\n$ %s\n' "$*" | tee -a "$LOG"
  "$@" 2>&1 | tee -a "$LOG"
  local rc=${PIPESTATUS[0]}
  if [ "$rc" -ne 0 ]; then
    echo "COMMAND FAILED (rc=$rc): $*" | tee -a "$LOG"
    exit "$rc"
  fi
}

echo "== 1/6 重新生成确定性夹具（二十张票 + 六个工项 + 导入文件 + 2185 配捐夹具） ==" | tee -a "$LOG"
run python3 scripts/build_fixtures.py

echo "== 2/6 标准库验收测试（40 项：2184 付款柜 17 项 + 2185 配捐清算 23 项） ==" | tee -a "$LOG"
run python3 -m unittest discover -s tests -v

echo "== 3/6 端到端情景演练（53 项判定，写出 out/ 证据） ==" | tee -a "$LOG"
run python3 -m renovote.cli demo

echo "== 4/6 练习2185 配捐清算：旧收款号查验 + 一套离线批次清算 + 两次复办（22 项检查） ==" | tee -a "$LOG"
run python3 -m renovote.cli match-clear
run python3 -m renovote.cli verify-chain --store out/store_matching
run python3 -m renovote.cli match-query --store out/store_matching
run python3 -m renovote.cli verify-chain --store out/matching_scenarios/REPLAY-REFUND-ONLY/store
run python3 -m renovote.cli verify-chain --store out/matching_scenarios/REPLAY-RESTORE-REVOKE/store

echo "== 5/6 全新进程重开查询：按提案号 / 收款号 / 收款方 / 链校验 ==" | tee -a "$LOG"
run python3 -m renovote.cli query --proposal P-LNW --store out/store_main
run python3 -m renovote.cli query --receipt RCPT-2026-0001 --store out/store_main
run python3 -m renovote.cli query --receipt RCPT-2026-0002 --store out/store_main
run python3 -m renovote.cli query --payee PAYEE-002 --store out/store_main
run python3 -m renovote.cli verify-chain --store out/store_main
run python3 -m renovote.cli query --receipt RCPT-LATE-2026-0001 --store out/store_late
run python3 -m renovote.cli verify-chain --store out/store_late

echo "== 6/6 直接导入新投票与新验收（CLI 导入路径） ==" | tee -a "$LOG"
rm -rf out/store_imports
run python3 -m renovote.cli import-vote --file data/import/new_vote.json --store out/store_imports
run python3 -m renovote.cli import-acceptance --file data/import/new_acceptance.json --store out/store_imports
run python3 -m renovote.cli verify-chain --store out/store_imports

echo "" | tee -a "$LOG"
echo "全部完成。完整日志：$LOG" | tee -a "$LOG"
echo "关键报告：out/demo_report.json、out/authorization_baseline.json、out/late_branch_report.json" | tee -a "$LOG"
echo "配捐清算：out/matching_answer.json、out/matching_clearing_report.json、out/配捐清算结论.md、out/store_matching/" | tee -a "$LOG"
