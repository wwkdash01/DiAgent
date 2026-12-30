# DiAgent

基于 LangChain + LangGraph + DeepAgents 的智能体任务执行框架，通过 Docker 容器运行复杂的 AI 任务。

## 特性

- **多模型支持**: 支持 Ollama、vLLM、OpenAI 及兼容 API 的 LLM 提供商
- **MCP 集成**: 通过 langchain-mcp-adapters 连接外部工具服务器（支持 stdio、http 等协议）
- **DeepAgents 能力**: 集成规划、文件系统操作、子 Agent 委托等高级能力
- **Skills 系统**: 支持加载自定义技能模板（SKILL.md）
- **子 Agent 架构**: 支持配置多个专业子 Agent，主 Agent 按需委托任务
- **多触发方式**: 支持 once（单次）/ schedule（定时）/ interval（周期）执行
- **Docker 部署**: 开箱即用的容器化执行，无需本地环境配置

## 部署入口预检

在导入应用前使用标准库模块 `app.entry_capabilities.select(deployment)` 检查部署描述。
`framework` 显式选 `deepagents` 或 `pydantic-ai`，`entry` 选 `task` 或 `service`。
`entries` 可列一项或两项。每项都指定受审包名、传输、所需能力和该入口的包锁。
下例展示单项手动部署的声明投影，版本须与实际安装一致。

```json
{
  "framework": "deepagents", "entry": "task",
  "entries": {"task": {
    "package": "agent", "transport": "task-files", "requires": [],
    "lock": {"roots": [{"name": "agent"}], "packages": [{"manifest": {
      "kind": "harness", "name": "agent",
      "declaration": {"capabilities": [], "adapter": {
        "contract_version": "0.2", "id": "agent", "version": "1",
        "harness": "deepagents", "harness_version": "0.7.58",
        "transport": "task-files", "max_input_bytes": null
      }}
    }}]}
  }}
}
```

每项只认唯一带 adapter 的 harness 根包，普通依赖或其他入口不能补足能力。
Task 可声明 `task-files` 或 `jsonl-v1`，无需 HTTP。选择文本 Service 时声明
`service-http-v1`，使用 `POST /v1/chat/completions`。预检返回所选根的 declaration。
`select(deployment, managed=True)` 另核正整数输入上限、上下文隔离、工具拦截及取消确认。
实际受管执行仍须 Worker 核实完整包锁、授权和运行条件。

在启动手动命令之前将上述 JSON 作为 `DIAGENT_DEPLOYMENT` 环境变量传入。
现有手动命令仅实现 DeepAgents 文件任务和文本服务，要求 `requires` 为空。
所选实现缺失或不匹配时启动失败。未设置变量时保留旧手动用法，不能用于受管降级。

### 选择单框架依赖

默认 `FRAMEWORK=legacy` 沿用在线安装和 git、curl。显式 `pydantic-ai` 为 Python 3.12
Linux amd64 安装 Slim 2.84.0 和 OpenAI 客户端，不拉取 DeepAgents、平台 SDK 或工具。
在隔离构建目录中用已审核的 PyPI wheel 准备以下镜像。基础镜像须已缓存，两个入口共用依赖。
构建时只读挂载 `requirements/`，离线强制校验所有依赖的 SHA-256，缺包或平台不符即失败。

```sh
python -m pip download --only-binary=:all: --require-hashes -r requirements/pydantic-ai.txt -d requirements/wheels
docker build --platform linux/amd64 --network none --build-arg FRAMEWORK=pydantic-ai -f docker/agent-task/Dockerfile -t slim-task .
docker build --platform linux/amd64 --network none --build-arg FRAMEWORK=pydantic-ai -f docker/agent-service/Dockerfile -t slim-service .
docker run --rm --network none --entrypoint python -e PYTHONPATH=/app:/tests -e DIAGENT_TEST_FRAMEWORK=pydantic-ai -v "$PWD/tests:/tests:ro" slim-task -m unittest test_entry_capabilities test_slim_install
```

