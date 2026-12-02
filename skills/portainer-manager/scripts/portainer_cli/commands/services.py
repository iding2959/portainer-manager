"""services：Swarm 服务视图（只读 + 经栈回写的扩缩容）。

⚠️ 关键限制：Portainer 的 Docker 代理层**不放行 PUT/POST**（`404 page not found`），
所以「扩缩容」走改栈文件重新部署（`stacks update`，本模块的 scale 就是这么做的），
而「改单服务的环境变量/挂载/镜像」走 `POST /services/{id}/update`（命令在 svc.py，即 `svc edit`）。

只读部分（list/get/logs）直接用 Docker 代理，信息最真。
"""

from typing import Any, Dict, List, Tuple

from .. import ApiError, EXIT_OK, UsageError, add_sub
from ..config import Config
from ..http import as_list, docker_get, docker_path, get_json, request, require_ok
from ..output import (
    dump_json,
    images_of,
    print_table,
    service_replicas,
    service_short_name,
    short_id,
    stack_of,
    strip_digest,
)
from ..resolve import all_services, resolve_service


def _replica_state(cfg: Config) -> Dict[str, Dict[str, int]]:
    """按 service id 统计任务数：running 与期望运行数。"""
    path = f"/api/endpoints/{cfg.endpoint_id}/docker/tasks"
    tasks = as_list(docker_get(cfg, "tasks"), path)
    stats: Dict[str, Dict[str, int]] = {}
    for task in tasks:
        service_id = task.get("ServiceID")
        if not service_id:
            continue
        bucket = stats.setdefault(service_id, {"running": 0, "desired": 0})
        state = (task.get("Status") or {}).get("State") or ""
        desired = task.get("DesiredState") or ""
        if state == "running":
            bucket["running"] += 1
        if desired == "running":
            bucket["desired"] += 1
    return stats


def _ports(service: Dict[str, Any]) -> str:
    ports = ((service.get("Endpoint") or {}).get("Ports") or [])
    if not ports:
        return "-"
    return ",".join(
        f"{item.get('PublishedPort')}->{item.get('TargetPort')}" for item in ports
    )


def list_services(cfg: Config, args: Any) -> int:
    services = all_services(cfg)
    if args.stack:
        services = [s for s in services if stack_of(s) == args.stack]
    if args.search:
        needle = args.search.lower()
        services = [
            s for s in services
            if needle in (s.get("Spec") or {}).get("Name", "").lower()
        ]
    stats = _replica_state(cfg)

    rows: List[List[Any]] = []
    for service in sorted(services, key=lambda s: (stack_of(s), (s.get("Spec") or {}).get("Name") or "")):
        mode, replicas = service_replicas(service)
        bucket = stats.get(service.get("ID") or "", {})
        running = bucket.get("running", 0)
        if mode == "global":
            replica_text = f"{running}/global"
        else:
            replica_text = f"{running}/{replicas if replicas is not None else 0}"
        rows.append([
            stack_of(service),
            service_short_name(service),
            mode,
            replica_text,
            _ports(service),
            images_of(service),
            short_id(service.get("ID")),
        ])

    if args.json:
        dump_json(services)
        return EXIT_OK
    print_table(
        ["栈", "服务", "模式", "运行/期望", "端口", "镜像", "服务ID"],
        rows,
        max_column_width=56,
    )
    print(f"\n共 {len(rows)} 个服务")
    return EXIT_OK


def get_service(cfg: Config, args: Any) -> int:
    service = resolve_service(cfg, args.service)
    if args.json:
        dump_json(service)
        return EXIT_OK

    spec = service.get("Spec") or {}
    container = ((spec.get("TaskTemplate") or {}).get("ContainerSpec") or {})
    mode, replicas = service_replicas(service)
    rows: List[List[Any]] = [
        ["服务ID", service.get("ID")],
        ["全名", spec.get("Name")],
        ["栈", stack_of(service)],
        ["模式", mode],
        ["副本", replicas if replicas is not None else "global（按节点数）"],
        ["版本", (service.get("Version") or {}).get("Index")],
        ["镜像", strip_digest(container.get("Image") or "")],
        ["端口", _ports(service)],
        ["约束", (spec.get("TaskTemplate") or {}).get("Placement", {}).get("Constraints") or "-"],
        ["更新时间", service.get("UpdatedAt")],
    ]
    update_status = service.get("UpdateStatus") or {}
    if update_status:
        rows.append([
            "最近更新",
            f"{(update_status.get('State') or '-')} {(update_status.get('Message') or '')}".strip(),
        ])
    print_table(["字段", "值"], rows, max_column_width=90)

    env = container.get("Env") or []
    if env:
        print(f"\n环境变量（{len(env)} 个；含密钥，谨慎外传）")
        print_table(["KEY=VALUE"], [[item] for item in env], max_column_width=100)
    return EXIT_OK


