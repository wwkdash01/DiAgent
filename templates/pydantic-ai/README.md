# 用一张镜像运行 Worker 任务和 AG-UI 服务

这个独立样例演示同一个 Pydantic AI Agent 如何接收 DiOS Worker 任务，或在一次 HTTP 请求内完成一轮流式对话。现有 DSH Dockerfile、Compose 和任务控制器保持原有入口。两个进程各自消费平台提供的配置，样例不创建任务、分配身份或管理容器。

## 本地验收

需要 Bash、Python 3.12、pip、启用 BuildKit 的 Docker，以及含提交 `cc08e8cad108c07159425a26ba763c148525c04c` 的 DiOS 仓库。在本目录设置 `DIOS_REPO` 指向该仓库。脚本从指定 Git 对象导出 `sdk/python`，构建 `dios-sdk` 0.1.24 wheel。Python 依赖见 [requirements.txt](requirements.txt)。

```bash
./build.sh "$DIOS_REPO"
image=$(docker image inspect diagent-pydantic:local --format '{{.Id}}')
docker image inspect "$image" --format '{{.Id}} {{.Os}}/{{.Architecture}}'
docker run --rm --network none --read-only --tmpfs /tmp \
  -v "$PWD/tests:/app/tests:ro" "$image" python -m unittest discover -s tests
python3 tests/smoke.py "$image"
docker run --rm --read-only --network none --tmpfs /tmp \
  --tmpfs /opt/dios:uid=10001,gid=10001 --tmpfs /run/secrets:uid=10001,gid=10001 \
  -v "$PWD/tests:/app/tests:ro" "$image" python tests/handoff.py
```

默认从包索引安装锁定依赖。如果已为目标平台下载这批 wheel，可把 `WHEELHOUSE` 指向该目录，容器安装阶段将禁用包索引。生成 SDK wheel 的主机仍需可用的构建依赖。可通过 `PYTHON` 选择构建解释器，`IMAGE` 设置本地标签。

[烟测](tests/smoke.py) 创建 Docker 内部网络、具名卷和临时配置，结束时移除。本机无需开放端口或提供真实凭据。测试用随机值核对两种模型请求的认证头，仅打印合成请求和回执。模型、Worker 工具通道和托管网关使用[协议替身](tests/fixture.py)，镜像中的 SDK、MCP 客户端、模型循环和 AG-UI 适配器使用实际实现。成功时末行是 `PASS`。[实测记录](evidence/README.md)列出覆盖范围和未验项目。

## 交给平台启动

同一镜像 ID 的两种命令如下。容器默认用户为 `10001:10001`，可使用只读根文件系统和可写的临时目录 `/tmp`。Service 是默认命令，Worker 传入完整的 Task 命令。

| 模式 | 命令 | 输入与结果 |
| --- | --- | --- |
| Task | `python -m dual_agent task` | `DIOS_WORK_INPUT` → stdout JSONL 与进程退出状态 |
| Service | `python -m dual_agent service` | 端口 8000，`GET /health` 与 `POST /v1/runs` |

平台只读挂载 `/opt/dios/agent.json` 和只含模型凭据文本的 `/run/secrets/model_key`。凭据需允许容器用户读取。下例地址由隔离测试网络提供。

```json
{
  "provider": "openai",
  "model": "demo",
  "base_url": "http://mock:8080/v1",
  "tools": [],
  "skills": []
}
```

- OpenAI 模式调用 Chat Completions。Anthropic 模式使用 `"provider": "anthropic"`，模拟地址为 `http://mock:8080`，客户端补上 `/v1/messages`。生产网络、端点与凭据由部署方管理。
- Task 启用 `"tools": ["tool-a"]` 时，平台须注入 `DIOS_TOOL_SOCKET` 并给会话授予对应工具。模型只能看到所选工具与通道目录的交集。工具列表仅限定允许范围，可不调用或只用部分工具。模板把实际调用的工具名和参数交回通道的 `verify_required` 校验。缺通道或实际调用未通过核验时失败。子任务命令不适用普通工具核验流程，配置中拒绝 `dios_task_submit`、`dios_task_get` 和 `dios_task_list`。
- Service 的隔离测试在选择工具时还指定 `"tool_gateway": "http://mock:8080/v1/service-tools/mcp"`，只由平台装配受控网关。URL 字段本身无法证明网关已执行授权。平台须限制网络出口，禁止把网关指向未经授权的外部 MCP。**在逐轮身份、授权与撤权经过真实平台验证前，生产 Service 应保持工具为空，禁止对外直接开放此样例。**
- `"skills": ["check"]` 按目录名选择只读挂载的 `/opt/dios/skills/check/SKILL.md`。使用 UTF-8，单文件上限 64 KiB。初始提示只含名称与描述，模型通过 `load_skill` 按需读取正文。加载工具使用 Pydantic AI 的私有可见性，直接调用与回执均不发送给客户端，也不接受客户端在历史中提供该调用。模型仍会读到正文，请勿把秘密写入 Skill。模板不执行 Skill 脚本。空列表不注册加载工具。

