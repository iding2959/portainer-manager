"""compose 行级编辑：不引第三方 YAML，按「服务块 → 子键块」边界改写。

为什么要自己切块：CLI 必须保持「仅标准库」，而 compose 文件的缩进还不统一
（2 空格与 4 空格都见过），硬编码缩进会漏匹配。所以所有编辑都从文件本身探测缩进，
并且只动目标服务的目标子键，其余行原样保留（含注释与空行）。

三个易错点，都在这里统一处理：
1. 顶层 `networks:` / `volumes:` 也以冒号结尾，不能当服务名；
2. `environment` 可以是 list（`- K=V`）也可以是 map（`K: V`），两种都要认；
3. 追加列表项必须插在**子键块的最后一行之后**，否则会插到块外变成别的键的子项。
"""

from typing import Any, Dict, List, Optional, Tuple

from . import UsageError


# 服务块里合法的顶层子键：用于判断「子键块」的结束位置
SERVICE_KEYS = (
    "image", "build", "command", "entrypoint", "environment", "env_file", "labels",
    "ports", "expose", "volumes", "networks", "deploy", "restart", "healthcheck",
    "depends_on", "logging", "configs", "secrets", "ulimits", "privileged", "user",
    "working_dir", "hostname", "extra_hosts", "dns", "sysctls", "cap_add", "cap_drop",
    "devices", "tmpfs", "stdin_open", "tty", "init", "stop_grace_period", "container_name",
)


