# Boot

最小的无人值守 program 运行器。它只负责四件事：program 账本、隔离工作树、
Worker 分派、以及**绑定到 commit 的门禁**。

它不是模型运行时。Worker 由 `codex exec`、`claude -p` 或人/会话提供。

## 为什么需要它

`loop_engineering` 能判断"这次交付是否成立"，但它不负责：排队、隔离、
派发、在干净环境复验。Boot 补的就是这一段，并且**不重复实现** kit 已有的
证据模型。

一次 unit 的生命周期：

```text
queued
  -> worktree（独立分支，从 base_ref 切出）
  -> dispatch（worker 在 worktree 里生产）
  -> gate（范围检查 -> 自动提交 -> 跑 checks）
  -> verify（在该 commit 的干净工作树重跑 checks）
  -> verified | blocked | needs_human
```

`verified` 只代表"这个 commit 在干净环境里通过了声明的检查"，不代表已合并。

## 命令

```powershell
py -3 boot\boot.py init   --name <program> --repo <path> --base-ref <ref>
py -3 boot\boot.py add    --program <program> --spec <unit.json> [--replace]
py -3 boot\boot.py list   --program <program>
py -3 boot\boot.py worktree --program <program> --unit <id>
py -3 boot\boot.py preflight --program <program> [--allow-red-baseline --reason "<why>"]
py -3 boot\boot.py dispatch --program <program> --unit <id> --worker codex|claude|manual [--allow-red-baseline --reason "<why>"]
py -3 boot\boot.py gate     --program <program> --unit <id> [--allow-red-baseline --reason "<why>"]
py -3 boot\boot.py verify   --program <program> --unit <id> [--allow-red-baseline --reason "<why>"]
py -3 boot\boot.py status   --program <program>
py -3 boot\boot.py report   --program <program> [--out report.md]
py -3 boot\boot.py discard  --program <program> --unit <id> [--keep-branch] [--force]
py -3 boot\boot.py run      --program <program> --max 1 --worker codex [--allow-red-baseline --reason "<why>"]
```

`run` 默认跳过 `requires_human` 的单元；确认后再加 `--allow-human`。

## Preflight 基线闸

`preflight` 在 `base_ref` 的干净工作树上跑所有 unit 声明的 `prepare` 与
`checks` 的并集，把结果写入 `state/<program>/preflight.json`。它记录基线
commit、每项检查的退出码、失败用例标签的出现次数，以及**仓库身份 + 每个 unit
的 prepare/check 指纹**。

基线状态是显式的，不再用 `None` 把「没有基线」和「基线不可用」折叠成一种：

| 状态 | 含义 | gate/verify |
|---|---|---|
| `ok` | 基线 PASS，或红但已豁免，且 repo/commit/检查集全部匹配 | 可以使用 |
| `missing` | 没有 `preflight.json` | 拒绝，退出码 2 |
| `invalid` | 文件损坏 / 不是 JSON 对象 | 拒绝 |
| `stale` | repo 或 commit 与 unit 不符 | 拒绝 |
| `inapplicable` | format 版本或该 unit 的 prepare/check 指纹不符 | 拒绝 |
| `red_unwaived` | 基线红且没有豁免 | 拒绝，reason=`baseline_waiver_required` |
| `unusable` | prepare 失败、check 以 124/126/127 退出、输出被截断 | 拒绝，且**不能**豁免 |

- `run`、`dispatch` 在派发前强制确认基线：没有基线会先采集；基线不可用时
  以退出码 2 拒绝，不会启动 worker，也不消耗 attempt。
- `gate` 与 `verify` 同样先过基线闸，但**不自动采集**：没有可用基线就直接
  拒绝（退出码 2），把 `attribution_trusted: false` 和空的新失败列表写进
  `gate.json` / `verify.json`，绝不把预存失败算到本次 unit 头上。显式传
  `--allow-red-baseline --reason "<why>"` 时才重采/豁免后继续。