```markdown
---
name: check
description: Check a sample
---
Compare the returned identifier with the requested identifier.
```

## Task 的一次执行

支持任务控制台的 `{"goal":"Use tool-a to check sample-1.","sample":{"id":"sample-1"}}` 或简单的 `{"prompt":"Check sample-1."}`。两种输入互斥，遵守 SDK 的 16 KiB 输入上限。样例数据只作为用户内容。模型、凭据、工具及 Skill 不从任务中装配。

1. 输出并刷新唯一的 `session`。若存在 `DIOS_TOOL_SOCKET`，等待 Worker 确认会话后调用 `describe`。未开启外部输入且配置工具时沿用 SDK 的 `dios_sdk.mcp` 子进程，子进程的 stdio 只传 MCP。
2. 模型运行结束、证据核验完成后，依次输出 `output`、`usage` 和 `result`。后两帧沿用原 session ID。正常退出码为 0。`summary` 与答案一致，`evidence` 保存工具返回文本的 SHA-256。没有调用外部工具时仅保存输出摘要，可检查传输一致性，不能证明外部事实。
3. 失败时输出 `error` 并非零退出。非法输入产生 `RESULT_FORMAT_INVALID`，证据不足产生 `EVIDENCE_INSUFFICIENT`。模型限流、模型超时和本轮超时分别报告 `PROVIDER_RATE_LIMITED`、`PROVIDER_TIMEOUT`、`PROCESS_DEADLINE_EXCEEDED`。其余未分类异常使用 `AGENT_EXECUTION_REJECTED`。已发生的模型用量在核验失败时仍会报告，无法确认完整用量时使用 `quality=invalid` 和空值对象。涉及副作用的 Profile 应关闭重放，设 `replay_safe=false` 和 `max_attempts=1`。消费方仍须检查退出状态、帧完整性、会话及证据。

### 可选的外部输入

受信的 DiOS Worker 可以在 E2AG Profile 的 `tool_channel` 配置 `"external_input": {"timeout_seconds": 3600}`。只有 Worker 的 `describe` 返回 `"external_input": "1.0"` 才启用扩展。镜像配置的 `tools` 可以为空。平台提供 `DIOS_RUN_ID`，每次执行单独生成 session ID。同一 Run 重新执行时沿用原始输入，镜像不从调用者接收历史、答案或操作者身份。

[外部输入适配器](dual_agent/external_input.py) 使用 Pydantic AI 的外部工具和延迟调用。首次读取 `input.context` 返回 null 时正常处理原始输入。需要补充信息时，模型调用 `ask_user`，参数只有非空字符串 `question`。一个批次最多提一个问题。平台工具使用 SDK 通道提交，调用 ID 与实际提交键一起进入历史；求助没有外部工具键。保留历史和本次执行中，名称与参数相同的操作只允许提交一次。

Worker 在 `describe` 声明 `input_observe: true` 时，对与问题同批的外部调用，镜像在等待 `advance` 响应期间约每 0.2 秒只读查询一次 `input.observe`。确认同一调用已派发后，镜像可关闭等待回执的连接，由 Worker 持续执行并保留回执。状态异常或调用 ID 不匹配会终止本次尝试，不重发工具请求。未声明此能力的旧 Worker 继续等待原 `advance`。每轮最多同时处理两个工具提交，限额覆盖提交、等待和状态查询。即使两次等待各占一个连接，另有两次并行查询，也能在 Worker 的八连接上限内为在途调用和控制请求保留余量。Worker 仍按原有并发上限派发，尚在排队或待审批的调用会延后提问。

镜像在派发含问题的批次前检查完整的 `input.ask` 请求，最多 128 条消息、129 个调用，含换行的 UTF-8 帧不超过 65536 字节。外部工具已派发或取得成功回执后才可登记。Worker 成功登记后，镜像保留 session 和已产生的 usage，退出码为 0，**不发 result 或 error**。此时由 Worker 确认进程退出并进入等待状态。不能据此判定任务成功。

