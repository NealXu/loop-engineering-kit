# 目标：Boot 在 Super Agent 上跑通「红基线 + 新增失败拦截」的批量单元

状态：可执行。D1–D3 已按推荐值预置为默认；改答案只改默认，不改阶段结构。
复核时间 2026-12-12，仓库 A HEAD `3d0c39e`，工作树干净。

## 终态（Definition of Done）

1. preflight 的基线由 program 声明决定，等于仓库已有门禁 `pnpm check`，不再是 unit
   checks 的并集。
2. 在已记录的红基线上：只命中已记录失败的单元可放行；引入任何新失败的单元仍判 FAIL。
3. 至少 2 个真实单元 `verified`，每个绑定 commit SHA，并在该 SHA 的干净工作树重跑通过。
4. 全程无放宽断言、无 merge 到 master、无部署、无 push。

## 事实基线（已核实，不重新调研）

- 仓库 A `D:\Codes\innovation\loop-engineering-kit`：HEAD `3d0c39e`，工作树干净，
  `python -m unittest discover -s tests -q` → 176 tests OK。
- 仓库 B `D:\Codes\innovation\super-agent`：`codex/agent-07` @ `d37c14b`；主工作树有
  他人未提交改动，**不得触碰**。
- 已存在分支：`boot/sa-autodev-04` @ `48bbb43`（verified，未合并）、
  `boot/sa-rel-03` @ `d37c14b`（BLOCKED）。
- preflight 记录 `boot/state/super-agent-boot-01/preflight.json`：
  `verdict=FAIL`，`waived=false`，`failed_checks=[deployment-tests, autodev-tests]`。
- 失败构成：`tests/deployment.test.ts` 两例因 `artifacts/releases` 已到 `0.1.24`
  而本分支 `0.1.13`；`tests/dsh-goal-runtime.test.ts` 一例因缺 `DEEPSEEK_API_KEY`；
  `autodev-tests` 那例是配置缺陷——unit 自己新建的测试文件在 base 上不存在。

## 决策门（不回答按默认执行）

| ID | 问题 | 默认 | 只影响 |
|---|---|---|---|
| D1 | `artifacts/releases` 是全局唯一已验收归档，还是按分支隔离 | 全局唯一；本分支不参与版本竞争，把倒挂登记为已记录红项 | S2 豁免理由的措辞 |
| D2 | `DEEPSEEK_API_KEY` 配置还是显式 skip | 显式 skip 并留记录，凭证不进无人值守流程 | S2 红项数量（2 或 3） |
| D3 | 是否 push `3d0c39e` 及后续提交 | 先不 push，S3 有 verified 后再一起推 | 仅推送时机 |

## S1 修正基线定义

### 改动

- `boot/boot.py` 增加 `program_preflight_steps(program)`：program 声明了
  `preflight_prepare` 或 `preflight_checks` 时用声明，否则回退 `program_steps(program)`。
- 让 `run_preflight`、`preflight_covers_program`、`ensure_preflight` 统一走该函数，
  使 fingerprint 随声明变化。
- `boot/programs/super-agent-boot-01/program.json` 增加：

  ```json
  "preflight_prepare": [
    { "name": "install", "argv": ["pnpm", "install", "--offline", "--frozen-lockfile"] }
  ],
  "preflight_checks": [
    { "name": "repo-check", "argv": ["pnpm", "check"] }
  ]
  ```

- `tests/test_boot.py` 补三个用例：声明存在时用声明；未声明时用并集；fingerprint 随声明变化。

### 命令

```powershell
cd D:\Codes\innovation\loop-engineering-kit
py -3 -m unittest discover -s tests -q
py -3 boot\boot.py preflight --program super-agent-boot-01 --timeout 900
```

### 退出条件

- 全域 ≥176 测试通过，新增用例在内。
- preflight 输出不再出现 `No test files found`；`failed_checks` 只剩仓库真实门禁的失败。
- `git status` 只包含预期改动。

### 失败升级

- 回退逻辑破坏向后兼容（未声明 program 行为变化）→ 立即 STOP，报告受影响的 program。
- 同一修复两次后仍出现 unit 新建文件被当成基线 → 标记 BLOCKED，附 `preflight.json` 片段。

## S2 采集并证明红基线有效

### 命令

```powershell
cd D:\Codes\innovation\loop-engineering-kit
py -3 boot\boot.py preflight --program super-agent-boot-01 --timeout 2400 `
  --allow-red-baseline --reason "known red at d37c14b: 2x release-version drift in tests/deployment.test.ts (accepted 0.1.24 vs package 0.1.13); 1x missing DEEPSEEK_API_KEY in tests/dsh-goal-runtime.test.ts"
