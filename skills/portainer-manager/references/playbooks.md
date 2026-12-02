# 典型任务剧本（按场景查，不用整份读）

> 每条剧本都是可直接复制的命令序列。写操作一律先 `--dry-run`，确认后再加 `--yes`。
> 命令语义与参数见 `commands.md`；改单服务 vs 改栈的选择见 SKILL.md 第 2 章。

## 全量巡检

```bash
for c in health "stacks list" "services list" "nodes list" "tasks list --failed-only"; do
  echo "== $c"; python3 scripts/portainer.py $c; echo; done

# 期望副本 vs 实际运行（找 0/N 的服务）
python3 scripts/portainer.py --json services list \
  | jq -r '.[] | .Spec as $s
      | "\($s.Name)\t\($s.Mode.Replicated.Replicas // "global")"' | head -40
```

## 更新某个服务的镜像并重新部署

```bash
# 1) 先看当前镜像与栈文件
python3 scripts/portainer.py services get n8n
python3 scripts/portainer.py stacks file n8n

# 2) dry-run 看将提交的完整 compose（不会发请求）
python3 scripts/portainer.py stacks update n8n \
  --set-image n8n=ghcr.io/deluxebear/n8n:2.37.0 --dry-run

# 3) 确认无误后执行（会重新部署整个 n8n 栈）
python3 scripts/portainer.py stacks update n8n \
  --set-image n8n=ghcr.io/deluxebear/n8n:2.37.0 --yes

# 4) 核对：几十秒后用任务状态确认
python3 scripts/portainer.py tasks list --service n8n
python3 scripts/portainer.py services list --stack n8n
```

要强制拉新镜像（tag 不变但内容变了）时加 `--repull`（对应 `RepullImageAndRedeploy`，
`PullImage` 自 2.36 起已废弃）。

## 扩缩容

```bash
# 先看现在跑几个
python3 scripts/portainer.py services list --stack n8n

# 扩到 2 副本（走栈重新部署）
python3 scripts/portainer.py services scale n8n -r 2 --dry-run
python3 scripts/portainer.py services scale n8n -r 2 --yes

# 停机 = 副本数 0
python3 scripts/portainer.py services scale n8n -r 0 --yes
```

**注意**：`-r 0` 不是删除服务，服务定义还在，`services list` 仍能看到（`0/0`）。

## 服务起不来时排障

判读顺序（自上而下）：

```bash
# 1) 任务状态：failed / rejected / pending 还是 running？
python3 scripts/portainer.py tasks list --service <svc> --all
#    State.Message 里通常有直接原因（"No suitable node"、"no available port"、"shutdown"）

# 2) 看日志（一次看整栈最省事；单服务就换成服务名）
python3 scripts/portainer.py services logs --stack <栈名> --tail 100
#    只看最近 10 分钟：--since 支持 RFC3339 与 Unix 秒
python3 scripts/portainer.py services logs <svc> --since 2026-12-02T10:00:00Z --timestamps

# 3) 节点是否 ready / 是否 drain
python3 scripts/portainer.py nodes list

# 4) 镜像在不在、拉取失败没
python3 scripts/portainer.py images list --search <镜像名>

# 5) 端口冲突？ingress 里同端口被别的服务占了
python3 scripts/portainer.py services list | grep <端口>
```

常见对应关系：

| 现象 | 大概率原因 |
|---|---|
| `State=failed` 且 `Message` 含 `No suitable node` | 放置约束不满足（如 `node.role == manager` 但节点 drain） |
| `State=rejected` | 约束/资源不满足，任务被调度器拒绝 |
| 任务反复重建（同 Slot 多个任务） | 容器启动即退出，看日志末尾 |
| `Status=running/期望=0` | 期望副本数是 0（被 scale 到 0 或栈里 replicas: 0） |
| 服务存在但列表显示 `运行/期望 0/global` | global 模式没有固定目标，实际数等于节点数 |

## 给服务加环境变量 / 挂载 / 换镜像 / 改资源限制

改**单个**服务用 `svc edit`（直连 Docker，只重排这一个服务）；要保证栈文件同步时用
`stacks update --service`（改 compose，整栈重部署）。两者都支持 `--dry-run` 先看差异。

```bash
# ---- 环境变量 ----
python3 scripts/portainer.py svc edit cyber-security:api --set-env LOG_LEVEL=debug --dry-run
python3 scripts/portainer.py svc edit cyber-security:api --set-env LOG_LEVEL=debug --yes
python3 scripts/portainer.py svc edit cyber-security:api --unset-env OLD_FLAG --yes

# ---- 挂载（宿主绝对路径=bind，纯名字=volume；第三段 ro 即只读）----
python3 scripts/portainer.py svc edit cyber-security:api \
  --add-mount /data/cyber/uploads:/app/uploads \
  --add-mount /etc/localtime:/etc/localtime:ro \
  --add-mount appdata:/app/data            # 卷必须已存在，否则 Docker 报 no such volume
python3 scripts/portainer.py svc edit cyber-security:api --remove-mount /app/uploads --yes

# ---- 镜像 / 标签 / 资源限制 ----
python3 scripts/portainer.py svc edit cyber-security:api --set-image registry.x/y:2.1.0 --yes
python3 scripts/portainer.py svc edit cyber-security:api --add-label tier=backend --yes
python3 scripts/portainer.py svc edit cyber-security:api --limit-cpus 1.5 --limit-memory 1g --yes

# ---- 要让栈文件一起变（推荐在栈是唯一真相时用）----
python3 scripts/portainer.py stacks update cyber-security --service api \
  --set-env LOG_LEVEL=debug --add-mount /data/x:/app/x --dry-run
python3 scripts/portainer.py stacks update cyber-security --service api \
  --set-env LOG_LEVEL=debug --add-mount /data/x:/app/x --yes
```

