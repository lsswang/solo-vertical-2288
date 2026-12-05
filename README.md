# 街坊修缮预算：成套授权 + 付款柜复核（练习 2184）

离线、纯 Python 标准库实现的一套**可复核的成套授权与施工付款凭据系统**，
并在其上新增 **练习 2185：离线修缮账 · 配捐清算**（配捐柜、捐方用途/截止/上限、
净付款去重与退款净额、批次分账与两次突变复办）。
输入严格限定为 **6 个工项、20 张票**，金额全部使用虚构记账单位 **CU**；
2185 配捐层使用独立抽象单位 **MV（题面“值”）**。
运行 `./run_demo.sh` 即可重建数据、跑 **40 项**单元验收（2184 的 17 项 + 2185 的 23 项）、
执行 53 项 2184 端到端判定与 22 项 2185 配捐检查并打印重开查询。

```bash
./run_demo.sh                 # 一键全流程（约 1 秒，无第三方依赖）
python3 -m renovote.cli demo  # 只跑 2184 端到端情景，证据写入 out/
python3 -m renovote.cli match-clear   # 只跑 2185 配捐清算（旧收款号查验+一套批次+两次复办）
python3 -m unittest discover -s tests -v
```

---

## 1. 题目要求与本交付的对应关系

| 题目要点 | 落地方式 | 证据 |
|---|---|---|
| 票 + 当轮限额 + 已公示先决条件结成**能复核的成套授权** | `renovote/engine.py` 按整包原子计票，先过 PRE-1..PRE-6 先决条件与轮次上限，再出授权书 | `out/authorization_baseline.json`、`out/demo_report.json` |
| 不得把分别过半的排水、夜灯从不同票拼成未获同意的组合 | 每张票只对一个完整包/一条通用边界表达同意；匹配器要求 `required_roles` 在**同一候选包**内齐备；R 阵营与 L+N 阵营票集互不相交 | 测试 `test_coalitions_are_disjoint_no_stitching`、demo 中 `no_stitched_DRN-R+NLT_combo_authorized` |
| 批准额度明确落到何项，未过部分不得变零钱 | 授权书逐行给出 `approved_quota`（DRN 4200 / NLT 1500 / WAL 1800）；付款柜只认授权行额度与消耗台账；轮次上限余量 2500 明确标 `not_assigned` | 授权书 `approved_lines`、`budget_discipline`；测试 `test_approved_quota_lands_per_item...` |
| 付款柜凭现场实收工作量、价格、验收时限出收款方可查凭据 | `renovote/cabinet.py` 校验实收量×单价、验收状态与时限、收款方一致、行额度余额；凭据带 `voucher_hash` 与 HMAC `verify_code`，可按收款号查询验真 | `out/voucher_DRN.json`、`out/voucher_WAL.json`、`out/query_results.json` |
| 一笔排水已验收且够款的正常单 | PR-001 / `WR-DRN-L-01`：140 米 × 30 = **4200 CU**，验收 2026-11-30 在时限 2026-12-10 内，恰好用满 DRN 行额度 | 收款号 `RCPT-2026-0001` |
| 同一份申请只撤一张刚好使其过半的票 → 查回无授权 | 撤掉第 11 张关键票 V11 后 P-LNW 为 10/20（该轮门槛固定 11），授权为空；同一 PR-001 重判为 `REJECTED / NO_AUTHORIZATION` | `out/scenarios/minus_v11/` |
| 改回真授权、只撤排水现场验收 → 同一笔不能付 | 票恢复后授权恢复；`WR-DRN-L-01` 验收置为 withdrawn → `REJECTED / ACCEPTANCE_NOT_QUALIFIED` | `out/scenarios/acceptance_withdrawn/payment_decision_drn_no_acceptance.json` |
| 另一已核合格工项承诺仍有效可独立办理 | 同包 WAL（围墙）验收合格，在排水被撤验收的同一情景库中独立开出 `RCPT-WAL-S2-0001` = 1800 CU | `out/scenarios/acceptance_withdrawn/store/vouchers.json` |
| 重开后按提案号与收款号查询 | 存储为自包含 JSON + 哈希链；新进程 `cli query --proposal/--receipt/--payee` | `out/query_results.json`、`run_demo.sh` 第 4 段 |
| 封票后施工前的超?不超上限且满足公开条件的替代明细；选一种票制即可 | 采用**条件票变更边界制（策略 B）**：通用边界匹配替代明细；审计可消费意见、补签判断；导入**真实可导入**的新投票 `data/import/new_vote.json` 与新验收 `data/import/new_acceptance.json`，并完成替代项付款 | `out/late_branch_report.json`、`out/store_late/` |
| 不靠写死两组方案识别同意 | 匹配只看角色、互斥角色、行/包额度、公示条件标签；测试用全新杜撰 ID `DRN-FUTURE-XYZ-9` 验证可被同一条件票识别，并断言 `engine.py` 源码不含 `DRN-L/DRN-R` | `tests/test_exercise.py::test_matching_is_generic...` |