在对应环境中调用 `app.entry_capabilities.check_installed(deployment, managed=False)`，
先校验入口声明，再校验已装版本和实际导入。受管预检必须传 `managed=True`。
Slim 镜像仅验证装配，运行预检请覆盖默认启动命令。旧 Task 和 HTTP 命令仍仅支持 DeepAgents。
发布前核对版本、镜像摘要与词表等运行资源。回退时停止新选择，排空后恢复匹配的镜像与声明。

### DeepAgents 离线镜像

显式选择 `deepagents` 可在同一平台构建原生手动 Task 和 HTTP 入口。两个框架只共用
`requirements/common.txt` 内的基础版本和哈希，各自文件锁定剩余依赖。当前 DeepAgents 为
0.7.58，不安装 Pydantic AI。离线构建同样不装 Git 和 curl，依赖系统工具的旧任务仍使用 legacy。

```sh
python -m pip download --only-binary=:all: --require-hashes -r requirements/deepagents.txt -d requirements/wheels
for target in task service; do
  docker build --platform linux/amd64 --network none --build-arg FRAMEWORK=deepagents -f "docker/agent-$target/Dockerfile" -t "deep-$target" .
  docker run --rm --network none --entrypoint python -e PYTHONPATH=/app:/tests -e DIAGENT_TEST_FRAMEWORK=deepagents -v "$PWD/tests:/tests:ro" "deep-$target" -m unittest test_entry_capabilities test_deepagents_install
done
```

更换依赖时分别在干净环境下载并检查 wheel 来源、许可、版本和摘要，复核两种镜像的
`pip check`、声明版本及导入。升级前留存基镜像和应用镜像摘要。任一缺包或版本不匹配时停止
发布并恢复该入口的旧镜像和配套声明，不回退到另一框架。离线导入验证不覆盖首次模型调用。

## 快速开始

### 1. 准备配置文件

创建 `workspace/agent-task.json` 配置文件：

```json
{
  "models": {
    "default_model": "your-model",
    "models": {
      "your-model": {
        "provider": "openai",
        "model": "gpt-4o",
        "base_url": "https://api.openai.com/v1",
        "api_key": "sk-xxx"
      }
    }
  },
  "task": {
    "task": "你的任务描述",
    "model": "your-model"
  }
}
```

### 2. 构建 Docker 镜像

```bash
docker build -t agent-task:latest -f docker/agent-task/Dockerfile .
```

### 3. 运行任务

```bash
docker run --rm \
  -v $(pwd)/workspace:/workspace \
  -e TASK_CONFIG=/workspace/agent-task.json \
  agent-task:latest
```

或使用 docker-compose：

```bash
docker-compose up
```

## 配置文件详解

配置文件为 JSON 或 YAML 格式，包含 `models` 和 `task` 两个主要部分。

### models 配置

定义可用的 LLM 模型。

```json
{
  "models": {
    "default_model": "ecnu-max",
    "models": {
      "ecnu-max": {
        "provider": "openai",
        "model": "ecnu-max",
        "base_url": "https://chat.ecnu.edu.cn/open/api/v1",
        "api_key": "sk-xxx",
        "display_name": "ECNU Max",
        "context_length": 128000
      }
    }
  }
}
```

| 字段 | 类型 | 必填 | 说明 |
|------|------|------|------|
| `default_model` | string | 是 | 默认使用的模型 ID |
| `models` | object | 是 | 模型配置字典，key 为模型 ID |
| `models.<id>.provider` | string | 是 | 提供商：`openai` / `ollama` / `vllm` |
| `models.<id>.model` | string | 是 | 实际模型名称 |
| `models.<id>.base_url` | string | 是 | API 端点 URL |
| `models.<id>.api_key` | string | 否 | API 密钥 |
| `models.<id>.display_name` | string | 否 | 显示名称 |
| `models.<id>.context_length` | number | 否 | 上下文长度 |

### OpenAI 与 vLLM 的异步模型响应

Task 和聊天使用 Chat Completions 时，每次模型调用只接受一个候选。
请求可省略 `n`，显式值须为整数 1。候选索引可省略，显式值须为整数 0。
文本以非空内容和 `stop` 结束。工具步骤以 `tool_calls` 结束，按各工具
序号拼接参数，参数须为合法 JSON 对象。工具步骤完成不代表整轮完成。