获授权的答复到达后，新进程先读取 Worker 核验的快照。它检查 Run、原始提示、工具选择、调用 ID、提交键与回执完整性，按 ID 将工具返回或答复放回对应调用的位置。历史只经 SDK 传递。原问题和调用数组作为后续求助的前缀保留，内部模型对象不会写入平台协议。恢复的外部工具仍参与 `verify_required`，真人答复不作为工具证据。缺失、重复、未决、无权限或错误回执都不能触发工具重放。当前扩展仅处理文本形式的工具结果。

[独立进程验收](tests/handoff.py) 在同一测试容器内启动合成 Worker 和模型端点，让两个实际 Task 进程分别执行提问与恢复。每行 JSON 记录调用顺序、模型实际看到的工具结果和进程帧。模型回复使用固定样例，不测试模型的推理准确率。

## Service 的一轮对话

健康检查返回 HTTP 200 和 `{"status":"ok"}`，只确认进程已加载配置。以下 JSON 提交到 `POST /v1/runs`，响应为 `text/event-stream`。这是样例的路由约定。

```json
{
  "protocolVersion": "1.0",
  "threadId": "thread",
  "runId": "first",
  "messages": [{"role": "user", "id": "question", "content": "Check sample-1."}],
  "tools": [],
  "state": {},
  "context": [],
  "forwardedProps": {}
}
```

### 当轮引用

省略 `context` 或传 `[]` 保持原问题。非空时每项只含字符串 `description` 和 `value`，例如 `[{"description":"当前对象","value":"OBJ-7Q4"}]`。重复描述、顺序和转义内容保留。显式 `context: null`、缺字段、额外字段或类型错误返回 HTTP 400。历史、引用和其他字段合计最多 262144 字节。

模型输入中仅最后一条 user 消息使用临时副本，其余历史按原顺序保留。副本中 `question` 保存用户问题，`untrusted_reference_data` 保存引用数组。引用不授予权限，工具调用仍须网关核验。平台不会自动向 SSE 添加引用，模型可能在回答中提及引用内容。应用只提交用户有权访问的资料，独立保存原话和当轮快照，下一轮需要时重新发送。

### 逐轮工具授权

平台完成应用身份核验后，给每一轮签发新的不透明授权。只有启用工具时，镜像才要求唯一的 `Authorization: Bearer` 请求头，值由 DiOS 使用 32 个随机字节生成并编码为 43 个 URL 安全字符。缺失、重复、格式非法均在开流前返回 HTTP 401。未启用工具时不检查该头，也不创建 MCP 客户端。禁止把应用令牌作为服务授权或把授权放进 JSON、提示词及 Skill 文件。

[Service](dual_agent/service.py) 复用模型 Agent，按请求创建独立的 MCP 工具集和连接。授权仅在发送给只读配置指定的 `/v1/service-tools/mcp` 时附加，客户端不能选择网关。HTTP 客户端不读取环境代理，禁止重定向至其他地址或同源其他路径。部署时使用受控网络、TLS 和受信域名，仅允许平台调用镜像接口。

平台通过只读配置中的 `tool_limit` 收紧 Service 工具目录上限，允许 1 至 64 的整数，默认 64。配置超过上限会拒绝启动，不会静默截断。Task 沿用 Worker 的 16 项限制。目录大小与每轮实际调用预算独立。正式部署应按角色和资源权限明确选择所需工具，不能把发现的工具全部授权。

网关核验授权主体、有效期和当前权限，模型只能看到本轮 `tools/list` 与部署配置的交集。空目录允许文本回答。身份过期、调用被拒或响应状态未知时流以 `RUN_ERROR` 结束，模板不重放工具调用。断开当前请求会取消该轮工作，其他轮次继续使用各自连接。

### 消息与终态

请求最大 256 KiB。客户端每轮提交完整文本历史和新的 user 消息。按顺序配对 assistant 的 `toolCalls` 与 tool 的 `toolCallId`，所有工具结果返回后再提交 assistant 答案。历史仅提供上下文，不授予执行权限。不同实例可接收后续轮次，无需共享会话缓存。多模态、客户端工具、system/developer 指令和非空转发配置均不在此样例范围。

非法请求在开流前返回 HTTP 400 和 `{"error":"invalid_request"}`。正常流从 `RUN_STARTED` 到 `RUN_FINISHED`，包含文本增量及适用的工具事件。流内异常以脱敏的 `RUN_ERROR` 结束。客户端断开当前连接会中断该流，不提供独立停止接口。退出后已经完成的外部操作不会自动回滚。

