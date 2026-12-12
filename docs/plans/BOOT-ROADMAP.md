# Boot Roadmap — 从单任务门禁到无人值守生产线

状态：Wave 1 已实现并在 Super Agent 上真实跑通一次。
对照：pstack 的 `Orchestrate` / `Autopilot-stack` 能力。
本项目定位不变：**只做 Worker 侧的证据门禁，不做模型运行时。**

## 1. 已验证的能力（本次真实运行）

program `super-agent-boot-01`，repo `D:\Codes\innovation\super-agent`，
base `codex/agent-07@d37c14b`。

| 能力 | 实现 | 本次证据 |
|---|---|---|
| 隔离工作树 | `boot worktree` | `super-agent-wt/sa-autodev-04`，独立分支 |
| Worker 分派 | `boot dispatch --worker codex\|claude\|manual` | 使用 manual，prompt 落盘 `runs/<unit>/attempt-1/prompt.md` |
| 范围检查 | `write_scope` / `forbidden` | out-of-scope 路径直接判 FAIL，不提交 |
| 提交绑定 | gate 自动提交并记录 SHA | `48bbb430` |
| 确定性门禁 | `prepare` + `checks`，逐条记录退出码与耗时 | typecheck 0，专项测试 0 |
| 独立复验 | `boot verify` 在**该 SHA 的干净工作树**重跑 | verify PASS，与 gate 分离 |
| 带证据阻塞 | `BLOCKED.md` → `needs_human` | `SA-REL-03` 升级给人，不猜 |
| 报告 | `boot report` | Attention 区列出待人工项 |

本次同时证实了三个**真实环境问题**，它们不是 Boot 的缺陷，而是 Super Agent
当前的阻塞项：

1. `artifacts/releases` 已含 `0.1.16`/`0.1.17`（今日 15:38/15:50），本分支
   `package.json` 仍是 `0.1.13`，`ci-smoke` 因版本倒挂失败。
2. `tests/dsh-goal-runtime.test.ts` 需要 `DEEPSEEK_API_KEY`，未设置时失败。
3. 全量 `pnpm check` 因此为红：1199 个测试中 3 失败。

结论：**Super Agent 当前不具备无人值守批量运行的前置条件。** 必须先做
preflight（见 §4），否则任何 Boot 批次都会把一个本来就红的基线当成 Worker
的失败。

## 2. Wave 1 —— 已交付（本次）

| ID | 内容 | 文件 | 状态 |
|---|---|---|---|
| W1-1 | program 账本、租约锁、原子写 | `boot/boot.py` | done |
| W1-2 | worktree 创建与 `prepare` | `boot/boot.py` | done |
| W1-3 | worker 适配 codex / claude / manual | `boot/boot.py` | done |
| W1-4 | 范围检查 + 自动提交 + SHA 绑定 | `boot/boot.py` | done |
| W1-5 | 独立复验工作树 | `boot/boot.py` | done |
| W1-6 | BLOCKED → needs_human | `boot/boot.py` | done |
| W1-7 | Markdown 报告与 Attention 区 | `boot/boot.py` | done |
| W1-8 | Super Agent program 与两个真实 unit | `boot/programs/super-agent-boot-01/` | done |

验收：`SA-AUTODEV-04` 在 `48bbb430` 上 gate PASS + 独立 verify PASS；
`SA-REL-03` 以证据升级。两条路径都真实发生过。

## 3. Wave 2 —— 规模化前必须补（按优先级）

### W2-1 程序级 preflight（最高优先级）—— 已实现（2026-12-12）

现在每个 unit 各自跑 checks，但**没有任何步骤在派发前确认仓库基线是绿的**。
本次运行因此把两个预存失败算进了单元成本。

- 文件：`boot/boot.py` 新增 `preflight` 子命令；`run` / `dispatch` / `gate` /
  `verify` 在动作前统一过基线闸。
- 行为：在 base_ref 的干净 worktree 上执行 `prepare` 与 `checks` 的超集
  （通常是 `pnpm check`），把结果写入 `program/preflight.json`。
- 验收：基线非绿时 `run` 拒绝派发，退出码 2，并打印失败用例名。
- 风险：全量检查慢（本次 550s）。允许 `--allow-red-baseline` 显式豁免，
  但必须在报告里标红。

