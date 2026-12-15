# DiAgent 镜像构建与测试基线

2026-12-15 在 Linux/arm64 上构建了两组共五个镜像。DSH 候选版在 Linux 容器内运行全套测试，988 项通过、1 项跳过。macOS 主机初测 31 项失败，缩短源码目录路径后全量复测 970 项通过、19 项跳过、无失败。下文分别记录构建和源码测试，尚未验证镜像在目标环境的运行、切换或回滚。

## 源码与构建输入

[DiOS ec93881](https://github.com/HQIT/DiOS/tree/ec93881b8f556b5124d97acbcb02df5dac65380e) 的 `DiAgent` gitlink 指向下表锁定版。在该 DiOS 提交上执行 `git ls-tree HEAD DiAgent` 可核对。候选版单独构建，未变更 gitlink。

| DiAgent | 完整提交 | 依赖输入及文件 SHA-256 |
| --- | --- | --- |
| 锁定版 Python | `5e22fb3164099e6945c09b23f59bfb06ce2d7deb` | `requirements.txt` · `4df3c842eda336df94a327db3e9c4d7966b7106fa751fd783fb6bd7a2cb4d018` |
| 候选版 TypeScript + DSH | `cb7c894cb7ec6e3b03ba83c0ef15bef52cf02416` | `package-lock.json` · `b12128e90f465022996474c3ebcdd7b933a8e86c732ef103572d5d0a75d4a17a` |

构建日志中解析到的基础镜像如下。

- `python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016`
- `node:24-bookworm-slim@sha256:f3690d9da7fcdea20facb2f14f08cbd0f6e442164d8b4bae44f11e850597b48f`
- `docker:28-cli@sha256:625d9431a9f54c5a2bc90f24f0e1c3d55b1349fd857dd85035f98c2c9acbdd4d`（仅 control）

## 本地镜像

| 版本 | Dockerfile 目录 | 构建目标 | Docker 本地镜像 ID |
| --- | --- | --- | --- |
| 锁定 | agent-task | 默认 | `sha256:23c3c9ee3eb0fdf9f59f3acce5b6cd4cedce3c0d32416e5fefc00503caa09b81` |
| 锁定 | agent-service | 默认 | `sha256:d84cd3d15428874dfa4e2c587f3d86cd45672329548f2d5ceb5296b8a215eefb` |
| 候选 | agent-task-dsh | task-base | `sha256:e6c2f1287aa471063fd2ede2b67386eb03a3f61d5c57d28e8b09049c4245d971` |
| 候选 | agent-task-dsh | service | `sha256:9b7c6846ee595989020bcadf0035ae538c0cf322a165d0b7b2cd09900b0c8001` |
| 候选 | agent-task-dsh | control | `sha256:72994b8b148f13bb9b3b1e9050447416d62448209f56079c2fc823c2f135b4a4` |

五个 ID 均与本次 BuildKit 输出的 `exporting manifest list` 一致。未推送或核对远端仓库摘要。基础镜像标签、系统包和 Python 依赖解析可能变化，复跑时需重新记录 ID。此处未覆盖 CI 的 linux/amd64 构建。

在含上述两个提交的 DiAgent 仓库运行以下 Bash 命令。用独立源码目录隔离构建上下文，先构建再安装主机测试依赖。

```bash
set -eu
lab=$(mktemp -d)
mkdir "$lab/locked" "$lab/dsh" "$lab/linux"
git archive 5e22fb3 | tar -xf - -C "$lab/locked"
git archive cb7c894 | tar -xf - -C "$lab/dsh"
git archive cb7c894 | tar -xf - -C "$lab/linux"
shasum -a 256 "$lab/locked/requirements.txt" "$lab/dsh/package-lock.json"

build_image() {
  context=$1
  tag=$2
  shift 2
  docker build --platform linux/arm64 --progress=plain -t "$tag" "$@" "$context"
  docker image inspect --format '{{.Id}} {{.Os}}/{{.Architecture}}' "$tag"
}
for name in task service; do
  build_image "$lab/locked" "diagent:5e22fb3-$name" \
    -f "$lab/locked/docker/agent-$name/Dockerfile"
done
for name in task-base service control; do
  build_image "$lab/dsh" "diagent:cb7c894-$name" \
    -f "$lab/dsh/docker/agent-task-dsh/Dockerfile" --target "$name"
done
```

## 候选版源码测试

锁定版没有 `package.json`，未执行 npm 测试。以下三次均安装了 675 个包，`npm test` 先运行 `tsc -p tsconfig.json`，再运行 `node --test --test-concurrency=1 tests/*.test.mjs`。三次编译均通过，取消与 TODO 均为 0。

| 环境 | 总数 | 通过 | 失败 | 跳过 |
| --- | ---: | ---: | ---: | ---: |
| macOS，Node 26.14.0，源码目录 29 字节 | 989 | 939 | 31 | 19 |
| macOS，Node 26.14.0，源码目录 16 字节 | 989 | 970 | 0 | 19 |
| Linux/arm64，Node 24，容器 root，工作目录 `/app` | 989 | 988 | 0 | 1 |

沿用上一步的 `lab`，两组命令独立执行。先运行 Linux 对照。

```bash
docker run --rm --platform linux/arm64 -v "$lab/linux:/app" -w /app \
  node:24-bookworm-slim sh -ec \
  'npm ci --no-audit --no-fund --ignore-scripts && npm test'
```

主机运行前记录源码目录的绝对路径字节数。不同长度会影响结果。

```bash
(
  cd "$lab/dsh"
  node -p 'Buffer.byteLength(process.cwd())'
  npm ci --no-audit --no-fund --ignore-scripts --prefer-offline && npm test
)
```

### 失败与复查

主机失败均在 [task-api-host-tools-resume.test.mjs](../tests/task-api-host-tools-resume.test.mjs)。第 178 行首次提交预期 HTTP 202，实际 500，响应为 `Model socket path exceeds AF_UNIX limit; use a shorter task root or brokerSocketDir`。其余失败表现为 27 项路径参数为 undefined、2 项无法读取 localGrant、1 项预期 409 收到 404。

测试在当前工作目录创建 `.cache/host-resume-XXXXXX`。[TaskJobs](../src/task-api/jobs.ts) 拼出的 `/.cache/host-resume-XXXXXX/jobs/<36 字节 UUID>/control/model.sock` 占 87 字节。[openTaskBroker](../src/task-api/broker.ts) 对超过 104 字节的路径返回 500。本次主机目录占 29 字节，合计 116 字节，容器内合计 91 字节。单改 TMPDIR 不会改变已有源码目录的位置。

在同一 macOS 主机和 Node 26.14.0 下，用相同安装选项将同一提交放在 16 字节的绝对路径中，模型 socket 路径缩短至 103 字节。定向测试 112 项全部通过，全量复测 970 项通过，原先失败的 31 项在两轮复测中均通过，两次主机全量测试跳过的 19 项相同。结果支持路径长度导致首个提交失败并影响后续断言，未发现需要更换 Node 版本的证据。复跑时在仓库根目录执行下列命令，`SHORT_PARENT` 指向已有的可写短目录。源码须直接解压到新目录根部。

```bash
short=$(mktemp -d "${SHORT_PARENT:?}/XXX")
git archive cb7c894 | tar -xf - -C "$short"
(
  set -e
  cd "$short"
  node -e 'const n = Buffer.byteLength(process.cwd()); console.log(n); if (n > 16) process.exit(1)'
  npm ci --no-audit --no-fund --ignore-scripts --prefer-offline
  npm run build && node --test tests/task-api-host-tools-resume.test.mjs
  npm test
)
```

### 跳过条件

- macOS 跳过 16 项 Linux 专用测试，包括 `dsh-service` 的 11 项 Chat shell 场景、`task-custom-skills` 的 1 项跨进程恢复、`task-host-tools` 的 2 项代理与恢复、`task-result-protocol` 的 2 项 shell 相关测试。另有 `dsh-task` 的 3 项模型桥接测试要求 Linux 且 UID 为 0。
- Linux 仅跳过 `dsh-service` 中的 `Chat rejects shell selection on a non-Linux host`，该用例仅在非 Linux 主机执行。