- `--allow-red-baseline` 必须同时给 `--reason`；原因写入 `waived_reason`，
  报告里把基线标为 **RED** 并显示原因。豁免只对真正跑过并失败的 check 有效：
  `prepare` 失败、check 以 124/126/127（超时 / 无法执行 / 缺工具）退出、
  POSIX 下被信号杀死（负退出码）、失败 check 的输出被 2 MB 上限截断、或
  没有任何可识别的失败用例（只能退回整段输出哈希，通常意味着测试根本没跑）
  时，**不能豁免**，因为根本没有完整可判定的测试证据。自定义 runner 需要
  用 `failure_pattern` 让失败可识别。Windows 下
  `pnpm`/`npm`/`npx` 会在 `cmd.exe` 包装前先查 PATH，缺工具直接记 127，
  不会被包装成看起来像测试失败的 exit 1。已记录的豁免在后续命令中继续有效，
  不需要重复传 flag。
- `verify` 冻结 gate 消费过的基线摘要：gate 之后基线被重采或改动，verify
  拒绝执行，不会换一个基线得出不同结论。没有摘要的旧 `gate.json` 需要重新
  gate。
- `verify` 还要求 unit 处于 `gated` 状态、`last_gate.commit` 与 `gate.json`
  的 commit 一致，并且 gate 记录的 spec 摘要（`repo`/`base_ref`/`branch`/
  `worktree`/`prepare`/`checks`/`goal`/`acceptance`/`write_scope`/
  `forbidden`）与当前 unit 一致。`add --replace` 改变任一身份字段时会把旧
  `gate.json` 标为 `invalidated`；只把 status 重置为 `queued` 不再够用，
  任何身份变化都必须重新 gate。
- 失败判定使用「检查名 + argv + failure_pattern + 退出码」作检查身份，失败
  身份则是**失败用例标签的多重集**：基线里已有的标签、且出现次数不少于本次，
  才算 `pre_existing`。新增用例、同一标签多出现一次、退出码变化、超时
  （124）或工具缺失（126/127）都算新失败，因此红灯基线**不会**掩盖新增的
  用例。
- 同一用例的断言细节变化不在 W2-1 判定范围内（失败指纹留给 Roadmap W2-2）；
  这样只有通过用例或日志细节变化时，不会把预存失败算到本次头上。
- 标签提取读取未被截断的输出（2 MB 安全上限，超出时取首尾各 1 MB，并记录
  `output_clipped`：被截断的 check 失败一律按新失败处理，不会因为中间被截掉
  而放过）。归一化工作树路径、系统临时目录（含 `pytest-*` 与 `mktemp` 随机
  目录名）、ANSI、路径分隔符、标签里的耗时（如 `5ms`/`1.2s`）；临时目录只在
  系统临时根（`<tmp>/`）下的目录段归一化（`/tmp/tmpab12cd34` →
  `<tmp>/<tmpdir>`），`FAIL: tmpdir_create` 或 `tests/tmpdir_create.py` 这类
  用例标识符保持原样，不会被同前缀的另一个用例抵消；方括号里的参数
  （如 `test_timeout[5s]` 与 `[10s]`，包括 `[case-5s-extra]` 这类复合参数）
  也不会被当成耗时。只有括号内的耗时、`in 1.23s` 汇总行和带失败标记
  （`×` 等）的耗时尾注会被归一化，Go 子测试名 `TestTimeout/5s` 与 `/10s`
  保持不同身份，出现次数相同也不会互相抵消。
  全局汇总行（如 `FAILED (failures=N)`、Go 的 `FAIL pkg 0.12s`）不会被误当成
  失败用例。mocha 的 `N)` 失败头会被识别为失败用例。完全无法识别失败行时，
  退回整段归一化输出的哈希作为唯一标签。
- 自定义 runner 可以用检查项里的 `failure_pattern` 指定失败行正则；若同一
  check 同时输出了可识别与不可识别的失败行，未识别的新失败可能漏判（已知
  边界，靠 `failure_pattern` 覆盖）。
- 基线按 `base_ref` 解析出的 commit 绑定，并且只对指纹匹配的 unit 生效。
  `base_ref` 移动后：干净且没有额外提交的 worktree 会被重置到新 base 并重采
  基线；工作树有未提交改动或已有提交时，Boot **拒绝执行**并要求人工处理，
  不会丢弃已跟踪的改动或提交。worktree 目录缺失但旧分支还在时，只有当前
  base 是该分支的祖先才允许重新挂载；否则拒绝，避免把新基线套到旧分支的
  提交上。
- `gate` / `verify` 失败时返回非零退出码（普通失败 1，基线拒绝 2），CI 不会
  把失败当成功。