**实现与验证（2026-12-12）**

- `preflight` 在 `base_ref` 的干净 detached worktree 上执行所有 unit 的
  `prepare` / `checks` 并集，结果写入 `boot/state/<program>/preflight.json`，
  临时工作树采集后删除。`run` / `dispatch` 复用 repo + commit + 每个 unit 的
  prepare/check 指纹都匹配的基线；`base_ref` 移动后旧基线自动失效并重采。
  干净且没有额外提交的 worktree 会被重置到新 base；有未提交改动或已有提交时
  Boot 拒绝执行，要求人工处理，不丢弃工作。
- `preflight` 与 `run` 在基线非绿时以退出码 2 结束并打印失败用例名；
  `--allow-red-baseline` 显式豁免，但必须同时给 `--reason`，原因写入
  `waived_reason` 并由 `report` 显示。
- **没有可用测试证据的基线不可豁免**：`prepare` 失败，或 check 以
  124/126/127（超时 / 无法执行 / 缺工具）退出时，豁免会被拒绝并记录
  `waiver_refused`，避免把一个坏环境算到 unit 头上，也避免“每次 gate 都
  超时”被当成预存失败。
- `gate` 与 `verify` 只在基线为 `ok`（绿或已豁免，且 repo/commit/检查集全部
  匹配）时执行；没有可用基线时直接拒绝（退出码 2），写入
  `attribution_trusted: false` 和空的新失败列表，不会借旧基线放过本次改动，
  也不会把预存失败算到本次。`verify` 还冻结 gate 消费过的基线摘要，gate 之后
  基线被改动即拒绝。
- 失败对比使用「检查名 + argv + failure_pattern + 退出码」作检查身份，失败
  身份是**失败用例标签的多重集**：基线已有的标签且本次出现次数不超过基线，
  才算 `pre_existing`；新增用例、同一标签多出现一次、退出码变化、超时
  （124）或工具缺失（126/127）都算新失败。标签提取读取未截断输出（2 MB
  上限；超限时记录 `output_clipped` 并让该 check 的失败一律按新失败处理，
  不会因中间被截掉而放过），并归一化工作树路径、系统临时目录（含
  `pytest-*` 与 `mktemp` 随机目录名）、ANSI、标签耗时与路径分隔符；临时目录
  只在**路径段**位置归一化，`FAIL: tmpdir_create` 这类用例标识符保持原样，不
  会被同前缀的另一个用例抵消；Go 包级 `FAIL pkg 0.12s` 汇总不算失败用例，
  mocha `N)` 失败头算失败用例。这样正常的 vitest/Node 耗时标签不会每次都
  被当成新失败。
- 明确边界：同一失败用例的断言细节变化不改变判定（失败指纹细化属于 W2-2）；
  自定义 runner 可用 `failure_pattern` 覆盖；同一 check 同时有可识别与不可
  识别失败行时，未识别的新失败存在漏判（已知残余）。这是 W2-1 用「用例是否
  新失败」换取低误报的取舍，已写进 README 与测试。
- 回归测试：`tests/test_boot.py`（55 项），覆盖预存失败豁免、干净基线抓新
  失败、红灯基线不掩盖新增失败、Jest `●`/`*`、Node `✖`、mocha `N)` 标签、
  同文件新增用例、>20 KB 与 >2 MB 截断输出、耗时/临时目录归一化（同前缀
  不同用例名、路径形状用例名、`[5s]`/`[10s]` 及复合方括号参数都不互相抵消、
  括号外的耗时尾注仍归一化）、退出码/
  超时/工具缺失/负信号变化、无可识别失败用例的基线不可豁免、标签多重集重复、
  失败顺序变化、通过输出变化、同名检查按完整身份匹配、未豁免红基线拒绝直接
  gate、prepare 失败与 124/126/127 退出拒绝豁免、`run` 自动采集与基线复用、
  豁免必须带原因、`dispatch` 拒绝不可用基线、`gate`/`verify` 无可用基线或
  指纹不符时拒绝且不归因、`verify` 无基线拒绝、基线格式升级与损坏、
  gate→verify 基线冻结、`base_ref` 移动时重置干净 worktree、拒绝脏工作树、
  拒绝不含当前 base 的残留分支、漂移时不重置带额外提交的分支、
  `add --replace` 改检查集或 write_scope 后重新入队、`run` 传播非零退出码。