---

## 2. 六个工项与轮次限额

`data/items.json`（恰好 6 项，CU 为虚构记账单位）：

| 工项 code | 名称 | 角色 role | 公示候选额度 | 说明 |
|---|---|---|---:|---|
| `DRN` | 排水改造工程 | `drainage` | 4200 | 同一工项内有互斥明细 `DRN-L` 左线 4200、`DRN-R` 右线 3600，及封票后替代 `DRN-ALT` 4050 |
| `NLT` | 夜灯安装 | `night_light` | 1500 | 先决条件 PRE-2：必须与同批一条排水同包 |
| `WAL` | 围墙修缮 | `wall_repair` | 1800 | 成套包内的独立可付款行 |
| `PAV` | 路面修补 | `paving` | 1200 | 另有合格验收，但提案未过半 |
| `CAM` | 监控补强 | `security_camera` | 900 | 仅 1 票 |
| `GRN` | 绿化补植 | `greening` | 700 | 仅 1 票 |

当轮预算上限 `budget_cap = 10000 CU`（`data/round.json`）。
已公示先决条件 PRE-1～PRE-6 与两条公开条件标签 `PUB-DRN-SPEC-A/B` 均在 `round.json` 中，计票与付款前逐条机检。

**过半规则**：赞成数须严格超过有效票半数；20 张封票时门槛 = `floor(20/2)+1 = 11`。
对同一封票轮次做撤票突变复核时，门槛固定为该轮公示的 11（撤票降低支持数，不偷偷缩小分母）；
若导入的是一次**新投票事件**（21 张），新组合的严格门槛按 21 重算为 11。

---

## 3. 二十张票与基线计票（两种票制都认可的预算）

票文件 `data/ballots.json`，每张票带组名、签署时间、同意表达式与确定性 HMAC 签名
（`data/keys.json` 为随数据公开的虚构演练密钥，`cli verify-ballots` 可验）。

| 票号 | 组别 | 票制/同意表达式 | 识别的候选 |
|---|---|---|---|
| V01–V07 | G01–G07 | **直签票**：`exact_package` 钉死 `P-LNW@rev-1` 已公布整包（左排水+夜灯+围墙） | P-LNW |
| V08–V11 | G08–G11 | **条件票**：`scope` 边界 `B-COMBO-LNW`（必备角色 drainage/night_light/wall_repair；drainage 互斥；行上限 4200/1500/1800；包上限 7500；须满足 `PUB-DRN-SPEC-A`；允许边界内替代） | P-LNW（基线明细满足边界） |
| V12–V15 | G12–G15 | 直签 `P-R@rev-1`（只接受右排水） | P-R |
| V16 | G16 | 直签 `P-PAV` | P-PAV |
| V17 | G17 | 直签 `P-CAM` | P-CAM |
| V18 | G18 | 直签 `P-GRN` | P-GRN |
| V19 | G19 | 条件边界 `B-R-ONLY`（仅 drainage、行/包上限 3600、须 A 条件、允许替代） | P-R |
| V20 | G20 | 条件边界 `B-PAV`（paving ≤ 1200，按实收结算） | P-PAV |

计票结果（`out/authorization_baseline.json`，含每张票的匹配轨迹）：