def scale_service(cfg: Config, args: Any) -> int:
    """扩缩容只能改栈文件后重新部署——代理层不放行 PUT /services。"""
    service = resolve_service(cfg, args.service)
    namespace = stack_of(service)
    if namespace == "-":
        raise UsageError(
            f"服务 '{service['Spec']['Name']}' 不属于任何栈（无 com.docker.stack.namespace 标签），"
            "无法通过栈更新改副本数；用 ssh 执行 docker service update 改"
        )
    if args.replicas < 0:
        raise UsageError("--replicas 不能为负")
    stack = _find_stack(cfg, namespace)
    content = (get_json(cfg, f"/api/stacks/{stack['Id']}/file") or {}).get("StackFileContent") or ""
    short_name = service_short_name(service)
    target = args.replicas

    if not args.yes and not args.dry_run:
        raise UsageError(
            f"把服务 '{short_name}'（栈 {namespace}）副本数改为 {target} 会重新部署整个栈，"
            "须显式加 --yes；先加 --dry-run 看将提交的栈文件"
        )

    new_content, changed = _set_replicas(content, short_name, target)
    if not changed and target != 0:
        raise UsageError(
            f"栈文件里没找到服务 '{short_name}' 的 deploy.replicas 行；"
            "若该服务是 global 模式或未声明 replicas，请直接编辑栈文件后用 stacks update --file"
        )

    path = f"/api/stacks/{stack['Id']}?endpointId={stack['EndpointId']}"
    body = {"StackFileContent": new_content, "Env": stack.get("Env") or [], "Prune": False}
    if args.dry_run:
        print(f"将 PUT {path}：{short_name} replicas -> {target}")
        dump_json({"StackFileContent": new_content, "Env": body["Env"], "Prune": False})
        return EXIT_OK

    require_ok(request(cfg, "PUT", path, data=body))

    # 同样回读校验：scale 以栈文件为准重新部署，写入没生效会静默沿用旧值（含旧镜像）。
    from .stacks import _verify_stack_file

    _verify_stack_file(cfg, stack["Id"], new_content, f"scale {short_name} -> {target}")
    if args.json:
        dump_json({"stack": stack["Id"], "service": short_name, "replicas": target})
    else:
        print(f"栈 '{namespace}' 已重新部署：{short_name} 目标副本数 {target}")
        print("用 `services list --stack %s` 核对运行数（重新部署需要几十秒）" % namespace)
    return EXIT_OK


def _find_stack(cfg: Config, name: str) -> Dict[str, Any]:
    from ..resolve import all_stacks

    for stack in all_stacks(cfg):
        if stack.get("Name") == name:
            return stack
    raise UsageError(f"服务所属栈 '{name}' 在 Portainer 里没有记录（可能由 docker CLI 直接部署）")


def _set_replicas(content: str, service: str, replicas: int) -> "tuple[str, bool]":
    """在目标服务块内改写 deploy.replicas；块内没有 replicas 就补一行。

    行级处理（标准库无 YAML）。流程分两步：先把内容切成 [(起始行, 结束行)] 的服务块区间，
    定位目标块；再在区间内找 replicas（有则改值，没有则插到 deploy: 下一行）。
    这样不会误伤顶层 networks:/volumes:，也不会重复插入。
    """
    lines = content.splitlines()
    service_indent = _service_block_indent(content)
    services_indent = _services_indent(content)

    # 1) 切出 services 块内的所有服务区间
    blocks: List[Tuple[int, int, str]] = []
    in_services = False
    current_start = -1
    current_name = ""
    for index, line in enumerate(lines):
        stripped = line.strip()
        indent = len(line) - len(line.lstrip())
        if stripped.startswith("services:"):
            in_services = True
            continue
        if not in_services:
            continue
        if stripped and indent <= services_indent:
            if current_start >= 0:
                blocks.append((current_start, index - 1, current_name))
                current_start = -1
            in_services = False
            continue
        if indent == service_indent and stripped.endswith(":") and not stripped.startswith("#"):
            if current_start >= 0:
                blocks.append((current_start, index - 1, current_name))
            current_start = index
            current_name = stripped[:-1].strip()
    if current_start >= 0:
        blocks.append((current_start, len(lines) - 1, current_name))

    target = None
    for begin, finish, name in blocks:
        if name == service:
            target = (begin, finish)
            break
    if target is None:
        return content, False

    begin, finish = target
    # 2) 区间内找 replicas
    for index in range(begin + 1, finish + 1):
        stripped = lines[index].strip()
        indent = len(lines[index]) - len(lines[index].lstrip())
        if stripped.startswith("replicas:") and indent > service_indent:
            lines[index] = " " * indent + f"replicas: {replicas}"
            return "\n".join(lines) + ("\n" if content.endswith("\n") else ""), True

    # 3) 没有 replicas：插到 deploy: 的下一行（保持同一缩进层级 +2）
    for index in range(begin + 1, finish + 1):
        stripped = lines[index].strip()
        indent = len(lines[index]) - len(lines[index].lstrip())
        if stripped == "deploy:":
            lines.insert(index + 1, " " * (indent + 2) + f"replicas: {replicas}")
            return "\n".join(lines) + ("\n" if content.endswith("\n") else ""), True

    return content, False


