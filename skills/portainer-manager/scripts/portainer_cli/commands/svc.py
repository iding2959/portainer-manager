"""svcupdate：直接改 Swarm 服务（不经栈），走 Docker 透传 `/services/{id}/update`。

与 `stacks update` 的分工：

| 场景 | 用哪个 | 为什么 |
|---|---|---|
| 只想动一个服务（加环境变量、加挂载、换镜像、改资源限制） | **这里** | 只重排这一个服务的任务，其余服务不动 |
| 要改多个服务 / 改网络与卷的顶层定义 / compose 是唯一真相 | `stacks update` | 栈文件跟进，避免下次重部署把改动覆盖回去 |

实测事实（2026-12-02，2.39.0 / 2.39.4）：Docker 透传层**放行 POST**，
`POST /api/endpoints/{id}/docker/services/{svc}/update?version=N` 返回真实响应；
`PUT /services/{id}` 仍是 404（Docker 本身只有 POST update 这一种写法）。

Docker 的语义是「整体替换 Spec」：这里先 GET 当前服务、在内存里改 Spec、
再把整份 Spec + 当前 `Version.Index` 回填。版本号是乐观锁，被别人改过会 500，
所以失败时提示重试而不是盲目重跑。
"""

import copy
import json
from typing import Any, Dict, List, Optional, Tuple

from .. import ApiError, EXIT_OK, UsageError, add_sub
from ..config import Config
from ..http import docker_path, request, require_ok
from ..output import dump_json, print_table, strip_digest
from ..resolve import resolve_service


# 一次 update 后回读几次确认新任务起来（Swarm 需要几秒到几十秒）
VERIFY_ROUNDS = 6


def _spec_env(container: Dict[str, Any]) -> List[str]:
    return list(container.get("Env") or [])


def _apply_env(spec: Dict[str, Any], set_pairs: List[Tuple[str, str]], unset: List[str]) -> List[str]:
    """在 Spec 的 ContainerSpec.Env 上改。返回变更说明，供 dry-run 与回读比对。"""
    container = ((spec.get("TaskTemplate") or {}).get("ContainerSpec") or {})
    env = _spec_env(container)
    notes: List[str] = []
    index = {}
    for position, item in enumerate(env):
        index[item.split("=", 1)[0]] = position
    for name, value in set_pairs:
        entry = f"{name}={value}"
        if name in index:
            if env[index[name]] != entry:
                env[index[name]] = entry
                notes.append(f"env 改值 {name}")
        else:
            env.append(entry)
            index[name] = len(env) - 1
            notes.append(f"env 新增 {name}")
    for name in unset or []:
        if name in index:
            env.pop(index[name])
            index = {item.split("=", 1)[0]: pos for pos, item in enumerate(env)}
            notes.append(f"env 删除 {name}")
    container["Env"] = env
    spec["TaskTemplate"]["ContainerSpec"] = container
    return notes


def _mount_key(mount: Dict[str, Any]) -> str:
    return mount.get("Target") or ""


def _apply_mounts(
    spec: Dict[str, Any], mounts: List[Dict[str, Any]], remove: List[str]
) -> List[str]:
    """改 ContainerSpec.Mounts。宿主路径必须写成绝对路径，Docker 才认 bind。"""
    container = ((spec.get("TaskTemplate") or {}).get("ContainerSpec") or {})
    current = list(container.get("Mounts") or [])
    notes: List[str] = []
    by_target = {_mount_key(item): pos for pos, item in enumerate(current)}
    for mount in mounts:
        target = mount["Target"]
        if target in by_target:
            current[by_target[target]] = mount
            notes.append(f"mount 改 {target}")
        else:
            current.append(mount)
            by_target[target] = len(current) - 1
            notes.append(f"mount 新增 {target}")
    for target in remove or []:
        if target in by_target:
            current.pop(by_target[target])
            by_target = {_mount_key(item): pos for pos, item in enumerate(current)}
            notes.append(f"mount 删除 {target}")
    container["Mounts"] = current
    spec["TaskTemplate"]["ContainerSpec"] = container
    return notes


def _apply_image(spec: Dict[str, Any], image: str) -> List[str]:
    container = (spec.get("TaskTemplate") or {}).get("ContainerSpec") or {}
    current = strip_digest(container.get("Image") or "")
    if current == image:
        return []
    container["Image"] = image
    # ImageRef 是服务实际在跑的 sha；不清掉的话下一次 update 可能沿用旧摘要
    container.pop("ImageRef", None)
    spec["TaskTemplate"]["ContainerSpec"] = container
    return [f"image {current} -> {image}"]