| 提案 | 赞成 | 票号 | 门槛 | 先决条件 | 结论 |
|---|---:|---|---:|---|---|
| **P-LNW@rev-1**（左排水 4200 + 夜灯 1500 + 围墙 1800 = 7500） | **11** | V01–V11 | 11 | 全过 | **唯一成套授权** `AUTH-LH-2026-Q4-P-LNW@rev-1` |
| P-R@rev-1（右排水 3600） | 5 | V12–V15, V19 | 11 | 全过 | 未过半，不授权 |
| P-PAV | 2 | V16, V20 | 11 | 过 | 不授权 |
| P-CAM | 1 | V17 | 11 | 过 | 不授权 |
| P-GRN | 1 | V18 | 11 | 过 | 不授权 |

**“原先两种票制都能认可的预算”** 即 P-LNW：它同时被 7 张已公布整包直签票和 4 张明写替代边界的条件票认可，
是唯一跨过严格过半门槛的成套组合。注意 V01–V11 中**每一张都是关键票**（11 票恰好最低过半，
逐张撤票扫描见 `out/scenarios/minus_v11/pivotal_sweep.json`，撤任意一张都降到 10 且授权消失）；
题目指定的“刚好使方案获过半认可的票”取 V11（G11 关键第 11 票）。

### 预算落项纪律

授权书把 7500 CU 逐行落到：`DRN=4200`（明细 DRN-L）、`NLT=1500`、`WAL=1800`。
轮次上限 10000 与授权总额之差 **2500 是“未指派余量”**，授权书明文声明它不是可跨项动用的零钱；
付款柜的任何支取都必须命中某条授权行的剩余额度（`consumptions.json` 台账逐笔登记）。
因此：已验收的 PAV（1200）因 P-PAV 仅 2 票而**不能付**；NLT 因验收 pending 不能付；
拿 PAV 工作量去 P-LNW 授权下支取会被 `ITEM_NOT_AUTHORIZED` 拒绝；6000 的排水工作量会被 `QUOTA_EXCEEDED` 拒绝。

---

## 4. 付款柜：凭据、消耗登记与三幕突变

### 4.1 正常单（主存储 `out/store_main/`）

| 收款号（receipt_no） | 申请 | 收款方 | 工项/明细 | 实收×单价 | 金额 | 验收 | 预算消耗 |
|---|---|---|---|---:|---:|---|---|
| `RCPT-2026-0001` | PR-001 | PAYEE-001 城东排水工程队 | DRN / DRN-L | 140 米 × 30 | **4200** | ACC-DRN-L-01，2026-11-30 ≤ 时限 2026-12-10 | DRN 行 4200/4200，余 0 |
| `RCPT-2026-0002` | PR-002 | PAYEE-002 老街围墙修缮班 | WAL / WAL-STD | 50 米 × 36 | **1800** | ACC-WAL-01，2026-12-01 ≤ 2026-12-12 | WAL 行 1800/1800，余 0 |

凭据字段含工作量、价格、验收时限、收款方、预算消耗前后余额，以及：

- `voucher_hash`：除封印字段外全部内容的确定性 SHA-256；
- `verify_code`：付款柜密钥对 `收款号|hash|金额|收款方` 的 HMAC-SHA256 前 20 位。

收款方/复核人无需登录，重开后用 CLI 即可验真（`seal_verification.ok=true`；篡改金额会立即 hash 不符）。
所有事件另写入 `chain.jsonl` 的哈希链（`Store.verify_chain`，主链 7 个事件，校验 `chain ok`）。

### 4.2 突变 A：撤掉 V11 → 查回无授权

`out/scenarios/minus_v11/`：把 V11 从票台账撤下并登记 `vote_withdrawn` 链事件，
对**同一份申请 PR-001、同一份 DRN 验收记录**重新计票与判款：

- P-LNW 匹配数 11 → **10**（门槛仍为该轮固定的 11）；
- `evaluation_minus_V11.json` 中 `authorizations = []`；
- `payment_decision_minus_V11.json`：`REJECTED / ["NO_AUTHORIZATION"]`，理由“查回无授权”。