def _services_indent(content: str) -> int:
    """顶层 services: 的缩进（通常 0）。"""
    for line in content.splitlines():
        if line.strip().startswith("services:"):
            return len(line) - len(line.lstrip())
    return 0


def _service_block_indent(content: str) -> int:
    """探测 services: 下服务名的缩进量（见 stacks._service_block_indent 的同名逻辑）。"""
    in_services = False
    services_indent = 0
    for line in content.splitlines():
        stripped = line.strip()
        indent = len(line) - len(line.lstrip())
        if not in_services:
            if stripped.startswith("services:"):
                in_services = True
                services_indent = indent
            continue
        if not stripped or stripped.startswith("#"):
            continue
        if indent <= services_indent:
            return services_indent + 2
        if stripped.endswith(":"):
            return indent
    return 2


def strip_docker_frames(raw: bytes) -> str:
    """剥掉 Docker 流复用帧头（每 chunk 8 字节：stream | 000 | 4 字节长度）。

    不处理就是一串前导乱码（\x01\x00\x00\x00\x00\x00\x01\x26{...}）。
    结构不对（非 TTY 之外的容器、或端口返回纯文本）时原样解码，宁可多显示不要丢内容。
    """
    out = bytearray()
    index = 0
    size = len(raw)
    while index + 8 <= size:
        if raw[index] not in (0, 1, 2):
            out.extend(raw[index:])
            break
        length = int.from_bytes(raw[index + 4:index + 8], "big")
        body_start = index + 8
        if length == 0 or body_start + length > size:
            # 尾部截断（tail 正好切在帧中间）：把剩下的原样吐出来
            out.extend(raw[body_start:])
            break
        out.extend(raw[body_start:body_start + length])
        index = body_start + length
    else:
        if index < size:
            out.extend(raw[index:])
    return out.decode("utf-8", errors="replace")


def _service_containers(cfg: Config, service: Dict[str, Any]) -> List[Dict[str, Any]]:
    path = f"/api/endpoints/{cfg.endpoint_id}/docker/containers/json"
    containers = as_list(docker_get(cfg, "containers/json?all=1"), path)
    service_id = service.get("ID") or ""
    matched = [
        item
        for item in containers
        if (item.get("Labels") or {}).get("com.docker.swarm.service.id") == service_id
    ]
    # 新任务在前：同一服务重建后旧容器还在列表里，取错会看到旧日志
    matched.sort(key=lambda item: item.get("Created") or 0, reverse=True)
    return matched


def _fetch_logs(cfg: Config, container: Dict[str, Any], args: Any, node_name: str) -> str:
    container_id = container.get("Id")
    query = f"containers/{container_id}/logs?stdout=1&stderr=1&tail={args.tail}"
    if getattr(args, "timestamps", False):
        query += "&timestamps=1"
    else:
        query += "&timestamps=false"
    if getattr(args, "since", None):
        query += f"&since={args.since}"
    if getattr(args, "until", None):
        query += f"&until={args.until}"
    try:
        response = require_ok(request(cfg, "GET", docker_path(cfg, query)))
    except ApiError as exc:
        if "No such container" in str(exc):
            raise UsageError(
                f"容器 {str(container_id)[:12]} 运行在节点 '{node_name}'，"
                f"而当前 endpoint（#{cfg.endpoint_id}）的 agent 访问不到它。\n"
                "Portainer 的 containers/* 子端点只覆盖 agent 所在节点；多节点集群上要取日志，"
                f"请 SSH 到 '{node_name}' 执行 `docker logs {str(container_id)[:12]}`，"
                "或改为直连该节点的 agent。"
            ) from exc
        raise
    return strip_docker_frames(response.body)