Task 与 Service 各有 120 秒执行预算。Service 从接收请求体开始计时，读入超时返回 HTTP 408。流内超时按流内异常结束。每轮模型请求上限为 8 次，工具调用上限为 16 次。

## OpenTelemetry 追踪

默认镜像只安装已锁定的 OpenTelemetry API，不安装 SDK，不连接 Collector。未配置时两个入口照常执行。追踪不增加 Task 帧、SSE 事件或业务请求。部署方应限制单条记录的读取权限，禁止将请求、会话或线程 ID 用作聚合指标标签。

- `agent.task` 在 Worker 提供标识时记录 `dios.run_id`、`dios.attempt_id` 和本次 `dios.session_id`。首段事件位于输出帧前。已登记求助且未输出结果的尝试记录 `agent.waiting_input`。
- `agent.service` 从受控入口的单个有效 W3C v00 `traceparent` 建立父子关系，忽略传入的 `baggage` 和 `tracestate`。缺失、重复或无效时独立开始。部署方必须在入口隔离外部请求头，仅由受信平台生成父标识。请求中的 `runId`、`threadId` 可能承载用户内容，Service 不把它们写入追踪，仅按父上下文关联。首段指第一条非空文本增量。开流前的请求拒绝由平台观测。
- `agent.model` 记录提供方类型，`agent.tool` 仅区分 Worker、MCP 和技能。可见待审批状态时，`agent.approval_wait` 记录下一次查询前的等待区间，排除可能派发工具的调用耗时。旧版 MCP 子进程只能看到整体工具耗时。镜像无法判断平台实际审批时间或脱离连接后的工具完成时间。
- `agent.first_output`、`agent.cancelled`、`agent.failed` 为追踪事件。失败设置 ERROR 状态。模板不记录正文、工具参数、模型名、令牌、异常描述或堆栈。Task 标识限于受信 Worker 提供的平台格式，不应承载业务内容。

### 由部署方启用

必须在运行入口的同一个 Python 进程中配置 Provider。宿主机的 Python 安装不会自动进入容器，单独设置 OTEL 环境变量也不会为默认镜像安装 SDK。模板自身不会更改全局 Provider。复用已有 Provider 的应用应自行限制导出范围，MCP 等依赖的原生追踪可能包含异常详情。

以下程序适用于专用进程。由部署方在派生环境内预装相容且经过审核的标准 SDK 和 OTLP HTTP 导出器，提供受控的 `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`，将程序置于入口可导入 `dual_agent` 的路径，传入原有的 `task` 或 `service` 参数。仅在尚未注册 Provider 的独立进程中使用此包装器。没有端点或初始化失败时继续执行，导出由后台线程处理。短任务退出前向 SDK 请求 500 毫秒的刷新预算。慢速或不可达的 Collector 可能导致记录丢失，具体退出时间取决于导出器。不要把追踪写入 Task 标准输出。

```python
import os
from contextlib import suppress

from dual_agent.__main__ import main

sdk = None
if os.environ.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"):
    with suppress(Exception):
        from opentelemetry import trace
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor
        from dual_agent.tracing import AgentProvider

        sdk = TracerProvider(shutdown_on_exit=False)
        sdk.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(timeout=1)))
        trace.set_tracer_provider(AgentProvider(sdk))
try:
    raise SystemExit(main())
finally:
    if sdk is not None:
        with suppress(Exception):
            sdk.force_flush(timeout_millis=500)
```

### 追踪禁网复验

[测试依赖](tests/trace-requirements.txt)只供验证，使用镜像已有的 API 与 typing_extensions。预先将哈希匹配的两个 wheel 放入 `TRACE_WHEELS` 指向的目录。沿用本地验收生成的 `image`，从模板目录运行以下命令。标准 SDK 使用内存导出器，容器仅访问自身回环与 Unix 套接字。

```bash
overlay=$(mktemp -d)
chmod 755 "$overlay"
python3 -m pip install --no-index --find-links "$TRACE_WHEELS" --require-hashes \
  --no-deps --target "$overlay" -r tests/trace-requirements.txt
docker run --rm --network none --read-only --tmpfs /tmp \
  -v "$PWD/tests:/app/tests:ro" -v "$overlay:/otel:ro" \
  -e PYTHONPATH=/otel:/app "$image" python tests/trace_probe.py
```