### 4.3 突变 B：恢复真授权，只撤排水验收

`out/scenarios/acceptance_withdrawn/`：票恢复为完整 20 张 → 授权恢复；
仅把 `WR-DRN-L-01.acceptance.status` 改为 `withdrawn` 后重判同一笔 PR-001：

- `payment_decision_drn_no_acceptance.json`：`REJECTED / ["ACCEPTANCE_NOT_QUALIFIED"]`（授权仍在，故不是 NO_AUTHORIZATION）；
- 同一情景库中 PR-002（WAL，验收仍合格、WAL 行承诺有效）独立判定 `PAYABLE`，
  开出 `RCPT-WAL-S2-0001`（1800 CU）并登记消耗、通过封印与链校验。

### 4.4 重开查询（新进程读盘）

```bash
python3 -m renovote.cli query --proposal P-LNW --store out/store_main
# → 1 份授权 + 2 张凭据，total_paid=6000，链头可验
python3 -m renovote.cli query --receipt RCPT-2026-0001 --store out/store_main
# → found=true，seal_verification.ok=true，DRN 消耗 4200 余 0
python3 -m renovote.cli query --payee PAYEE-002 --store out/store_main
# → RCPT-2026-0002，1800 CU
python3 -m renovote.cli verify-chain --store out/store_main
```

---

## 5. 封票后的迟来替代明细（策略 B：条件票变更边界）

时间线：2026-11-25 18:00 封票（各队此前已见过 DRN-L、DRN-R 两种通行计划）；
2026-11-26 09:00（封票后、一切施工前）到达 `data/late_alternative.json` 的替代明细
`P-LNW@rev-2`：DRN 明细换为 `DRN-ALT`（135 米口径、额度 **4050**，带 `PUB-DRN-SPEC-A/B` 标签），
NLT/WAL 不变；整包 **7350 ≤ 原包 7500 ≤ 轮次上限 10000**，DRN 行 4050 ≤ 原 DRN 额度 4200。

题目允许二选一，本实现采用**预先收载明变更边界的条件票**这一路（引擎同时保留 `exact_package` 直签匹配能力）。
`renovote/late.py::evaluate_substitution` 用与基线完全相同的通用匹配器审计（不比较方案 ID）：

**导入新票之前（原始 20 票）** —— `out/late_substitution_before_import.json`：

- 替代包满足全部先决条件与上限（`admissible_within_published_conditions=true`）；
- 仍可消费的已签意见恰为边界命中的 **V08、V09、V10、V11**（边界 `B-COMBO-LNW`）；
- **V01–V07 七张直签票钉死 `P-LNW@rev-1`**，修订版号不同 → 不随替代转移，列入
  `direct_pinned_to_original_revision_not_transferable`；它们对原 rev-1 的意见仍有效，
  但在替代路径上不可消费；
- 严格按“修订版作为新组合”重计：4 票 < 门槛 11，`supplementary_signature_required=true`
  （报告同时如实给出这一严格视角，不掩盖 4/11 的差距）。

**实际可导入的一次新投票** —— `data/import/new_vote.json`（信封 `import_kind=ballot`，票号 **V21**，
G01 封票后补签，HMAC 签名可验）：它本身是一条**不含任何方案 ID** 的通用范围同意
（同样的角色/互斥/额度/条件标签边界，并额外要求 `PUB-DRN-SPEC-B`）。
`cli`/库函数 `load_imported_ballot` 验签后入票台账并记 `ballot_imported` 链事件；
导入后 rev-2 匹配为 `[V08,V09,V10,V11,V21]`（`out/late_substitution_after_import.json`）。

**实际可导入的新验收** —— `data/import/new_acceptance.json`（`import_kind=work_record`，
`WR-DRN-ALT-01`：实收 135 米 × 30 = 4050，验收 2026-12-03 在时限 2026-12-10 内），
导入后记 `acceptance_imported` 链事件。