流使用 UTF-8 的 SSE 数据事件，终止后须有独立的 `data: [DONE]` 及正常 EOF。
仅显式协商 `stream_options.include_usage=true` 时，允许在两者之间有一次
空候选用量事件。此前的片段仅可作部分展示。拒答、截断、重复键、尾后数据等
会中止该次尝试，客户端不会自动重试。这些约束不适用于 Ollama 原生接口。

### task 配置

定义要执行的任务。

```json
{
  "task": {
    "task": "帮我写一篇关于人工智能的论文",
    "model": "ecnu-max",
    "temperature": 0.7,
    "system_prompt": "你是一个专业的学术助手...",
    "workspace": "/workspace",
    "skills_dir": "skills",
    "skill_names": ["paper-structure", "experiment-design"],
    "mcp_config_path": "mcp_servers.json",
    "tools": [],
    "output": {
      "log_file": "task.log",
      "result_file": "task_result.md"
    },
    "output_dir": "output",
    "trigger": {
      "mode": "once"
    },
    "recursion_limit": 100,
    "subagents": []
  }
}
```

#### 基本字段

| 字段 | 类型 | 必填 | 默认值 | 说明 |
|------|------|------|--------|------|
| `task` | string | 是 | - | 任务描述，作为用户消息传给 Agent |
| `model` | string | 否 | `default_model` | 使用的模型 ID |
| `temperature` | number | 否 | `0.7` | 生成温度 (0-2) |
| `system_prompt` | string | 否 | 内置提示词 | 自定义系统提示词 |
| `recursion_limit` | number | 否 | `100` | Agent 递归/步数上限 |

#### 工作区配置

| 字段 | 类型 | 必填 | 默认值 | 说明 |
|------|------|------|--------|------|
| `workspace` | string | 否 | `workspace` | 工作区根目录（容器内路径，如 `/workspace`） |
| `skills_dir` | string | 否 | `skills` | Skills 目录名（相对 workspace） |
| `skill_names` | array | 否 | `[]` | 启用的技能列表，空表示启用全部 |
| `mcp_config_path` | string | 否 | `""` | MCP 配置文件路径（相对 workspace），空表示不使用 MCP |
| `tools` | array | 否 | `[]` | 启用的工具名列表，空表示启用全部 |

#### 输出配置

| 字段 | 类型 | 必填 | 默认值 | 说明 |
|------|------|------|--------|------|
| `output.log_file` | string | 否 | `task.log` | 执行日志文件名 |
| `output.result_file` | string | 否 | `task_result.txt` | 最终结果文件名 |
| `output_dir` | string | 否 | 当前目录 | 输出目录（相对 workspace） |

#### 触发配置

| 字段 | 类型 | 必填 | 默认值 | 说明 |
|------|------|------|--------|------|
| `trigger.mode` | string | 否 | `once` | 触发模式：`once` / `schedule` / `interval` |
| `trigger.cron` | string | 否 | - | Cron 表达式（mode=schedule 时使用） |
| `trigger.interval_seconds` | number | 否 | - | 执行间隔秒数（mode=interval 时使用） |

### subagents 配置

定义可供主 Agent 调用的子 Agent。

```json
{
  "subagents": [
    {
      "name": "researcher",
      "description": "联网调研与文献资料收集",
      "prompt": "你是论文调研人员，专门负责联网搜索与资料收集...",
      "tools": [],
      "model": "ecnu-max",
      "mcp_config_path": "mcp_servers.json",
      "skills_dir": "skills",
      "skill_names": []
    }
  ]
}
```

| 字段 | 类型 | 必填 | 说明 |
|------|------|------|------|
| `name` | string | 是 | 子 Agent 名称（用于调用标识） |
| `description` | string | 是 | 描述（供主 Agent 决策是否调用） |
| `prompt` | string | 是 | 子 Agent 的系统提示词 |
| `tools` | array | 否 | 可用工具列表，空表示与主 Agent 一致 |
| `model` | string | 否 | 使用的模型，空表示与主 Agent 一致 |
| `mcp_config_path` | string | 否 | 独立的 MCP 配置路径 |
| `skills_dir` | string | 否 | Skills 目录 |
| `skill_names` | array | 否 | 启用的技能列表 |