验证命令与结果（Windows 11 / Python 3.12.10，WO-005 修复后复跑）：

| 命令 | 结果 |
|---|---|
| `python -m pytest tests/ -q` | 169 passed, 104 subtests, 退出码 0 |
| `python -m pytest tests/test_boot.py -q` | 55 passed, 退出码 0 |
| `python -m py_compile boot\boot.py` | 退出码 0 |

本次未复跑：Ubuntu 22.04 / Python 3.8 CI 目标；`loop_engineering` 的
compileall 与 `doctor`（WO-005 未改 `loop_engineering/`）。W2-1 初次实现的
146 项 unittest 证据见 WO-003 回报；本次 boot 专项从 32 项增加到 55 项。
`boot/boot.py` 的 Python 3.8 语法兼容仍只在 3.12 上验证。

残余风险：输出超过 2 MB 时只分析首尾各 1 MB，但该 check 会标记
`output_clipped`，当前或基线一侧被截断都不按 `pre_existing` 处理，基线侧
被截断还会拒绝豁免（fail closed，不会静默漏报）；同一 check 同时输出可识别
与不可识别的失败行时，未识别的新失败仍可能漏判，自定义 runner 需用
`failure_pattern` 覆盖；无任何可识别失败行时按整段输出哈希比较，红基线若只有
哈希标签则不可豁免（要求先修环境或加 `failure_pattern`），当前侧出现这种输出
按新失败处理，哈希对计时等噪声敏感（误报优先于漏报）；同一用例改换失败原因不会被识别为新增（W2-2
范围）；0 个 checks 的 unit 在 gate/verify 仍会 PASS，这是 Wave 1 既有语义，
不在 W2-1 范围内改动。

**复核修复（2026-12-12，WO-005）**

独立复核（WO-004）发现 5 类阻断项；二次对抗复核又发现 5 项。均已修复并各有
回归测试：

1. **闸不是全局的**：`dispatch` / `gate` / `verify` 现在都先过基线闸；
   `run` 传播 gate/verify 的非零退出码。
2. **`None` 语义反转**：基线状态拆成 `ok` / `missing` / `invalid` / `stale` /
   `inapplicable` / `red_unwaived` / `unusable`；非 `ok` 时 gate/verify 拒绝
   执行，写 `attribution_trusted: false` 与空的新失败列表，不再把预存失败
   记到本次。
3. **测试固化错误语义**：原「无 preflight 时把 `test_alpha` 记成 new」的断言
   改为「拒绝且不归因」，并新增无基线/指纹不符/同前缀用例名的回归测试。
4. **基线身份太松**：指纹包含 repo、commit、prepare 与 check 集，并按 unit
   记录；gate/verify 校验 unit 指纹；`verify` 还校验 gate 记录的基线摘要。
5. **归一化吞掉用例名**：临时目录只在系统临时根（`<tmp>/`）下的目录段
   归一化，`FAIL: tmpdir_create` / `FAIL: tmpdir_delete` 以及
   `tests/tmpdir_create.py` 都不再互相抵消。
6. **复核二次发现的 B5 残余**：Windows 下缺 `pnpm`/`npm`/`npx` 会被
   `cmd.exe` 包装成 exit 1；现在包装前先查 PATH 并记 127，POSIX 下被信号
   杀死（负退出码）也视为无证据，豁免会被拒绝。
7. **复核二次发现的 B2 残余**：worktree 目录缺失但旧分支还在时，只有当前
   base 是该分支的祖先才允许重新挂载；否则拒绝，避免把新基线套到旧分支上。
8. **复核二次发现的 B5 残余（环境失败）**：`pnpm` 存在但跑不起来（exit 1，
   典型如缺 `node_modules`）时没有可识别失败用例，只能退回整段输出哈希；
   这类红基线现在按「无可用证据」拒绝豁免，必须修环境或配置
   `failure_pattern`。
9. **复核二次发现的 B4 残余（耗时归一化）**：`DURATION_RE` 不再吞掉方括号
   参数（含 `[case-5s-extra]`、`[timeout=5s,retries=3]` 这类复合参数），
   `test_timeout[5s]` 与 `[10s]` 保持不同身份；括号外的耗时尾注仍归一化。