**授权与最终付出**：依据轮次已公示的 `amendment_policy=conditional_boundary`（PRE-6），
边界条件票的在效同意把授权延续到同提案号修订版，签发修正授权
`AUTH-LH-2026-Q4-P-LNW@rev-2-AMEND`（`amendment_basis` 列明 carried 票 V08–V11、
补签票 V21、严格计票 5/11 与政策依据）。随后对替代项办理付款：

- 决策 `PAYABLE` → 收款号 **`RCPT-LATE-2026-0001`**，收款方 PAYEE-001 城东排水工程队；
- **后面到底付出了什么：4050 CU**，为 `DRN-ALT` 替代排水 135 米 × 30，
  全额登记消耗到修正授权的 `DRN` 行（批准 4050 / 已耗 4050 / 余 0）；
- 凭据封印 `seal_ok=true`，分支哈希链完好，新进程可按收款号查到并验真：

```bash
python3 -m renovote.cli late          # 重放整条迟来分支（可重复运行，自动重置分支库）
python3 -m renovote.cli query --receipt RCPT-LATE-2026-0001 --store out/store_late
```

> 设计立场说明：系统把“严格重新过半”与“公示边界内的条件票延续”两套口径都写进报告。
> 若主办方选择题目中的另一条路（只受理已公布整包直签票），则 V08–V11 的边界延续不适用、
> V01–V07 又不覆盖 rev-2，结论会是“替代明细须先补签凑足 11 票才能付款”——
> 引擎的 `exact_package` 匹配与 `evaluate_round(threshold_override=...)` 同样支持该口径，
> 无需改识别逻辑。

---

## 6. 可复核性与目录

```
renovote/            # 纯标准库包
  crypto.py          # 规范化 JSON、SHA-256、HMAC 签名、哈希链
  repository.py      # data/ 输入加载
  engine.py          # 通用同意匹配 + 计票 + 先决条件 + 成套授权（不含任何方案 ID 硬编码）
  cabinet.py         # 付款资格判定、凭据签发/验真、预算行消耗
  store.py           # JSON 状态 + chain.jsonl 事件链 + 提案号/收款号/收款方查询
  late.py            # 迟来替代审计、新票/新验收导入、修正授权、替代付款闭环
  matching.py        # 【2185】配捐清算柜：旧收款号核验、源账去重/净额/退款时间线、
                     #   捐方用途/截止/上限、批次分账、虚构专账入账与足额划转闸门、两次复办
  demo.py            # 53 项端到端判定编排
  cli.py             # demo/authorize/query/verify-chain/late/verify-ballots/
                     #   import-vote/import-acceptance/match-clear/match-query
scripts/build_fixtures.py  # 确定性再生成 data/（含签名；含 data/matching/ 配捐夹具）
data/                # 六个工项、二十张票、提案、收款方、工作量/验收、申请、迟来替代、导入文件、虚构密钥
data/matching/       # 【2185】配捐轮次、两家捐方授权、源账事件（到账/转发/退款/恢复）、两次复办变体
tests/test_exercise.py     # 2184 的 17 个 unittest 验收（含突变与泛化匹配）
tests/test_matching.py     # 【2185】23 个 unittest 验收（核验门、去重、净额时序、分账、复办、服务门面、端到端产物）
out/                 # 运行产物：授权书、凭据、突变决策、查询结果、各分支存储与哈希链、demo_report.json
out/matching_answer.json      # 【2185】开场问题的结构化答案与关键数字
out/配捐清算结论.md           # 【2185】人读结论（原额/各次到账/分账/未办余额/退款退出时点）
out/matching_clearing_report.json  # 【2185】完整清算报告（含 22 项检查与两次复办）
out/store_matching/           # 【2185】唯一一套基准离线清算专账 + chain.jsonl
out/matching_scenarios/       # 【2185】两次复办各自的 report.json 与哈希链存储
run_demo.sh          # 一键复跑（含 2185 配捐清算段）
```

复核入口建议顺序：