### MCP 配置

MCP（Model Context Protocol）服务器配置文件，用于连接外部工具。

创建 `workspace/mcp_servers.json`：

```json
{
  "web-search": {
    "transport": "http",
    "url": "https://your-mcp-server/mcp",
    "headers": {
      "Authorization": "Bearer your_api_key"
    }
  }
}
```

| 字段 | 类型 | 必填 | 说明 |
|------|------|------|------|
| `transport` | string | 是 | 传输协议：`stdio` / `http` / `sse` / `websocket` |
| `url` | string | 是* | HTTP/SSE/WebSocket 类型的服务器 URL |
| `command` | string | 是* | stdio 类型的启动命令 |
| `args` | array | 否 | stdio 类型的命令参数 |
| `cwd` | string | 否 | stdio 类型的工作目录 |
| `headers` | object | 否 | HTTP 请求头 |

## Docker 运行

### 环境变量

| 变量 | 必填 | 默认值 | 说明 |
|------|------|--------|------|
| `TASK_CONFIG` | 是 | - | 任务配置文件路径（容器内路径） |
| `OUTPUT_DIR` | 否 | 配置中的 `output_dir` | 输出目录覆盖 |
| `TRIGGER_MODE` | 否 | 配置中的 `trigger.mode` | 触发模式覆盖 |
| `CRON` | 否 | 配置中的 `trigger.cron` | Cron 表达式覆盖 |
| `INTERVAL_SECONDS` | 否 | 配置中的 `trigger.interval_seconds` | 间隔秒数覆盖 |

### 使用 docker run

```bash
# 单次执行
docker run --rm \
  -v $(pwd)/workspace:/workspace \
  -e TASK_CONFIG=/workspace/agent-task.json \
  agent-task:latest

# 指定输出目录
docker run --rm \
  -v $(pwd)/workspace:/workspace \
  -e TASK_CONFIG=/workspace/agent-task.json \
  -e OUTPUT_DIR=/workspace/output \
  agent-task:latest

# 定时执行（每天 9 点）
docker run -d \
  -v $(pwd)/workspace:/workspace \
  -e TASK_CONFIG=/workspace/agent-task.json \
  -e TRIGGER_MODE=schedule \
  -e CRON="0 9 * * *" \
  agent-task:latest

# 周期执行（每小时）
docker run -d \
  -v $(pwd)/workspace:/workspace \
  -e TASK_CONFIG=/workspace/agent-task.json \
  -e TRIGGER_MODE=interval \
  -e INTERVAL_SECONDS=3600 \
  agent-task:latest
```

### 使用 docker-compose

```yaml
version: '3.8'

services:
  agent-task:
    build:
      context: .
      dockerfile: docker/agent-task/Dockerfile
    volumes:
      - ./workspace:/workspace
    environment:
      - TASK_CONFIG=/workspace/agent-task.json
```

```bash
docker-compose up --build
```

## 项目结构

```
DiAgent/
├── app/
│   ├── config.py            # 配置管理
│   ├── core/                 # Agent 核心
│   │   ├── agent.py          # AgentService
│   │   ├── preprocessor.py   # 请求预处理
│   │   └── response_formatter.py
│   ├── llm/                  # LLM 适配器
│   │   ├── factory.py        # LLM 工厂
│   │   ├── ollama_adapter.py
│   │   ├── vllm_adapter.py
│   │   └── openai_adapter.py
│   ├── mcp/                  # MCP 客户端
│   │   ├── client.py         # MCPClientManager
│   │   └── tool_registry.py
│   ├── middleware/           # 中间件
│   │   └── custom_middlewares.py
│   └── task/                 # 任务模式
│       ├── entrypoint.py     # 入口
│       ├── runner.py         # 任务执行器
│       ├── config_schema.py  # 配置 Schema
│       └── triggers.py       # 触发器
├── workspace/                # 工作区（挂载到容器）
│   ├── agent-task.json       # 任务配置
│   ├── mcp_servers.json      # MCP 配置
│   ├── skills/               # 技能目录
│   │   └── */SKILL.md
│   └── output/               # 任务输出
├── docker/
│   └── agent-task/
│       └── Dockerfile
├── docker-compose.yml
├── requirements.txt
└── README.md
```

