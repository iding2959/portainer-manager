# 命令全表（只读视图 + 写操作 + 服务名解析）

### 3.1 只读视图

| 命令 | 作用 |
|---|---|
| `health` | Portainer 版本 + Docker 引擎 + Swarm 拓扑 + 快照汇总 |
| `ping` | 只查 Portainer 存活（不碰 Docker） |
| `stacks list [--search S] [--status active\|inactive]` | 栈清单（ID/名称/类型/环境/状态/Git/更新人） |
| `stacks get <id\|name>` | 栈详情 |
| `stacks file <id\|name> [--save PATH]` | 打印或保存栈的 compose 原文 |
| `services list [--stack S] [--search S]` | 服务清单（栈/服务/模式/**运行-期望副本**/端口/镜像） |
| `services get <svc>` | 服务详情（含 40 个环境变量） |
| `services logs <svc> [--tail N] [--since TS] [--until TS] [--timestamps]` | 服务日志（最新任务容器，已剥 Docker 帧头） |
| `services logs --stack S [--tail N]` | **一次看整栈**所有服务的日志，每段带服务名/容器/节点分隔 |
| `nodes list` / `nodes get <id\|host>` | 节点（角色/状态/可用性/CPU/内存/引擎） |
| `tasks list [--service S] [--state S] [--failed-only] [--all]` | 任务（默认隐藏 shutdown 历史） |
| `containers list [--all] [--stack S] [--search S]` | 容器（含栈归属、健康状态） |
| `networks list [--scope local\|swarm]` / `networks get <name>` | 网络（含接入容器与 IPv4） |
| `volumes list [--dangling] [--search S] [--stack S]` / `volumes get <name>` | 卷；`get` 会反查在用容器 |
| `images list [--search S] [--dangling] [--limit N]` | 镜像（按体积降序，查磁盘占用） |
| `configs list [--search S]` / `configs get <name>` | Swarm config；`get` 反查引用它的服务 |
| `secrets list [--search S]` / `secrets get <name>` | Swarm secret（值不可读）；`get` 反查引用服务 |
| `endpoints list` | Portainer 环境列表与快照 |
| `settings show` | Portainer 公开设置 |
| `users list` / `teams list` | 用户（Role 1=admin 2=user）/ 团队 |
| `registries list` | 镜像仓库（**凭据已脱敏**） |

### 3.2 写操作（增删改，全部需 `--yes`）

| 资源 | 创建 | 修改 | 删除 |
|---|---|---|---|
| **栈** | `stacks create --name N --file PATH` | `stacks update <s> --file PATH \| --set-image SVC=IMG [--prune] [--repull]` | `stacks delete <s>` |
| **服务（单服务，直连）** | （随栈创建） | `svc edit <svc> --set-env K=V \| --unset-env K \| --set-image IMG \| --add-mount SRC:DST[:ro] \| --remove-mount DST \| --add-label K=V \| --limit-cpus N \| --limit-memory 512m` | （随栈删除） |
| **服务（副本数）** | — | `services scale <svc> -r N`（走栈重部署） | — |
| **栈内单服务** | — | `stacks update <s> --service SVC --set-env K=V [--add-mount ...]`（改栈文件，保证同步） | — |
| **卷** | `volumes create <name> [--driver] [--label K=V] [--opt K=V]` | （Docker 卷不可改，只能重建） | `volumes delete <name>` |
| **网络** | `networks create <name> [--overlay] [--subnet CIDR] [--internal]` | （Docker 网络不可改） | `networks delete <name>` |
| **镜像** | `images pull <ref>` | — | `images delete <ref>` / `images prune [--all]` |
| **Config** | `configs create <name> --from-file PATH \| --from-stdin` | （Docker 不可改，需重建） | `configs delete <name>` |
| **Secret** | `secrets create <name> --from-file PATH \| --from-stdin` | （Docker 不可改，需重建） | `secrets delete <name>` |
| **仓库凭据** | `registries create --name --url [--username]` | — | `registries delete <registry>` |
| **任意** | | | `raw <METHOD> <PATH>`（写方法需 --yes） |

补充：整栈启停 `stacks start|stop <stack>`；所有写操作支持 `--dry-run`
（`stacks delete/start/stop` 除外），零成本看将提交的请求体。

**为什么口令/password 一律不给命令行参数**：`images`/`configs`/`secrets`/`registries` 的
敏感内容只从 `--from-file`、`--from-stdin` 或环境变量读。命令行参数会留在 shell history
和 `ps` 输出里，等于泄漏。

### 3.3 服务名解析（三级匹配）

Docker 里服务全名是 `<栈名>_<服务名>`，CLI 三种写法都认：

```bash
python3 scripts/portainer.py services get n8n_n8n    # 全名（最稳）
python3 scripts/portainer.py services get n8n        # 栈内简称（栈唯一时可用）
python3 scripts/portainer.py services get n8n:n8n    # 栈:服务（跨栈重名时用）
```

简称命中多个服务时报错并列出全名。无栈服务（如 `sandbox-api`）只能用全名。