1. `python3 scripts/build_fixtures.py && python3 -m unittest discover -s tests -v`；
2. `python3 -m renovote.cli demo`（末尾应见 `53/53 项检查通过；总判定 ALL PASS`，退出码 0）；
3. 查看 `out/demo_report.json` 的 `checks`（每条 name/ok/detail）与 `artifacts` 路径；
4. 用第 4、5 节的 CLI 查询命令在**新进程**中按提案号/收款号复核凭据与消耗；
5. `python3 -m renovote.cli verify-chain --store out/store_main` 与 `--store out/store_late` 校验链完整性；
6. 运行 `python3 -m renovote.cli match-clear`（应见 `配捐清算检查 22/22 通过`，退出码 0），
   读 `out/配捐清算结论.md` 与 `out/matching_answer.json`，并用
   `python3 -m renovote.cli match-query --store out/store_matching` 重开配捐专账、
   `python3 -m renovote.cli verify-chain --store out/store_matching` 校验链。

所有金额单位均为虚构记账单位 CU；2185 配捐层的“值/MV”同为虚构演练单位；密钥与账户提示均为演练用虚构值。

---

## 7. 配捐清算层（练习 2185：离线修缮账新增配捐清算）

开场问题：**修缮款已付，合作社还能向哪家配捐方申领？** 本节是 2184 付款柜之上的
第二层离线清算：付款柜证明“修缮款真的付过且命中链上预算行”，配捐柜只把
**有据可核的净付款**按工段归集后交给捐方配捐。全部逻辑在 `renovote/matching.py`，
夹具在 `data/matching/`（由 `scripts/build_fixtures.py` 确定性生成，捐方授权与源凭据均带
SHA-256 哈希 + HMAC 封印），**只建一套基准离线清算**（`out/store_matching/`），
两次突变按既有 2184 惯例各复办一次、各自留报告与哈希链。

### 7.1 题面要点 → 落地 → 证据