class ComposeFile:
    """一份 compose 文本 + 从文本里探测出来的缩进层级。"""

    def __init__(self, text: str) -> None:
        self.text = text
        self.lines: List[str] = text.splitlines()
        self.services_indent = self._find_services_indent()
        # 服务名缩进：services: 之后第一条更深的、以冒号结尾的键
        self.service_indent = self._find_service_indent()

    # ---------- 缩进探测 ----------

    def _find_services_indent(self) -> int:
        for line in self.lines:
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if stripped == "services:" or stripped.startswith("services:"):
                return indent_of(line)
        raise UsageError("compose 文件里没有 services: 段，无法定位服务")

    def _find_service_indent(self) -> int:
        for line in self.lines:
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            indent = indent_of(line)
            if indent <= self.services_indent:
                continue
            if stripped.endswith(":") and not stripped.startswith("-"):
                return indent
        return self.services_indent + 2

    # ---------- 块切分 ----------

    def service_blocks(self) -> List[Tuple[int, int, str]]:
        """返回 [(起始行, 结束行, 服务名)]，行号含首尾。"""
        blocks: List[Tuple[int, int, str]] = []
        in_services = False
        start = -1
        name = ""
        for index, line in enumerate(self.lines):
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            indent = indent_of(line)
            if not in_services:
                if stripped.startswith("services:"):
                    in_services = True
                continue
            if indent <= self.services_indent:
                if start >= 0:
                    blocks.append((start, self._last_content_line(start, index - 1), name))
                    start = -1
                in_services = False
                continue
            if indent == self.service_indent and stripped.endswith(":") and not stripped.startswith("-"):
                if start >= 0:
                    blocks.append((start, self._last_content_line(start, index - 1), name))
                start = index
                name = stripped[:-1].strip()
        if start >= 0:
            blocks.append((start, self._last_content_line(start, len(self.lines) - 1), name))
        return blocks

    def _last_content_line(self, start: int, end: int) -> int:
        """块尾不要吞掉末尾的空行/注释，否则插入点会跑到块外。"""
        cursor = end
        while cursor > start:
            stripped = self.lines[cursor].strip()
            if stripped and not stripped.startswith("#"):
                break
            cursor -= 1
        return cursor

    def block_of(self, service: str) -> Optional[Tuple[int, int]]:
        for begin, finish, name in self.service_blocks():
            if name == service:
                return begin, finish
        return None

    def service_names(self) -> List[str]:
        return [name for _, _, name in self.service_blocks()]

    def require(self, service: str) -> Tuple[int, int]:
        block = self.block_of(service)
        if block is None:
            available = "、".join(self.service_names()) or "（无）"
            raise UsageError(
                f"栈文件里没有服务 '{service}'（可用：{available}）。"
                "若该服务是 docker CLI 直接部署的、不在栈里，请用 `services edit-*` 直连改"
            )
        return block

    # ---------- 子键块 ----------

    def child_indent_of(self, service: str) -> int:
        """服务块内「子键」的缩进；从块里第一条键行探测，不假设 2 空格。

        实测 compose 里 2 空格和 4 空格都见过，硬编码 service_indent + 2 在 4 空格文件里
        会让新插入的键比 image: 还浅，直接把文件写坏。
        """
        begin, finish = self.require(service)
        for index in range(begin + 1, finish + 1):
            line = self.lines[index]
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or stripped.startswith("- "):
                continue
            return indent_of(line)
        return self.service_indent + 2

    def _is_child_level(self, indent: int, child_indent: int) -> bool:
        return indent == child_indent


    def child_range(self, service: str, key: str) -> Optional[Tuple[int, int, int]]:
        """返回子键块的 (键行号, 块末行号, 键行缩进)；没有该子键返回 None。"""
        begin, finish = self.require(service)
        child_indent = self.child_indent_of(service)
        for index in range(begin + 1, finish + 1):
            line = self.lines[index]
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            indent = indent_of(line)
            if indent == child_indent and stripped.startswith(key + ":"):
                end = index
                for cursor in range(index + 1, finish + 1):
                    inner = self.lines[cursor]
                    inner_stripped = inner.strip()
                    if not inner_stripped or inner_stripped.startswith("#"):
                        continue
                    if indent_of(inner) <= child_indent:
                        break
                    end = cursor
                return index, end, indent
        return None

    def value_style(self, service: str, key: str) -> Optional[str]:
        """`list` / `map` / `inline-empty` / None。"""
        found = self.child_range(service, key)
        if found is None:
            return None
        index, _, indent = found
        stripped = self.lines[index].strip()
        tail = stripped[len(key) + 1:].strip()
        if tail:
            return "inline-empty" if tail in ("[]", "{}") else "inline"
        if index + 1 > len(self.lines) - 1:
            return "inline-empty"
        nxt = self.lines[index + 1].strip()
        return "list" if nxt.startswith("- ") or nxt == "-" else "map"

    # ---------- 编辑动作 ----------

    def _ensure_child(self, service: str, key: str) -> Tuple[int, int]:
        """确保子键存在，返回 (插入位置基准, 子项缩进)。

        已有子项时，子项缩进从**该块自己的首个子项**推断：同一个文件里 2 空格与 4 空格
        混用是现实（存量 compose 手写过），只按 key_indent + 2 会算出与文件不一致的层级。
        """
        found = self.child_range(service, key)
        if found is None:
            begin, finish = self.require(service)
            key_indent = self.child_indent_of(service)
            self.lines.insert(finish + 1, " " * key_indent + f"{key}:")
            return finish + 1, key_indent + 2
        index, end, key_indent = found
        stripped = self.lines[index].strip()
        if stripped[len(key) + 1:].strip() in ("[]", "{}"):
            self.lines[index] = " " * key_indent + f"{key}:"
            return index, key_indent + 2
        for cursor in range(index + 1, end + 1):
            inner = self.lines[cursor]
            if not inner.strip() or inner.strip().startswith("#"):
                continue
            return end, indent_of(inner)
        return end, key_indent + 2

    def add_env(self, service: str, pairs: List[Tuple[str, str]]) -> List[str]:
        """追加/覆盖环境变量，返回实际变更的 KEY 列表。

        list 风格改写成 `- K=V`，map 风格改写成 `K: V`；已存在的 KEY 直接改值，
        不产生重复键（compose 对重复键是后写覆盖，但读起来会误导人）。
        """
        found = self.child_range(service, "environment")
        style = self.value_style(service, "environment") if found else "list"
        if style in ("inline", "inline-empty") and found:
            raise UsageError(
                "environment: 是单行内联写法，CLI 不解析内联 YAML。"
                "请先用 `stacks file` 取回、改成本行式后再用 stacks update --file"
            )
        base, child_indent = self._ensure_child(service, "environment")
        changed: List[str] = []
        for name, value in pairs:
            existing = self._find_env_line(service, name)
            if existing is not None:
                indent = indent_of(self.lines[existing])
                prefix = "- " if self.lines[existing].strip().startswith("- ") or style == "list" else ""
                self.lines[existing] = " " * indent + (f"- {name}={value}" if prefix else f"{name}: {value}")
                changed.append(name)
                continue
            if style == "map":
                self.lines.insert(base + 1, " " * child_indent + f"{name}: {value}")
            else:
                self.lines.insert(base + 1, " " * child_indent + f"- {name}={value}")
            base += 1
            if style not in ("map",):
                style = "list"
            changed.append(name)
        return changed

    def _find_env_line(self, service: str, name: str) -> Optional[int]:
        found = self.child_range(service, "environment")
        if found is None:
            return None
        index, end, _ = found
        for cursor in range(index + 1, end + 1):
            stripped = self.lines[cursor].strip()
            body = stripped[2:].strip() if stripped.startswith("- ") else stripped
            key = body.split("=", 1)[0].split(":", 1)[0].strip()
            if key == name:
                return cursor
        return None

    def remove_env(self, service: str, names: List[str]) -> List[str]:
        removed: List[str] = []
        for name in names:
            index = self._find_env_line(service, name)
            if index is None:
                continue
            del self.lines[index]
            removed.append(name)
        return removed

    def add_volume(self, service: str, spec: str) -> bool:
        """追加挂载项（`- 宿主路径:容器路径[:ro]`）；已存在同一容器路径则不重复加。"""
        found = self.child_range(service, "volumes")
        style = self.value_style(service, "volumes") if found else "list"
        if style in ("inline", "inline-empty") and found:
            raise UsageError(
                "volumes: 是单行内联写法，CLI 不解析内联 YAML。请改成本行式后用 stacks update --file"
            )
        container_path = spec.split(":")[1] if ":" in spec else spec
        if found:
            index, end, _ = found
            for cursor in range(index + 1, end + 1):
                existing = self.lines[cursor].strip().lstrip("- ").strip()
                parts = existing.split(":")
                if len(parts) >= 2 and parts[1] == container_path:
                    self.lines[cursor] = " " * indent_of(self.lines[cursor]) + f"- {spec}"
                    return True
        base, child_indent = self._ensure_child(service, "volumes")
        self.lines.insert(base + 1, " " * child_indent + f"- {spec}")
        return True

    def remove_volume(self, service: str, container_path: str) -> bool:
        found = self.child_range(service, "volumes")
        if found is None:
            return False
        index, end, _ = found
        for cursor in range(index + 1, end + 1):
            parts = self.lines[cursor].strip().lstrip("- ").strip().split(":")
            if len(parts) >= 2 and parts[1] == container_path:
                del self.lines[cursor]
                return True
        return False

    def add_label(self, service: str, pairs: List[Tuple[str, str]]) -> List[str]:
        found = self.child_range(service, "labels")
        style = self.value_style(service, "labels") if found else "list"
        if style in ("inline", "inline-empty") and found:
            raise UsageError("labels: 是单行内联写法，请改成本行式后用 stacks update --file")
        base, child_indent = self._ensure_child(service, "labels")
        changed: List[str] = []
        for name, value in pairs:
            if style == "map":
                self.lines.insert(base + 1, " " * child_indent + f"{name}: {value}")
            else:
                self.lines.insert(base + 1, " " * child_indent + f"- {name}={value}")
            base += 1
            changed.append(name)
        return changed

    def render(self) -> str:
        return "\n".join(self.lines) + ("\n" if self.text.endswith("\n") else "")


def indent_of(line: str) -> int:
    return len(line) - len(line.lstrip())


def parse_pairs(items: Any, flag: str) -> List[Tuple[str, str]]:
    """把 ["A=1", "B=2"] 解析成 [(A,1),(B,2)]，值里允许有 = 与中文。"""
    pairs: List[Tuple[str, str]] = []
    for item in items or []:
        if "=" not in item:
            raise UsageError(f"{flag} 需要 KEY=VALUE 形式，收到: {item!r}")
        name, value = item.split("=", 1)
        name = name.strip()
        if not name:
            raise UsageError(f"{flag} 的 KEY 不能为空，收到: {item!r}")
        pairs.append((name, value))
    return pairs


def env_dict_from_spec(env: List[str]) -> Dict[str, Optional[str]]:
    """Docker 的 Env 是 `KEY=VALUE` 字符串列表，转成 dict 便于比对差异。"""
    result: Dict[str, Optional[str]] = {}
    for item in env or []:
        if "=" in item:
            name, value = item.split("=", 1)
            result[name] = value
        else:
            result[item] = None
    return result