def logs_service(cfg: Config, args: Any) -> int:
    """服务日志：按服务找容器再取日志（Docker 代理没有 /services/{id}/logs 的 GET 语义）。

    多节点限制：`/containers/...` 只能访问 agent 所在节点上的容器，跨节点取不到，
    会给出「去哪个节点 SSH 跑 docker logs」的明确提示（见 pitfalls 第 23 条）。

    `--stack` 时把该栈所有服务的日志都打出来，每段前加 `== 服务名 / 容器短 id ==` 分隔，
    这是排障时最常用的一次性看全栈方式。
    """
    targets: List[Dict[str, Any]] = []
    if getattr(args, "stack", None):
        stack_services = [s for s in all_services(cfg) if stack_of(s) == args.stack]
        if not stack_services:
            raise UsageError(f"栈 '{args.stack}' 下没有服务")
        targets = stack_services
    else:
        targets = [resolve_service(cfg, args.service)]

    printed = 0
    for service in targets:
        name = (service.get("Spec") or {}).get("Name") or service.get("ID")
        containers = _service_containers(cfg, service)
        if not containers:
            if args.stack:
                print(f"== {name}：当前没有容器（副本 0 或任务未起来） ==")
            else:
                raise UsageError(f"服务 '{name}' 当前没有容器（副本可能为 0）")
            continue
        container = containers[0]
        node_name = _node_hostname(container, cfg)
        if args.stack:
            print(f"== {name} / {str(container.get('Id'))[:12]} on {node_name} ==")
        print(_fetch_logs(cfg, container, args, node_name).rstrip("\n"))
        if args.stack:
            print()
        printed += 1

    if printed == 0:
        raise UsageError("没有取到任何容器日志")
    return EXIT_OK


def _node_hostname(container: Dict[str, Any], cfg: Config) -> str:
    """把容器标签里的 node id 换成可读主机名，报错时才有用。"""
    node_id = (container.get("Labels") or {}).get("com.docker.swarm.node.id") or ""
    if not node_id:
        return "(未知节点)"
    try:
        nodes = as_list(docker_get(cfg, "nodes"), f"/api/endpoints/{cfg.endpoint_id}/docker/nodes")
    except ApiError:
        return node_id[:12]
    for node in nodes:
        if node.get("ID") == node_id:
            return (node.get("Description") or {}).get("Hostname") or node_id[:12]
    return node_id[:12]


def _logs_dispatch(cfg: Config, args: Any) -> int:
    if not args.stack and not args.service:
        raise UsageError("services logs 需要指定服务，或用 --stack 看整栈")
    if args.stack and args.service:
        raise UsageError("services logs 的 service 与 --stack 只能二选一")
    return logs_service(cfg, args)


def register(subparsers: Any, common: Any) -> None:
    parser = add_sub(subparsers, "services", "Swarm 服务（列表/详情/扩缩容/日志）", common)
    sub = parser.add_subparsers(dest="action", metavar="<动作>")

    lister = add_sub(sub, "list", "服务列表（含运行/期望副本）", common)
    lister.add_argument("--stack", metavar="S", help="只看某个栈的服务")
    lister.add_argument("--search", metavar="S", help="按服务名模糊过滤")
    lister.set_defaults(func=list_services)

    getter = add_sub(sub, "get", "服务详情（含环境变量）", common)
    getter.add_argument("service", help="服务全名 / 栈内简称 / 栈:服务")
    getter.set_defaults(func=get_service)

    scaler = add_sub(sub, "scale", "改副本数（走栈重新部署，需 --yes）", common)
    scaler.add_argument("service", help="服务全名 / 栈内简称 / 栈:服务")
    scaler.add_argument("-r", "--replicas", type=int, required=True, help="目标副本数（0=停机）")
    scaler.add_argument("--dry-run", action="store_true", help="只打印将提交的栈文件")
    scaler.add_argument("--yes", action="store_true", help="确认执行（危险操作必需）")
    scaler.set_defaults(func=scale_service)

    logger = add_sub(sub, "logs", "查看服务日志（最新任务容器；--stack 看整栈）", common)
    logger.add_argument("service", nargs="?", help="服务全名 / 栈内简称 / 栈:服务（用 --stack 时可省）")
    logger.add_argument("--stack", metavar="S", help="一次看整栈所有服务的日志（与 service 二选一）")
    logger.add_argument("--tail", type=int, default=200, help="每个容器最近行数，默认 200")
    logger.add_argument("--since", metavar="TS", help="起始时间：Unix 秒或 RFC3339，如 2026-12-02T10:00:00Z")
    logger.add_argument("--until", metavar="TS", help="结束时间")
    logger.add_argument("--timestamps", action="store_true", help="每行带时间戳（默认不带）")
    logger.set_defaults(func=_logs_dispatch)