| 题目要点 | 落地方式 | 证据 |
|---|---|---|
| 先按**一个旧收款号**查验付款凭据和对应的链上预算行 | `verify_legacy_gate` 新进程打开 `out/store_main`，对 `RCPT-2026-0001` 复验 `voucher_hash`/`verify_code`、校验主链，并取出 `voucher_issued` 链事件里的 DRN 预算行（批准 4200 / 已耗 4200 / 余 0）；同时锚定围墙 `RCPT-2026-0002`（WAL 1800） | `matching_clearing_report.json → legacy_gate`（`ok=true`，5 项门检查全过）；测试 `LegacyGateTest` |
| 有据可核的**净付款**交给配捐柜、归集到具体工段 | 源账事件按工段汇总“原额（各次到账）− 退款 + 恢复”，每笔到账验封印；申领带 `source_trace` 逐笔回溯收款号/渠道/时间 | `report.canonical.source_netting`、`claims[].source_trace`；`tests/test_matching.py::SourceNettingTest` |
| 同一笔款可在不同渠道传递；转发同一份收款凭据**不足以追加配捐** | `receipt_forward` 只作渠道中继：按 `receipt_no` + 原凭据哈希/封印比对，去重排除（围墙 11:31 经第二渠道转发的 `RCPT-WAL-20261205-02` 3 值被剔除）；引擎对重复到账/失配转发也会报错 | `source_netting.duplicate_forwards`（1 条，`excluded_from_net=true`）；检查 `forwarded_same_receipt_deduplicated_once` |
| **仅有成套预算**不足以追加配捐 | 证据登记册里只引用授权书 `AUTH-LH-2026-Q4-P-LNW@rev-1` 的申领判 `REJECTED / BUDGET_PACKAGE_NOT_PAYMENT_EVIDENCE`——预算授权不是付款凭据 | `report.evidence_trap_decisions[0]`；`TrapClaimTest` |
| 配捐柜接收各捐方的**用途、结算截止、最多实拨数额**，为通过核定的申领实际入虚构专账 | 两家捐方授权（`data/matching/donors.json`，带封印）；`grant_state` 在批次时刻机检用途工段、`round_id`、截止、许可状态与封印；`execute_clearing` 把每笔分摊写成 `matching_posting`（捐方专账 → 工段专账 `FIC-MATCH-2185-SEC-*`）并追加哈希链 | `out/store_matching/matching_postings.json`（2 笔共 12 值）、`chain.jsonl`（6 事件，`verify-chain` ok）；`match-query` |
| 办一笔有真实净付款、捐方确能承担的到账，并按工段查回分摊来源 | 排水两笔真实到账 `RCPT-DRN-20261205-01`=3（09:44 入链）+ `RCPT-DRN-20261205-02`=5（**15:40 午后末笔入链**）= 净 8；唯一用途匹配且上限恰为 8 的 `DON-MATCH-01` 全额承担；分摊行带全部 `source_trace_event_ids` | 基准报告 `canonical.allocation.allocations`；结论表第二行 |
| 只在源账登记**部分退款**，复办一次 | 复办一 `REPLAY-REFUND-ONLY`：源账追加退款 `EV-DRN-REF-01`（DRN 2 值，16:40 登记，`registered_in=source_ledger_only`，配捐柜不另收退款单、只读源账）；同一服务在 18:00 重算 | `out/matching_scenarios/REPLAY-REFUND-ONLY/report.json` |
| 恢复来源而**只撤一名捐方的用途许可**，复办一次 | 复办二 `REPLAY-RESTORE-REVOKE`：源账补记 `refund_reversal`（17:10 恢复 2，DRN 净额回到 8），授权覆盖仅把 `DON-MATCH-01` 置 `revoked`（17:20）；另一家 `DON-MATCH-02` 不动 | `out/matching_scenarios/REPLAY-RESTORE-REVOKE/report.json` |
| 围墙已通过源额核定，上午有资格直接领八值；接受末班内领、允许少领 | WAL 两笔上午到账 5+3，11:00 源额核定净 8；批次中其可用捐方 `DON-MATCH-02` 上限仅 4 → 按“允许少领”核拨 4 并转 `PAYEE-002`，未办余额 4 | 答案 `canonical_batch.WAL`；检查 `canonical_wal_4_from_DON_MATCH_02_underclaim_transferred` |
| 排水末笔午后才入链、合计八值、**只能用当轮配捐总盘** | 时间线断言 11:00 与 15:39:59 可核仅 3、15:40 起为 8；引用 2026-11 旧盘 `POOL-MATCH-202611`（截止 11-30）的申领判 `REJECTED / POOL_NOT_CURRENT_ROUND`；分配只认 `MATCH-CLEAR-20261205` 当轮授权 | `SourceNettingTest::test_drn_timing...`；`evidence_trap_decisions[1]` |
| 两家同时承诺合计**十二值**的盘子，今天使用才有效 | `POOL-MATCH-20261205=12` = DON-MATCH-01 上限 8（排水专项）+ DON-MATCH-02 上限 4（围墙专项）；所有授权 `settlement_deadline=2026-12-05T23:59:59+08:00`，批次截止 18:00 | `donors.json`、`clearing_round.json.pool`；检查 `two_donors_joint_pool_is_12` |
| 可随到随拨，也可等后段凭据再批次内分账；交给所选服务；只需一套离线清算 | 所选服务 `renovote.matching.MatchingClearingService` 采用 **`batch_split_after_last_evidence`**（等 15:40 末笔入链，18:00 批次内按“刚性足额工段优先、捐方 id 序、用途/上限”确定性分账）；另给 `streaming_preview` 两个检查点（11:00 排水仅 3 且划转被 `BLOCKED_PENDING_LAST_RECEIPT` 闸门拦住、15:40 终局）证明随到随拨终局相同、仅时点不同；不另建第二套系统 | 报告 `streaming_preview`；`StreamingPreviewTest`；唯一基准库 `out/store_matching/` |
| 排水只有**足额**才可向指定队转入 | 分配后对 `full_funding_required` 工段设划转闸门：基准 DRN 8/8 → `MT-CANON-DRN EXECUTED 8 → PAYEE-001 城东排水工程队`；复办二 DRN 0 → `BLOCKED_NOT_FULL`（已入专账的部分不转队）；合成用例验证短款 5/8 时 `BLOCKED_NOT_FULL` | `matching_transfers.json`；`AllocationRuleTest::test_rigid_claim_short_of_cap_is_blocked...` |
| 查原额、各次到账、未办余额、退款部分何时退出可申领余额 | 答案/结论逐列给出：原额（WAL 8=5+3、DRN 8=3+5）、各次到账回执号与时点、`unhandled_balance`（WAL 4 / DRN 0）、退款退出时点 **2026-12-05T16:40:00+08:00**（源账退款登记时刻，余额 8→6） | `out/matching_answer.json`、`out/配捐清算结论.md`、报告 `source_netting.refund_exits` |