10. **复核二次发现的状态完整性**：`add --replace` 改变 repo/base/worktree/
    prepare/checks/goal/acceptance/write_scope/forbidden 时会把 unit 重置为
    `queued` 并清掉旧 verdict，避免改完 checks 或缩小 write_scope 后仍沿用
    `verified`；漂移重置前校验分支 tip，避免丢弃分支提交。

附带修复：`base_ref` 移动时失效旧基线（干净 worktree 重置并重采，脏工作树
拒绝且不丢改动）；`gate` / `verify` 失败返回非零退出码；已记录的豁免不需要
每条命令重复传 flag。

**复核修复（2026-12-12，WO-007）**

第二轮复核（WO-006）留下 2 条阻断级，均已修复并补了行为级回归测试：

11. **`add --replace` 后 verify 回填**：`cmd_verify` 现在只重放产生当前
    `gated` 状态的 gate：unit 必须 `gated`，`last_gate.commit` 必须等于
    `gate.json` 的 commit，且 gate 记录的 spec 摘要必须等于当前 unit 的
    `repo`/`base_ref`/`branch`/`worktree`/`prepare`/`checks`/`goal`/
    `acceptance`/`write_scope`/`forbidden`。`add --replace` 改变任一身份
    字段时会把旧 `gate.json` 标为 `invalidated`；`finish_verify` 还在
    program 锁内重新校验一次，避免 verify 运行期间并发 replace 把状态改回
    `verified`。回归测试覆盖：改 `write_scope` 后直接 verify 退出 2 且
    reason=`gate_not_current:gate_invalidated`；直接改 `program.json` 为
    `gate_not_current:spec_changed`；status 与 `last_gate` 不一致各自被拒；
    verify 运行中把 status 改为 queued 仍被锁内复核拒绝。
12. **耗时归一化吞掉 Go 子测试名**：不再把方括号外的 duration 形 token
    一律替换为 `<duration>`，只归一化括号内耗时、`in 1.23s` 汇总和带失败
    标记（`×` 等）的尾注。`--- FAIL: TestTimeout/5s (0.00s)` 归一为
    `TestTimeout/5s (<duration>)`，与 `/10s` 保持不同身份；两者各出现两次
    且计数相等时，新失败仍判为 new。附带把 `TEMP_SEGMENT_RE` 扩到真实
    `mktemp` 的 `tmp.` 前缀与大写形式，同时不吞掉 `tmpdir_create` 这类
    带下划线的用例标识符。

验证：`python -m pytest tests/ -q` → 176 passed / 104 subtests，退出码 0；
`python -m pytest tests/test_boot.py -q` → 62 passed。本轮改
`boot/boot.py` 净 +149 行、`tests/test_boot.py` 净 +207 行；未 commit、
未改 branch。

已知残余（本轮未修）：`dispatch`/`gate` 的拒绝仍可能发生在
`ensure_worktree` 与 `base_sha` 保存之后（WO-006 B-2）；verify 仍可能在
digest 比对前重采 baseline 并覆盖旧证据（B-3）；不同原因仍共用
`stale`/`inapplicable`/`unusable` 状态（B-4）。


### W2-2 租约、回收与重试上限

- 文件：`boot/boot.py`。
- 行为：`claim` 写入 `owner`、`claimed_at`、`expires_at`；`reap` 回收过期
  租约并计一次 attempt；同一 `failure_fingerprint`（失败检查名 + 首个断言
  行）连续两次且 commit 未变 → `blocked`，不再消耗预算。
- 验收：模拟 worker 崩溃后 `reap` 能把单元放回队列；指纹重复时停止。
- 依赖：W2-1。

### W2-3 预算与超时

- 文件：`boot/boot.py`；unit spec 增加 `budget: {max_seconds, max_attempts}`。
- 行为：单 unit 墙钟超时后杀进程组，记 `timeout`；program 级总预算耗尽即停。
- 验收：超时单元不产生提交，状态 `blocked`，报告注明 `timeout`。
- 风险：Windows 下杀进程组需 `taskkill /T`，否则会留下 codex 子进程。

### W2-4 合并模式 `mode: full`