注意：

- **`svc edit` 的改动不进栈文件**，下次 `stacks update`/scale 会把它覆盖回去。要长期生效就同步改栈文件。
- **加 bind 挂载的宿主目录必须已存在**，Docker 不会自动建宿主目录（卷则由驱动创建）。
- **改环境变量/挂载都会重建任务**（会话中断一次）。`start-first` 更新策略下旧容器会等新容器起来才停。
- 密码类值**不要**写进 `--set-env` 让它进 `ps`/shell history；用 Swarm secret：
  `secrets create` + 服务里的 `secrets:` 引用（见本文件「卷 / 网络 / Config / Secret / 仓库凭据」一节）。

## 整栈启停

```bash
python3 scripts/portainer.py stacks stop n8n  --yes   # StackStop：停掉全栈服务
python3 scripts/portainer.py stacks start n8n --yes   # StackStart：拉起全栈
```

这是官方 spec 的独立端点（`POST /api/stacks/{id}/{stop,start}`），**不是**把每个服务副本改 0。

## 从本地 compose 创建新栈

```bash
python3 scripts/portainer.py stacks create --name demo --file ./docker-compose.yml --dry-run
python3 scripts/portainer.py stacks create --name demo --file ./docker-compose.yml \
  --env TZ=Asia/Shanghai --yes
```

需要栈里的服务都挂在 `sf-net` 之类的**外部 overlay 网络**上时，compose 里要写：

```yaml
networks:
  sf-net:
    external: true
```

## 磁盘占用排查与清理

```bash
# 1) 看占用（宿主侧最准，Portainer 的 volumes 常缺 UsageData）
docker system df

# 2) Portainer 侧：最大的镜像 / 悬空镜像 / 未引用卷
python3 scripts/portainer.py images list --limit 20
python3 scripts/portainer.py images list --dangling
python3 scripts/portainer.py volumes list --dangling

# 3) 预览会删什么（dry-run 不需要 --yes）
python3 scripts/portainer.py images prune --all --dry-run
python3 scripts/portainer.py volumes list --dangling

# 4) 执行清理
python3 scripts/portainer.py images prune --all --yes    # 无容器引用的镜像
python3 scripts/portainer.py --json volumes list --dangling \
  | jq -r '.[].Name' | while read -r v; do
      python3 scripts/portainer.py volumes delete "$v" --yes
    done
```

`images prune` 默认只清**悬空**（无 tag）镜像；`--all` 才会连「有 tag 但无容器引用」的
备用镜像一起清——后者往往是你留着重滚的版本，所以要显式给 `--all`。

本环境的卷普遍没有 `UsageData`，所以大小/引用列显示 `-`，**不代表卷是空的**；
`volumes get <name>` 会反查真实在用容器，比 Docker 给的计数可靠。

## 卷 / 网络 / Config / Secret / 仓库凭据的日常操作

```bash
# --- 卷：建、查（反查在用容器）、删 ---
python3 scripts/portainer.py volumes create appdata --label env=prod
python3 scripts/portainer.py volumes get appdata       # 会列出哪些容器在挂它
python3 scripts/portainer.py volumes delete appdata --yes

# --- 网络：overlay 要加 --overlay（会自动带 Attachable）---
python3 scripts/portainer.py networks create app-net --overlay --subnet 10.0.20.0/24
python3 scripts/portainer.py networks get app-net
python3 scripts/portainer.py networks delete app-net --yes

# --- 镜像 ---
python3 scripts/portainer.py images pull nginx:1.27-alpine
python3 scripts/portainer.py images delete nginx:1.27-alpine --yes
python3 scripts/portainer.py images prune --all --dry-run   # 预览不需要 --yes
python3 scripts/portainer.py images prune --all --yes

# --- Config / Secret：内容从文件或 stdin 来，绝不走命令行 ---
python3 scripts/portainer.py configs create nginx-conf --from-file ./nginx.conf --stack myapp
python3 scripts/portainer.py configs get nginx-conf    # 列出引用它的服务
python3 scripts/portainer.py configs delete nginx-conf --yes

printf '%s' "$STRONG_PASSWORD" | python3 scripts/portainer.py secrets create db-pass --from-stdin
python3 scripts/portainer.py secrets get db-pass
python3 scripts/portainer.py secrets delete db-pass --yes

# --- 仓库凭据（口令从文件或 $PORTAINER_REGISTRY_PASSWORD 来）---
python3 scripts/portainer.py registries create \
  --name harbor --url registry.example.com:5000 --registry-username admin \
  --password-file /run/secrets/harbor-pass
python3 scripts/portainer.py registries delete harbor --yes
```

两个能省一轮试错的点：**config 与 secret 都是不可变对象**，没有 update——改内容只能建新对象
再更新引用它的服务；另外删除仍被服务引用的对象会 `409`，所以先跑 `get` 变体，它会告诉你
具体要更新哪些服务。
