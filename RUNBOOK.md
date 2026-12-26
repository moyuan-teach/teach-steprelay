# StepRelay 工作流服务

这是可独立运行的单机工作流引擎。用一个订单延迟事件演练并行分析、人工复核、工单落账与失败补偿。服务、CLI 和测试都只依赖 Python 3.12 标准库，演练数据是合成的。无需下载模型、填写任何密钥或补完课程骨架。

## 五分钟完成一次交付与回放

在包含 `steprelay/` 和 `integration/` 的目录打开终端。直接克隆项目时是仓库根目录，解压课程包后是 `service/` 目录。

```bash
python3 -m steprelay serve
```

直接运行模块无需安装。若要从其他目录使用命令，可在全新虚拟环境中进入含 `pyproject.toml` 的目录，运行 `python3 -m pip install .`，再执行 `steprelay serve`。

打开 [本地工作流控制台](http://127.0.0.1:8765/)。默认数据库为 `~/.local/state/steprelay/runs.sqlite3`，若只有旧库 `~/.local/state/controlled-agent/runs.sqlite3`，服务和工作进程继续原地使用它。两个文件都存在时，默认读取新位置。可用 `CA_DB` 或优先级更高的 `--db` 显式指定文件。独立消费者的 `project --db` 仍须指定原工单库，避免从头消费。

旧的 `python3 -m controlled_agent` 命令和 Python 导入仍可使用。`CA_TOKEN`、`CA_USERS` 和 `CA_DB` 配置不变。

1. 点击 **运行示例**。影响评估与响应时限使用相同的事件记录，可并行执行。点击「响应时限」，第一次模拟临时故障，第二次成功。报告应显示 860 人、18 分钟、15,480 人·分钟和 P0。
2. 流程暂停在 **写入工单**。记下事件序号和审批指纹。按 Ctrl+C 停止服务，用相同命令重新启动，刷新浏览器。先前的输入、尝试次数与等待状态应保留。
3. 核对「订单值班组」和报告后，选择 **切换至复核员**、**批准并继续**。点击 **查看工单**，查看稳定的 `delivery_id`。工单写入本机 SQLite 发件箱，不连接外部工单系统。
4. 点击时间线中的「申请审批」，确认历史快照中没有工单结果。回到实时视图，工单仍只有一条。
5. 切换回操作员，选择 **新建工作流**，选择「工单回执异常 · 补偿演练」。调整事件标题、影响人数或持续分钟，再提交、批准。回执检查连续失败两次，流程进入 `failed`，工单节点变为 `compensated`，发件箱记录保留且状态为 `revoked`。

默认演示模式允许任何能访问本机服务的用户切换两个预设角色。只用于单机教学，请勿向公网、局域网或共享代理暴露端口。

## 命令行与 HTTP

以下两条演练命令各自使用临时数据库，会自动完成两种角色的动作、打印事件并核对回放。第二条以演练的补偿结果符合预期为成功条件。

```bash
python3 -m steprelay demo
python3 -m steprelay demo --rollback
```

服务启动后，另一个终端可以使用 HTTP 客户端。无需复制网页令牌，演示模式的 CLI 会为复核动作自动选用复核身份。下面的 Python 片段逐步调用 CLI，保留真实运行记录。

```bash
python3 - <<'PY'
import json, subprocess, sys, time, uuid

def cli(*args):
    command = [sys.executable, "-m", "steprelay", *args]
    return json.loads(subprocess.check_output(command))

def poll(rid, statuses):
    for _ in range(100):
        state = cli("status", rid)
        if state["status"] in statuses:
            return state
        time.sleep(.1)
    raise TimeoutError(rid)

run = cli("submit", "--key", uuid.uuid4().hex)
rid = run["id"]
pending = poll(rid, {"waiting"})
gate = next(n for n in pending["nodes"] if n["status"] == "waiting")
print(gate["args"], gate["fingerprint"])
cli("review", rid, gate["id"], gate["fingerprint"], "approve")
final = poll(rid, {"succeeded", "failed"})
assert final == cli("replay", rid, str(final["seq"]))
print(cli("events", rid, "--after", str(pending["seq"]))[-1]["kind"])
print(cli("outbox", rid))
PY
```

手动联调时，可用 `python3 -m steprelay example > incident.json` 生成可编辑模板，再用 `python3 -m steprelay submit incident.json --key case-001` 提交。修改计划后须更换幂等键。使用 `list` 列出最近 50 次运行，`cancel RUN_ID` 取消自己的未完成流程。各个联网子命令可单独追加 `--port 8765`。

| 方法 | 路径 | 用途 |
|---|---|---|
| GET | `/health` | 内置工作线程存活检查。独立工作进程须单独监测 |
| GET | `/api/session` | 返回演示模式标志。仅在本机演示模式返回两种角色的临时令牌 |
| GET | `/api/catalog` | 当前身份、注册工具的字段约束与两个示例计划 |
| GET | `/api/deliveries?after=0&limit=100` | 按当前工作区的游标增量读取工单发布与撤销事件 |
| GET / POST | `/api/runs` | 当前工作区运行列表，或以计划 JSON 创建运行。提交须带 `Idempotency-Key` |
| GET | `/api/runs/{id}` | 当前节点、审批指纹、预算、重试与结果 |
| POST | `/api/runs/{id}/review` | 传入 `node`、`fingerprint`、`decision`。决定为 `approve` 或 `reject` |
| POST | `/api/runs/{id}/cancel` | 传入空对象 `{}`，取消并撤销当前运行已发布的本地工单 |
| GET | `/api/runs/{id}/events?after=12` | 按序返回第 12 项之后的全部事件。省略游标时从头读取 |
| GET | `/api/runs/{id}/replay?at=12` | 将事件归并至指定序号，省略游标时重建最新状态 |
| GET | `/api/runs/{id}/outbox` | 按发布顺序查看工单、状态与撤销时间 |

除健康检查和会话入口外，API 需要 `Authorization: Bearer <token>`。写请求采用 `application/json` 和明确的 Content-Length，最大 64 KiB。常见错误为 400 参数不合规、401 身份无效、403 角色或来源不符、404 资源不可见、409 幂等冲突或审批已失效。

## 跨进程交付与断点续读

保持 HTTP 服务运行。消费者只通过 HTTP 读取事件，写入自己的 SQLite 文件。两份数据库必须分开。启用账户文件时，在消费者的终端设置同工作区只读成员的 `CA_TOKEN`。演示模式自动取得会话。

```bash
python3 -m steprelay project --db "$HOME/.local/state/steprelay/tickets.sqlite3" --batch 1 --follow
```

1. 网页中运行正常示例并批准。消费者会报告当前 `cursor`、本批新增数 `applied`、有效工单数 `active` 和累计撤销数 `revoked`。从空服务库开始时，第一条发布对应 `cursor=1`、`active=1`。
2. 按 Ctrl+C 停止消费者，保留数据库。网页中新建「工单回执异常 · 补偿演练」并批准，等待补偿完成。服务已依次记录工单发布与撤销。
3. 在消费者终端执行下面的单次同步。它从上次提交位置继续，读完所有可用批次后退出。每批一条，可以分别看到发布和撤销。按上述空库示例，游标依次到达 2 和 3，最终一张工单有效、一张已撤销。
4. 重复同一命令，确认 `applied=0`，两张工单状态保持不变。

```bash
python3 -m steprelay project --db "$HOME/.local/state/steprelay/tickets.sqlite3" --batch 1
```

以下查询独立检查工单与两个事件的游标。

```bash
python3 - <<'PY'
from pathlib import Path
import sqlite3

path = Path.home() / ".local/state/steprelay/tickets.sqlite3"
with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as db:
    for row in db.execute("SELECT run_id,node,status,published_cursor,revoked_cursor FROM tickets ORDER BY published_cursor"):
        print(row)
PY
```

### 协议与一致性

- **事件顺序**。服务库首次升级至版本 2，按原有审计记录的插入顺序建立交付索引。此后每次发布和撤销都会在原事务内追加索引。每个工作区独立、连续编号，单次运行的 `seq` 仍只用于原有时间线。认证身份决定工作区，查询参数不能指定其他租户。
- **分页**。`after` 表示最后已提交的位置，初始为 0。`limit` 范围 1 至 200，默认 100。响应包含服务库标识 `source`、工作区 `tenant`、起点 `after`、末位 `next`、上一条事件的摘要 `checkpoint`、`has_more` 与 `items`。每条事件包含 `cursor`、`run_id`、`node`、`seq`、`at`、`kind` 和 `body`。即便工单已撤销，仍会先收到 `published`，再收到 `revoked`。
- **恢复与去重**。[`projection.py`](steprelay/projection.py) 在同一事务中更新工单表 `tickets` 和回执表 `receipts`。最大已提交回执号就是消费位置。进程中断时整批回滚，重启后重新获取。已提交的重复事件按摘要去重，重放旧发布不会复活已撤销工单。持续模式每秒轮询，连接中断时隔两秒重试。
- **拒绝错误合并**。来源或工作区不符、边界事件与回执不符、批次失序、同一游标内容不同、撤销缺少对应工单都会停止同步。先检查身份、服务地址和数据库恢复时间。需要重建时保留旧文件，换新投影文件从游标 0 开始。
- **保证范围**。传输允许重复，本地工单按来源和工作区幂等处理。服务和投影是两个独立事务，消费期间可能短暂看到随后被撤销的工单。协议无法保证第三方通知、邮件或远端写入仅执行一次。

## 运行语义与恢复边界

```text
                       ┌─ priority ─┐
receive ───────────────┼────────────┼─ report ── ticket ── confirm
                       └─ deadline ─┘              ↑
                                            复核允许后写入
```

- **提交**。[`plans.py`](steprelay/plans.py) 在进入队列前校验全部工具、参数类型、依赖与环。支持 1 至 40 个节点，每个节点最多 12 个输入和 5 次尝试。幂等键的作用范围是工作区与提交人，相同键、相同计划返回原运行，不同计划返回冲突。
- **并行**。[`engine.py`](steprelay/engine.py) 用短事务领取就绪任务，离开数据库写锁后执行工具。每次领取消耗一份总预算。临时故障使用指数退避，下一次可运行的时间保存在数据库中。只有全部输入成功，后续节点才会就绪。
- **租约与取消**。默认租约 15 秒，心跳每 5 秒续租。进程中止后，其他工作线程会在租约过期后按重试策略接手。旧租约无法提交结果。超出尝试上限或总预算会终止本次运行，已提交的本地工单按提交序号逆序撤销。取消会立即使未完成节点的租约失效。自定义工具仍要检查 `ctx.cancelled()` 并设置自己的 I/O 超时，Python 线程无法强制中断已发出的外部请求。
- **人工决策**。需发布的节点进入 `waiting`，指纹绑定运行、计划、节点版本、发起人与已提交输入。同一复核员重复提交相同决定可安全重试。自批、指纹不符、改判或超过流程时限都会被拒绝。默认运行时限包含等待审批的 30 分钟，可设 1 至 86,400 秒。
- **副作用**。本机发件箱与节点完成、审计事件在同一个 SQLite 事务提交。主键限制每个运行的每个发布节点只产生一条工单。补偿将本地记录标为 `revoked`，不会删除历史。外部 API 调用可能重复，必须由下游实现幂等与撤销，内置消费者只同步独立本地工单库，第三方服务需要自行处理撤销。
- **事件回放**。[`storage.py`](steprelay/storage.py) 保存计划与顺序事件。每个事件记录状态变化和节点快照。回放不调用工具，也不读取节点表的最新结果。禁止通过常规 SQL 修改、删除事件的触发器只用于防误改，持有数据库管理权限者仍须受信任。

## 自定义工具

以下示例只使用内存数据。将工具注册在可信 Python 启动代码中，客户端计划只能按名称选择已注册工具。多个进程共享队列时必须装配相同的工具集合和版本。改变工具语义时递增 `revision`，旧计划遇到版本不符会停止。

```python
from pathlib import Path
from tempfile import TemporaryDirectory
from steprelay import Actor, Engine, Field, Registry, Tool

tools = Registry()
tools.add("request", Tool("请求审批", {"query": Field(str, 160)},
                         lambda ctx: ctx.args, consumes=(), publish=True))
tools.add("count", Tool("统计字符数", {},
                       lambda ctx: {"length": len(ctx.inputs["gate"]["query"])},
                       consumes=("request",)))
plan = {"name": "查询复核", "nodes": [
    {"id": "gate", "tool": "request", "args": {"query": "订单延迟"}},
    {"id": "calculate", "tool": "count", "needs": ["gate"], "attempts": 2},
]}
with TemporaryDirectory() as folder:
    engine = Engine(Path(folder) / "runs.sqlite3", registry=tools)
    op = Actor("trial", "lin", "operator")
    rv = Actor("trial", "chen", "reviewer")
    rid = engine.submit(op, plan, "trial-001")["id"]
    gate = engine.drain(op, rid)["nodes"][0]
    engine.review(rv, rid, "gate", gate["fingerprint"], "approve")
    assert engine.drain(op, rid)["nodes"][1]["output"] == {"length": 4}
```

工具接收 `Invocation`。可通过 `ctx.args` 读取自身参数，通过 `ctx.inputs[前置节点ID]` 读取已完成的输出。只返回可序列化为 JSON 的字典，最多 16 KiB。特殊异常 `Retryable` 表示临时故障，`Rejected` 表示拒绝执行。其他异常转为固定错误码。跨进程调用应把稳定的 `ctx.idempotency_key` 传给下游。

工具在工作进程权限内运行，没有独立沙箱。平台只做显式字段和常见凭据形态筛查。计划、输出和审计记录在本机磁盘以明文保留，练习中仅使用模拟数据。工具如需凭据，应在可信适配器内部加载，禁止将凭据写入输入或输出。

## 隔离账户与本地部署

如需分开身份，创建权限受限的本机 JSON 文件。下面的命令会在用户主目录生成三个演示角色，不覆盖已有文件，也不把令牌输出到终端。

```bash
python3 - <<'PY'
import json, secrets
from pathlib import Path
users = {secrets.token_urlsafe(32): dict(tenant="lab", name=name, role=role)
         for name, role in (("lin","operator"), ("chen","reviewer"), ("wu","viewer"))}
path = Path.home() / ".steprelay-users.json"
path.touch(mode=0o600, exist_ok=False)
path.write_text(json.dumps(users))
PY
python3 -m steprelay serve --users "$HOME/.steprelay-users.json"
```

从本机配置中取出相应身份的令牌在登录框输入。CLI 从 `CA_TOKEN` 读取凭据。操作员可提交和取消自己的运行，复核员可审批同一工作区内其他人提交的任务，只读成员可以查看同工作区的计划、结果和事件。跨工作区请求返回 404。不要把令牌文件放在仓库或镜像中。

多进程演练使用两个终端，路径指向同一个本机 SQLite 文件。工作进程直接读取所有工作区的队列，需要与服务处于同一信任边界。

```bash
python3 -m steprelay serve --db "$HOME/.local/state/steprelay/lab.sqlite3" --workers 0
python3 -m steprelay worker --db "$HOME/.local/state/steprelay/lab.sqlite3" --workers 4
```

容器方式使用非特权用户和持久卷。容器内的 `--container` 监听全部接口，只应通过回环地址映射端口。不要与不受信任的容器共享网络。

```bash
# 升级已有容器时请沿用原数据卷名称，仍挂载到 /data。
docker build -t steprelay:lab .
docker run --rm -p 127.0.0.1:8765:8765 -v steprelay-data:/data steprelay:lab
```

本服务定位为单机练习，不提供多机共识、网络文件系统锁、线上身份提供方或公网接入层。数据库使用 SQLite WAL。备份时使用 SQLite 备份 API，或停止全部工作进程和服务后保存数据库及其关联文件。

## 测试与排障

```bash
python3 -m unittest discover -s integration -v
```

测试使用临时数据库和本机随机回环端口，包含真实子进程在工具中断退出、过期租约接管、并行屏障、审批竞争、超时、跨租户访问、取消、逆序补偿、CLI 和 HTTP 往返、投影进程中途退出、失序拒绝与并发重复消费。可选的浏览器回归需要本机已安装 Node.js、Playwright 和 Chromium。运行 `node integration/browser.mjs`，可通过 `CHROMIUM_EXECUTABLE_PATH` 指定浏览器，通过 `CA_PREVIEW` 指定截图目录。

| 症状 | 先看哪里 |
|---|---|
| 重启后列表为空 | 对比两次启动的数据库路径、用户主目录与工作区 |
| 节点一直停在执行中 | 检查工作线程是否可用、是否设置了 `--workers 0`。中断后等待租约到期，再查看是否有剩余尝试次数 |
| 审批冲突 | 重新读取当前运行的节点与指纹，检查是否已复核、取消或超过时限 |
| 报告中的结果和当前状态不同 | 确认时间线是否停留在历史快照，点击 **返回实时** |
| 无法使用自定义工具 | 核对所有工作进程的注册表及工具版本。内置 CLI 只加载 [本地事件工具](steprelay/tools.py) |