def _apply_labels(spec: Dict[str, Any], pairs: List[Tuple[str, str]]) -> List[str]:
    container = ((spec.get("TaskTemplate") or {}).get("ContainerSpec") or {})
    labels = dict(container.get("Labels") or {})
    service_labels = dict(spec.get("Labels") or {})
    notes: List[str] = []
    for name, value in pairs:
        # 容器级标签影响 UI 里按栈过滤容器；服务级标签影响 `docker service ls --filter`
        if name.startswith("service:"):
            service_labels[name[len("service:"):]] = value
            notes.append(f"service label {name[8:]}")
        else:
            labels[name] = value
            notes.append(f"container label {name}")
    container["Labels"] = labels
    spec["TaskTemplate"]["ContainerSpec"] = container
    spec["Labels"] = service_labels
    return notes


def _apply_resources(spec: Dict[str, Any], args: Any) -> List[str]:
    resources = (((spec.get("TaskTemplate") or {}).get("Resources") or {}))
    limits = dict(resources.get("Limits") or {})
    reservations = dict(resources.get("Reservations") or {})
    notes: List[str] = []
    if args.limit_cpus is not None:
        limits["NanoCPUs"] = int(float(args.limit_cpus) * 1e9)
        notes.append(f"cpu limit {args.limit_cpus}")
    if args.limit_memory:
        limits["MemoryBytes"] = parse_bytes(args.limit_memory)
        notes.append(f"mem limit {args.limit_memory}")
    if args.reserve_memory:
        reservations["MemoryBytes"] = parse_bytes(args.reserve_memory)
        notes.append(f"mem reserve {args.reserve_memory}")
    if notes:
        if limits:
            resources["Limits"] = limits
        if reservations:
            resources["Reservations"] = reservations
        spec["TaskTemplate"]["Resources"] = resources
    return notes


def parse_bytes(text: str) -> int:
    """接受 512m / 2g / 1024 / 1.5GiB 这类写法（Docker 用二进制单位）。"""
    value = str(text).strip().lower()
    units = {"k": 1024, "m": 1024 ** 2, "g": 1024 ** 3, "t": 1024 ** 4}
    for suffix in ("b", "ib"):
        if value.endswith(suffix):
            value = value[: -len(suffix)]
            break
    multiplier = 1
    if value and value[-1] in units:
        multiplier = units[value[-1]]
        value = value[:-1]
    try:
        return int(float(value) * multiplier)
    except ValueError as exc:
        raise UsageError(f"无法解析容量 {text!r}，用 512m / 2g / 1024 这类写法") from exc


def parse_mount(spec: str) -> Dict[str, Any]:
    """`/host/path:/container/path[:ro]` 或 `name:/container/path[:ro]` → Docker Mount。

    以 / 开头的是 bind（宿主目录），否则是 volume（必须已存在或由 compose 声明）。
    bind 非要不存在会失败，所以只校验格式、存在性交给 Docker 报错。
    """
    parts = spec.split(":")
    if len(parts) < 2 or not parts[1].startswith("/"):
        raise UsageError(
            f"挂载要写成 源:目标[:ro]，目标必须是绝对路径，收到: {spec!r}\n"
            "例：/data/app:/app/data:ro  或  appdata:/data"
        )
    source, target = parts[0], parts[1]
    mode = parts[2] if len(parts) > 2 else ""
    mount: Dict[str, Any] = {"Target": target}
    if source.startswith("/"):
        mount["Type"] = "bind"
        mount["Source"] = source
    else:
        mount["Type"] = "volume"
        mount["Source"] = source
    if mode:
        mount["ReadOnly"] = "ro" in mode.split(",")
    return mount


def _fetch_service(cfg: Config, service_ref: str) -> Dict[str, Any]:
    return resolve_service(cfg, service_ref)


def _diff_note(notes: List[str]) -> None:
    for note in notes:
        print(f"  · {note}")