- 文件：`boot/boot.py`。
- 行为：`stack` 停在 verified 等人工；`full` 在 gate PASS + verify PASS +
  非 L3 时把分支快进合入 `integration` 分支（不是 `master`）。
- 验收：`full` 下 verify 失败绝不合并；合并后 `integration` 的 HEAD 等于
  被验证的 SHA。
- 风险：必须先有 W2-1 与受保护分支，否则等于让 Bot 写主线。

### W2-5 PR 适配器与远端 head 绑定

- 文件：`boot/adapters/gh.py`（新增）。
- 行为：有 remote 时把 commit 推到 `boot/<unit>` 分支并开 draft PR；
  verify 读取**远端 head SHA**而不是本地 SHA；PR 后续 push 使旧结论失效。
- 验收：本地 SHA 与远端 head 不一致时 verify 判 `STALE`。
- 说明：Super Agent 当前无 remote，本项对它暂时不适用。

### W2-6 程序级账本

- 文件：`boot/ledger.tsv`（新增，追加式）。
- 行为：每次 gate / verify / blocked / merge 追加一行：
  `ts, unit, event, verdict, commit, reason`。
- 验收：`boot report --program` 能从账本重建完整时间线，不依赖 program.json。

## 4. 运行前置条件（写进操作手册）

Boot 派发前必须同时满足：

1. `preflight` 绿，或显式 `--allow-red-baseline --reason "<为什么>"` 并记录
   原因（`prepare` 失败不可豁免）。
2. `base_ref` 是干净的提交，不是别人的脏工作树。
3. 目标仓库的 `pnpm install --offline` 可完成（本次 9s）。
4. 每个 unit 的 `write_scope` 与其它并行 unit 不重叠。
5. L3 或 `requires_human` 的 unit 必须显式 `--allow-human`。

Super Agent 当前卡在第 1 条：两个独立原因（发布权威漂移、缺
`DEEPSEEK_API_KEY`）。在它们被解决之前，Boot 只能做“诊断 + 单点修复”，
不能做批量。

## 5. Wave 3 —— 治理与质量

| ID | 内容 | 说明 |
|---|---|---|
| W3-1 | L3 审批桥接 | unit spec 增加 `approval_required`；verify PASS 后调用 kit 的 `approve` 生成 Human Approval 记录，report 引用其 id |
| W3-2 | 验证者模型多样性 | verifier 用与 producer 不同的 provider/model；记录到 verify.json，缺省则标 `non_independent` |
| W3-3 | 回归子集 | verify 除 unit checks 外，再跑与改动路径相关的历史测试集 |
| W3-4 | 指标接入 | 把 gate/verify 的耗时、attempt 数、token（宿主提供时）写入 kit `metrics` |
| W3-5 | Super Agent 内置 kit 升级 | v0.3.1-project.1 → v0.6.0，重放 `AUTODEV-02`（项目 `max_repair_iterations` 覆盖 L2/L3 上限），刷新 `.loop-engineering-kit.json` 哈希 |
| W3-6 | 发布权威决策落地 | 按 `SA-REL-03` 的人工答复实现 A/B/C 之一，并让 `ci-smoke` 在新规则下有确定性行为 |

W3-5 的关键事实：v0.6.0 的 `route_plan` 硬编码 3/3/0/2，只在显式
`--max-repairs` 时覆盖；`AUTODEV-02` 加的正是“读项目配置覆盖上限”。直接
复制文件会静默丢掉该行为，所以必须先补回归测试再升级。

## 6. 明确的非目标

- 不做模型运行时，不自己调模型 API。
- 不做容器/OS 隔离；隔离靠 worktree + 用户边界，凭证隔离仍由宿主负责。
- 不自动合并到 `master`，不自动部署，不自动跑数据库迁移。
- 不在红灯基线上自动“修到绿”；基线红就是 `BLOCKED`。

## 7. 下一次运行的推荐顺序

```text
1. 人工回答 SA-REL-03 的发布权威问题
2. 配置 DEEPSEEK_API_KEY（或让该测试显式 skip 并有记录）
3. 运行 `boot preflight` 采集基线（W2-1 已实现，见 §3）
4. 基线非绿先修基线；绿了再继续
5. 用 mode=stack 跑 3–5 个真实单元，观察 verify 是否漏报
6. 再考虑 W2-4 full 模式
```