```

### 验证

```powershell
$env:PYTHONIOENCODING='utf-8'
py -3 -c "import json,pathlib; d=json.loads(pathlib.Path(r'boot/state/super-agent-boot-01/preflight.json').read_text(encoding='utf-8')); print(d['verdict'], d['waived'], len(d['failed_cases'])); print(*(d['failed_cases']), sep=chr(10))"
```

负向演示（证明新失败仍被拦），使用独立 program，避免污染主 program：

```powershell
py -3 boot\boot.py init --name boot-neg --repo D:\Codes\innovation\super-agent --base-ref codex/agent-07
py -3 boot\boot.py add --program boot-neg --spec boot\programs\boot-neg\units\NEG-01.json
py -3 boot\boot.py gate --program boot-neg --unit NEG-01
```

`NEG-01.json` 声明 `checks` 包含一条已记录红项与一条必然失败的
`["node","-e","process.exit(1)"]`；预期 gate `FAIL`，`reason=check_failed:deliberate`。

### 退出条件

- `preflight.json`：`verdict=FAIL`、`waived=true`、`waived_reason` 逐条写出失败名、
  `failed_cases` 覆盖已知红项。
- 正向：只命中已知红项的 unit，gate 通过并在 gate.json 标注
  `pre-existing failure(s) excluded`。
- 负向：额外失败使 gate `FAIL`，且未提交。

### 失败升级

- `waiver_refused=true` → 不得强行豁免；先给该 check 配 `failure_pattern`，再重采。
- 无法把失败归到具体用例（只剩 `output-sha256:` 之类）→ 停止，先修解析或加 pattern。
- 负向演示没有失败 → 说明拦截逻辑失效，STOP 并报告，不得继续 S3。

## S3 真实单元批量（mode=stack，不合并）

### 选单元规则

- 3–5 个，`write_scope` 互不重叠，禁止同一文件并行。
- 来源优先级：`docs/work-items/BACKLOG.md` 中依赖已满足的 ready/scoped 项 >
  本轮已证实的真实缺陷（发布倒挂、凭证缺失以外的）> 其他。
- 不接受为凑数而造的改动；无法凑够 3 个就交付 2 个并说明原因。

### 命令

```powershell
cd D:\Codes\innovation\loop-engineering-kit
py -3 boot\boot.py add --program super-agent-boot-01 --spec <unit.json>
py -3 boot\boot.py run --program super-agent-boot-01 --max 1 --worker manual
py -3 boot\boot.py report --program super-agent-boot-01 --out boot\state\super-agent-boot-01\report.md
```

（`--worker codex` 仅在 manual 路径已证明可用、且单测耗时可控时启用。）

### 退出条件

- 每个单元都有 commit、`gate.json`、`verify.json`，状态属于 `verified` 或 `needs_human`。
- ≥2 个 `verified`，且每个 `verify.json` 的 `commit` 等于 `gate.json` 的 `commit`，
  `independent=true`。
- `report.md` 的 Attention 区与 program 状态一致。

### 失败升级

- 单元越界写 → gate `FAIL`，不提交；不得改 `write_scope` 迁就。
- 同一单元两次同指纹失败 → `blocked`，停止该单元，进入下一单元。
- `verify` 与 `gate` 结论不一致 → 视为可复现性缺陷，STOP 并优先排查。
- 任何一次为通过而放宽断言 → 整批 STOP，作废该单元。

## 全局停机与预算

- S1 最多 2 轮修复；S2 最多 1 次采集 + 1 次重采；S3 每单元最多 2 次 attempt。
- 总墙钟预算 3 小时；超时即停，输出已完成部分与剩余项。
- 同一失败指纹重复且 commit 未变 → 停，不消耗剩余预算。

## 验收口径

- 完成必须绑定 commit SHA 与可复现命令；不接受"测试通过""已实现"。
- `BLOCKED` 必须附证据与一个明确问题；不得用 skip 掩盖仓库缺陷。
- 不修改他人未提交改动；不合并 master、不部署、不删数据、不 push。
- 每阶段结束输出：改了什么、命令、输出、剩余风险。

## 不在本目标范围

租约回收与失败指纹停机、预算/超时、`mode: full` 自动合并、PR head 绑定、程序级 ledger、
L3 审批桥接、内置 kit 升级与 `AUTODEV-02` 重放。等 S3 有数据后单独立目标。