## Unit spec

```json
{
  "id": "SA-001",
  "title": "one line",
  "repo": "D:\\Codes\\some-repo",
  "base_ref": "main",
  "branch": "boot/sa-001",
  "worktree": "D:\\Codes\\some-repo-wt\\sa-001",
  "risk": "medium",
  "goal": "what must be true when done",
  "acceptance": { "AC-1": "observable outcome" },
  "write_scope": ["src/", "tests/"],
  "forbidden": [".agents/", "dist/"],
  "prepare": [
    { "name": "install", "argv": ["pnpm", "install", "--offline", "--frozen-lockfile"] }
  ],
  "checks": [
    { "name": "typecheck", "argv": ["pnpm", "typecheck"] },
    { "name": "unit", "argv": ["pnpm", "exec", "vitest", "run", "tests/x.test.ts"] }
  ],
  "max_attempts": 2,
  "mode": "stack",
  "requires_human": false
}
```

- `write_scope` 是唯一允许改动的路径前缀；越界不提交，直接 FAIL。
- `add --replace` 改变 `repo` / `base_ref` / `branch` / `worktree` / `prepare` /
  `checks` / `goal` / `acceptance` / `write_scope` / `forbidden` 时，会把 unit
  重置为 `queued` 并清掉 `last_gate` / `last_verify`；旧的 `verified` 不会沿用。
- `prepare` 在 gate 与 verify 里都会重跑，所以 verify 的干净工作树也能装依赖。
- `mode: stack` 停在 verified；`full` 预留给后续的 integration 合并。

## 判定语义

| gate | verify | 最终状态 | 含义 |
|---|---|---|---|
| PASS | PASS | `verified` | 可交人合并 |
| PASS | FAIL | `gated_fail` | 不可复现，不算完成 |
| FAIL | — | `queued` / `blocked` | 未达重试上限则回队列 |
| BLOCKED | — | `needs_human` | Worker 拒绝猜测，附证据升级 |

`BLOCKED` 由 worker 在 run 目录写 `BLOCKED.md` 触发。它**不会**被当成失败
重试，因为需要的是人的决定，不是再一次尝试。

## 已知陷阱

1. **`pnpm test -- <file>` 会失效。** 经 `cmd /c` 包装后 `--` 会被当成参数
   传给 vitest，结果跑整套测试。用
   `pnpm exec vitest run --maxWorkers=2 <file>`。
2. **verify 工作树没有 `node_modules`。** 必须配 `prepare`，否则 checks 以
   127 失败，看起来像代码问题。
3. **gate 只在工作树脏时提交。** Worker 自己提交过也能通过，gate 会复用该
   commit 并继续校验范围。
4. **红灯基线不等于 Worker 失败。** `dispatch` / `run` 会在派发前确认基线；
   基线红就修基线，或用 `--allow-red-baseline --reason "<why>"` 留下豁免记录
   （`prepare` 失败、check 以 124/126/127/负信号退出、输出被截断、或没有
   可识别失败用例时不能豁免）。此时 gate 只对本次新增失败判 FAIL。直接
   `gate` / `verify` 没有可用基线会拒绝执行（退出码 2），而不是把预存失败
   记到本次。
5. **失败的 gate 会留下 commit。** gate 先提交再检查，所以 FAIL 也会在该单元
   的分支上留一个 commit。它不是交付物；用
   `boot discard --program <p> --unit <id>` 删掉 worktree 和分支，被丢弃的 SHA
   记进 `history`。`verified` 单元需要 `--force` 才肯丢弃。
6. **Windows 长路径会让删除静默失败。** pnpm 的 `.pnpm` 嵌套目录常超过 260
   字符，`shutil.rmtree` 失败并被 `ignore_errors` 吞掉，残留目录随后让
   `git worktree add` 报 "already exists"。清理统一走 `remove_tree()`
   （`\\?\` 前缀 + `rd` 兜底），不要在别处直接调 `shutil.rmtree`。

## 目录

```text
boot/
  boot.py
  programs/<program>/units/*.json
  state/<program>/
    program.json
    preflight.json
    runs/<unit>/attempt-<n>/{prompt.md,spec.json,worker.log,gate.json,verify.json,BLOCKED.md}
```

`preflight-worktrees/` 只是采集基线时的临时工作树，采集完即删除。