## Skills 系统

Skills 是预定义的技能模板，Agent 执行任务时可以参考。每个技能是一个目录，包含 `SKILL.md` 文件。

```
workspace/skills/
├── paper-review/
│   └── SKILL.md          # 论文审阅技能
├── experiment-design/
│   └── SKILL.md          # 实验设计技能
└── paper-structure/
    └── SKILL.md          # 论文结构技能
```

在配置中通过 `skill_names` 指定要启用的技能：

```json
{
  "task": {
    "skill_names": ["paper-structure", "experiment-design"]
  }
}
```

## 完整配置示例

```json
{
  "models": {
    "default_model": "ecnu-max",
    "models": {
      "ecnu-max": {
        "provider": "openai",
        "model": "ecnu-max",
        "base_url": "https://chat.ecnu.edu.cn/open/api/v1",
        "api_key": "sk-xxx",
        "context_length": 128000
      }
    }
  },
  "task": {
    "task": "帮我写一篇关于图像加密的论文",
    "model": "ecnu-max",
    "temperature": 0.7,
    "system_prompt": "你是论文编写项目的协调者...",
    "workspace": "/workspace",
    "skills_dir": "skills",
    "mcp_config_path": "",
    "output": {
      "log_file": "task.log",
      "result_file": "task_result.md"
    },
    "output_dir": "output",
    "trigger": {
      "mode": "once"
    },
    "recursion_limit": 100,
    "subagents": [
      {
        "name": "researcher",
        "description": "联网调研与文献资料收集",
        "prompt": "你是论文调研人员...",
        "model": "ecnu-max",
        "mcp_config_path": "mcp_servers.json"
      },
      {
        "name": "writer",
        "description": "论文撰写与修改",
        "prompt": "你是论文编写者...",
        "model": "ecnu-max",
        "skill_names": ["paper-structure", "experiment-design"]
      },
      {
        "name": "reviewer",
        "description": "论文审核",
        "prompt": "你是论文审核员...",
        "model": "ecnu-max",
        "skill_names": ["paper-review"]
      }
    ]
  }
}
```

## 可选文本入口 service-http-v1

仅在选择该入口时使用 `POST /v1/chat/completions`。Task 文件、JSONL 和事件有各自的协议。
例如向已配置的模型发送以下 JSON，省略 `stream` 则返回普通答复。

```json
{"model":"ecnu-max","messages":[{"role":"user","content":"你好"}],"n":1,"stream":true}
```

请求的 `n` 可省，只接受整数 1。普通答复及每个文本流数据帧恰有一项 `choices`，
`index` 可省，显式值必须是整数 0。不要发送重复键。普通答复要求非空
`assistant` 文本和 `finish_reason: "stop"`。流式候选按序拼接 `delta.content`，
以一次 `stop` 和独立的 `data: [DONE]` 结束。外层没有空候选用量帧。
工具和推理提示不计入答复。带工具时只在根运行正常结束后发最终文本。
此入口要求能校验模型步骤的 OpenAI 或 vLLM 客户端，暂不接受 Ollama。

中断或坏尾时丢弃未完成片段。仅完整答复和本轮用户消息成对写入有效会话。
服务端提交后仍可能断连，不能自动重放。文本结束不证明工具获权、业务成功、
执行终态或实例释放。受管执行的许可、取消和释放仍由 DiOS 与 Worker 负责。

## 手动服务会话

每个手动应用在启动时创建独立的内存历史。聊天和会话管理接口使用同一个应用的存储。
省略 `session_id` 时只运行本轮。会话号用于应用内检索，不能作为身份或授权凭证。
首次回复前可按已知会话号删除在途历史。删除、到期、淘汰或退出后，迟到回复不会重建记录。
应用重启会清空历史。受管执行不复用手动历史，缺少手动存储时会话接口返回 503。

## License

MIT