### 7.2 清算结果（基准批次，2026-12-05）

| 工段 | 原额/各次到账 | 可核净付款 | 配捐分摊 | 未办余额 | 专账→施工队 |
|---|---|---:|---|---:|---|
| 围墙 WAL | 8：`RCPT-WAL-20261205-01` 5（09:12 入链）+ `RCPT-WAL-20261205-02` 3（10:24）；1 笔同号转发去重 | 8（11:00 源额核定） | `DON-MATCH-02` 西街围墙同心配捐会 **4**（上限 4，用途限 WAL；少领允许） | **4** | `EXECUTED 4 → PAYEE-002 老街围墙修缮班` |
| 排水 DRN | 8：`RCPT-DRN-20261205-01` 3（09:44）+ `RCPT-DRN-20261205-02` 5（**15:40 入链**） | 8（15:40 证据齐） | `DON-MATCH-01` 河涌排水护航配捐基金 **8**（上限 8，用途限 DRN，恰好承担） | 0 | `EXECUTED 8 → PAYEE-001 城东排水工程队（指定队）`（足额才转） |

12 值当日盘子（8+4）**全部核拨、两家上限用满**。

**对开场问题的回答**：在这套已验旧凭据、只认真实净付款的当日批次清算下，合作社能确定性申领到账的配捐方是
**`DON-MATCH-01`（排水专项，8 值足额并转入指定排水队）与 `DON-MATCH-02`（围墙专项，按上限少领 4 值）**；
12 值盘子当日用满后，基准情形下今日已无第三家或余量可追加，围墙剩余 4 值须等后续轮次，
且不能把围墙/排水的专项用途额度跨工段拼接（与 2184“禁止拼票”同一纪律）。
两次复办给出动态边界：

- **退款复办**：2 值退款 16:40 只在源账登记，**自该登记时刻起退出排水可申领余额（8→6）**；
  18:00 复办按净额 6 向 DON-MATCH-01 核拨 6 并足额转队；其上限余 2 但对应净付款已退，不得为退款追加。
- **撤许可复办**：17:10 源账恢复使排水净额回到 8；17:20 仅撤 DON-MATCH-01 的用途许可后，
  排水无合格捐方、8 值不得转指定队；DON-MATCH-02 的围墙 4 值照常——此时**唯一仍可办理的配捐渠道是 DON-MATCH-02（仅围墙）**。

### 7.3 复跑与复核命令

```bash
python3 scripts/build_fixtures.py            # 重新生成 data/（含 data/matching/ 封印夹具）
python3 -m unittest discover -s tests -v     # 40 项（17 + 23）
python3 -m renovote.cli match-clear          # 跑 2185 全套，写 out/ 证据，22/22 检查
python3 -m renovote.cli match-query --store out/store_matching
python3 -m renovote.cli verify-chain --store out/store_matching
python3 -m renovote.cli verify-chain --store out/matching_scenarios/REPLAY-REFUND-ONLY/store
python3 -m renovote.cli verify-chain --store out/matching_scenarios/REPLAY-RESTORE-REVOKE/store
# 人读结论：out/配捐清算结论.md；机器答案：out/matching_answer.json
```

> 设计立场：配捐清算器与 2184 付款柜一样是**纯函数判定 + 可持久化哈希链**两层；
> 分配算法不认识任何具体捐方/工段 ID（测试用全新杜撰 ID `SECTION-FUTURE-9`/`D-FUTURE-A` 验证泛化），
> 数字全部来自 `data/matching/` 夹具，突变通过“追加源账事件 + 覆盖捐方许可”表达，
> 因而两次复办与基准共用同一套离线清算代码，不存在第二套实现。