def edit_service(cfg: Config, args: Any) -> int:
    """服务定义修改的统一入口：先算出新 Spec，dry-run 可看，--yes 才提交。"""
    service = _fetch_service(cfg, args.service)
    service_id = service.get("ID")
    name = (service.get("Spec") or {}).get("Name") or service_id
    spec = copy.deepcopy(service.get("Spec") or {})
    version = (service.get("Version") or {}).get("Index") or 0

    notes: List[str] = []
    if args.set_env:
        bad = [item for item in args.set_env if "=" not in item]
        if bad:
            raise UsageError(f"--set-env 需要 KEY=VALUE 形式，收到: {', '.join(bad)}")
        notes += _apply_env(spec, [tuple(item.split("=", 1)) for item in args.set_env], [])
    if args.unset_env:
        notes += _apply_env(spec, [], list(args.unset_env))
    if args.set_image:
        notes += _apply_image(spec, args.set_image)
    if args.add_mount:
        notes += _apply_mounts(spec, [parse_mount(item) for item in args.add_mount], [])
    if args.remove_mount:
        notes += _apply_mounts(spec, [], list(args.remove_mount))
    if args.add_label:
        bad = [item for item in args.add_label if "=" not in item]
        if bad:
            raise UsageError(f"--add-label 需要 KEY=VALUE 形式，收到: {', '.join(bad)}")
        notes += _apply_labels(spec, [tuple(item.split("=", 1)) for item in args.add_label])
    notes += _apply_resources(spec, args)

    if not notes:
        raise UsageError("没有要改的内容：给 --set-env/--unset-env/--set-image/--add-mount 之一")
    if not args.yes and not args.dry_run:
        print(f"将修改服务 '{name}'（id={service_id}，当前版本 {version}）：")
        _diff_note(notes)
        raise UsageError(
            "只作用于这一个服务，不重排其他服务，但仍会重建它的任务（会话会中断一次）。"
            "确认后加 --yes；先加 --dry-run 看将提交的完整 Spec"
        )

    body = {
        "version": version,
        "Name": spec.get("Name"),
        "Labels": spec.get("Labels") or {},
        "TaskTemplate": spec.get("TaskTemplate") or {},
        "Mode": spec.get("Mode") or {"Replicated": {"Replicas": 1}},
        "UpdateConfig": spec.get("UpdateConfig") or {},
        "RollbackConfig": spec.get("RollbackConfig") or {},
        "EndpointSpec": spec.get("EndpointSpec") or {},
    }
    path = docker_path(cfg, f"services/{service_id}/update") + f"?version={version}"

    if args.dry_run:
        print(f"将 POST {path}")
        _diff_note(notes)
        if args.json:
            dump_json(body)
        else:
            container = (body["TaskTemplate"].get("ContainerSpec") or {})
            print("\n变更后的容器定义（节选）：")
            dump_json({
                "Image": strip_digest(container.get("Image") or ""),
                "Env": container.get("Env") or [],
                "Mounts": container.get("Mounts") or [],
                "Labels": container.get("Labels") or {},
            })
        return EXIT_OK

    try:
        payload = require_ok(request(cfg, "POST", path, data=body)).json()
    except ApiError as exc:
        if "update out of sequence" in str(exc).lower() or "500" in str(exc):
            raise ApiError(
                f"{exc}\n（Swarm 版本号被别人改过了：这是乐观锁，重新执行一次即可拿到最新版本号）"
            ) from exc
        raise

    print(f"服务 '{name}' 已提交更新，Docker 会滚动重建它的任务：")
    _diff_note(notes)
    if args.json:
        dump_json(payload)
    print("\n用 `services list --stack <栈>` 或 `tasks list --service %s` 核对新任务状态" % name)
    return EXIT_OK


def register(subparsers: Any, common: Any) -> None:
    parser = add_sub(
        subparsers,
        "svc",
        "直接改单个服务（不经栈；推荐用于加环境变量/挂载/换镜像）",
        common,
    )
    sub = parser.add_subparsers(dest="action", metavar="<动作>")

    editor = add_sub(sub, "edit", "改服务定义（需 --yes；--dry-run 先看差异）", common)
    editor.add_argument("service", help="服务全名 / 栈内简称 / 栈:服务")
    editor.add_argument("--set-env", action="append", metavar="K=V", help="新增或覆盖环境变量，可重复")
    editor.add_argument("--unset-env", action="append", metavar="K", help="删除环境变量，可重复")
    editor.add_argument("--set-image", metavar="IMG", help="换镜像（不带 @sha256 摘要）")
    editor.add_argument(
        "--add-mount", action="append", metavar="SRC:DST[:ro]",
        help="加挂载：宿主绝对路径或卷名 : 容器内绝对路径 [:ro]，可重复",
    )
    editor.add_argument("--remove-mount", action="append", metavar="DST", help="按容器内路径删挂载，可重复")
    editor.add_argument(
        "--add-label", action="append", metavar="K=V",
        help="加容器标签；写 service:K=V 则加到服务级标签，可重复",
    )
    editor.add_argument("--limit-cpus", metavar="N", help="CPU 上限，如 1.5（写进 Resources.Limits.NanoCPUs）")
    editor.add_argument("--limit-memory", metavar="SIZE", help="内存上限，如 512m / 2g")
    editor.add_argument("--reserve-memory", metavar="SIZE", help="内存预留（调度依据），如 256m")
    editor.add_argument("--dry-run", action="store_true", help="只打印变更与将提交的 Spec")
    editor.add_argument("--yes", action="store_true", help="确认提交（会重建该服务的任务）")
    editor.set_defaults(func=edit_service)