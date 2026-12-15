from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

try:
    import yaml
except ImportError:
    yaml = None


class ConfigConflictError(ValueError):
    """User configuration contains enabled keyword conflicts."""


class DirectoryBusyError(OSError):
    """Another process is working on this directory."""


@contextmanager
def exclusive_file_lock(path: Path) -> Iterator[None]:
    # Never unlink a lock file: a waiter could still be holding the old inode.
    # Closing the descriptor releases the lock, even after an abnormal exit.
    with path.open("a+b") as guard:
        guard.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(guard.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise DirectoryBusyError(f"该目录正在处理或无法加锁，请稍后重试：{path.parent}") from exc
        yield


def parse_batch_keywords(text: str) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for raw in re.split(r"[,，\r\n]+", text):
        keyword = raw.strip()
        folded = keyword.casefold()
        if keyword and folded not in seen:
            seen.add(folded)
            result.append(keyword)
    return result


CONFIG_LOCK = ".organizer-config.lock"
FACTORY_RULES = Path("_internal") / "factory" / "config.default.yaml"


def initialize_default_rules(base: Path) -> None:
    """A legacy-compatible update payload never ships over an active rule file."""
    target = base / FACTORY_RULES.name
    template = base / FACTORY_RULES
    if target.exists() or not template.is_file():
        return
    with exclusive_file_lock(base / CONFIG_LOCK):
        if target.exists():
            return
        content = template.read_bytes()
        validate_rule_types(parse_rule_document(content.decode("utf-8-sig")))
        with tempfile.TemporaryDirectory(prefix=".organizer-init-", dir=base) as temp:
            staged = Path(temp) / target.name
            staged.write_bytes(content)
            try:
                if os.name == "nt":
                    staged.rename(target)
                else:
                    os.link(staged, target)
            except FileExistsError:
                pass  # An existing local file always wins.


def config_revision(base: Path) -> tuple[str, str]:
    def digest(path: Path) -> str:
        try:
            return hashlib.sha256(path.read_bytes()).hexdigest()
        except FileNotFoundError:
            return ""

    return digest(base / "config.default.yaml"), digest(base / "user_config.yaml")


def _scalar(text: str) -> Any:
    if text in ("[]", "{}") or text.startswith('"'):
        return json.loads(text)
    if text.startswith("'") and text.endswith("'"):
        return text[1:-1].replace("''", "'")
    if text.casefold() in ("true", "false"):
        return text.casefold() == "true"
    if re.fullmatch(r"-?\d+", text):
        return int(text)
    if not text or text.startswith(("[", "{", "'", "|", ">", "&", "*", "!")):
        raise ValueError("配置包含无法安全解析的 YAML，请安装 PyYAML。")
    return text


def simple_yaml_load(text: str) -> dict[str, Any]:
    """Handle the shipped mappings and the old GUI's indented or indentless string lists."""
    lines = [
        (len(line) - len(line.lstrip(" ")), line.strip())
        for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")
    ]

    def parse_map(index: int, indent: int) -> tuple[dict[str, Any], int]:
        result = {}
        while index < len(lines) and lines[index][0] == indent:
            content = lines[index][1]
            match = re.fullmatch(r"""('(?:[^']|'')*'|"(?:[^"\\]|\\.)*"|.+?):(?:\s+(.+))?""", content)
            if not match:
                raise ValueError(f"无法解析 YAML 行：{content}")
            key = _scalar(match[1].strip())
            if not isinstance(key, str) or key in result:
                raise ValueError(f"配置键重复或类型不正确：{key}")
            index += 1
            if match[2]:
                result[key] = _scalar(match[2])
            elif index < len(lines) and lines[index][0] >= indent and lines[index][1].startswith("- "):
                list_indent = lines[index][0]
                values = []
                while index < len(lines) and lines[index][0] == list_indent and lines[index][1].startswith("- "):
                    values.append(_scalar(lines[index][1][2:].strip()))
                    index += 1
                result[key] = values
            elif index < len(lines) and lines[index][0] > indent:
                result[key], index = parse_map(index, lines[index][0])
            else:
                raise ValueError(f"缺少配置值：{key}")
        return result, index

    parsed, end = parse_map(0, 0)
    if not lines or end != len(lines):
        raise ValueError("无法完整解析配置，请安装 PyYAML。")
    return parsed


def _unique_mapping(pairs: list[tuple[Any, Any]]) -> dict[Any, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"配置键重复：{key}")
        result[key] = value
    return result


def parse_rule_document(text: str) -> dict[str, Any]:
    text = text.lstrip("\ufeff")
    if text.lstrip().startswith("{"):
        loaded = json.loads(text, object_pairs_hook=_unique_mapping)
    elif yaml is None:
        loaded = simple_yaml_load(text)
    else:
        class RuleLoader(yaml.SafeLoader):
            def construct_mapping(self, node, deep=False):
                self.flatten_mapping(node)
                return _unique_mapping(self.construct_pairs(node, deep=deep))

        try:
            loaded = yaml.load(text, Loader=RuleLoader)
        except yaml.YAMLError as exc:
            raise ValueError(f"配置格式无效：{exc}") from exc
    if not isinstance(loaded, dict):
        raise ValueError("配置顶层必须是字典。")
    return loaded


def _string_list(label: str, value: Any) -> None:
    if not isinstance(value, list) or any(not isinstance(item, str) or not item.strip() for item in value):
        raise ValueError(f"{label} 必须是由非空文本组成的列表。")


def validate_rule_types(data: dict[str, Any], *, user: bool = False) -> None:
    """Check the original types, before bool(), list(), filtering or merging."""
    if not isinstance(data, dict) or not isinstance(data.get("categories", {}), dict):
        raise ValueError("categories 必须是字典。")
    if user and (type(data.get("version", 1)) is not int or data.get("version", 1) != 1):
        raise ValueError("不支持此用户配置版本，已保留原文件。")
    order_key = "category_order" if user else "category_priority"
    _string_list(order_key, data.get(order_key, []))
    for name, rule in data.get("categories", {}).items():
        if not isinstance(name, str) or not name.strip() or not isinstance(rule, dict):
            raise ValueError(f"无效的品类名称或规则：{name}")
        for key in ("enabled", "custom", "merge_enabled"):
            if key in rule and not isinstance(rule[key], bool):
                raise ValueError(f"categories.{name}.{key} 必须是布尔值 true/false。")
        for key in ("keywords", "added_keywords", "disabled_keywords"):
            if key in rule:
                _string_list(f"categories.{name}.{key}", rule[key])
    if not user:
        _string_list("do_not_merge_keywords", data.get("do_not_merge_keywords", []))


def load_user_config(path: Path) -> dict[str, Any]:
    try:
        text = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return {"version": 1, "category_order": [], "categories": {}}
    loaded = parse_rule_document(text)
    validate_rule_types(loaded, user=True)
    loaded.setdefault("version", 1)
    loaded.setdefault("category_order", [])
    loaded.setdefault("categories", {})
    return loaded


def _unique(values: list[Any]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        text = str(value).strip()
        folded = text.casefold()
        if text and folded not in seen:
            seen.add(folded)
            result.append(text)
    return result


def keyword_conflicts(categories: dict[str, Any]) -> dict[str, list[str]]:
    owners: dict[str, list[str]] = {}
    labels: dict[str, str] = {}
    for category, data in categories.items():
        for keyword in data.get("keywords", []) or []:
            folded = str(keyword).strip().casefold()
            if not folded:
                continue
            labels.setdefault(folded, str(keyword).strip())
            owners.setdefault(folded, []).append(str(category))
    return {
        labels[key]: names
        for key, names in owners.items()
        if len(set(names)) > 1
    }


def editable_categories(official: dict[str, Any], user: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Keep user-owned definitions even if a future default adds/removes the same name."""
    validate_rule_types(official)
    validate_rule_types(user, user=True)
    defaults = official.get("categories", {})
    overrides = user.get("categories", {})
    entries = {}
    for name in dict.fromkeys([*defaults, *overrides]):
        override = overrides.get(name, {})
        custom = override.get("custom", False) or name not in defaults
        base = {} if custom else defaults[name]
        added = _unique([*override.get("keywords", []), *override.get("added_keywords", [])])
        disabled = {word.strip().casefold() for word in override.get("disabled_keywords", [])}
        official_words = _unique(base.get("keywords", []))
        added_set = {word.casefold() for word in added}
        words = _unique(official_words + added)
        entries[name] = {
            "official": not custom,
            "enabled": override.get("enabled", True),
            "merge_enabled": override.get("merge_enabled", base.get("merge_enabled", custom)),
            "keywords": [
                {"text": word, "official": word.casefold() not in added_set,
                 "enabled": word.casefold() not in disabled}
                for word in words
            ],
            "inactive_words": [word for word in override.get("disabled_keywords", [])
                               if word.strip().casefold() not in {w.casefold() for w in words}],
        }
    return entries


def merge_user_config(official: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    result = copy.deepcopy(official)
    effective = {}
    for name, entry in editable_categories(official, user).items():
        if entry["enabled"]:
            effective[name] = {
                "keywords": [word["text"] for word in entry["keywords"] if word["enabled"]],
                "merge_enabled": entry["merge_enabled"],
            }

    conflicts = keyword_conflicts(effective)
    if conflicts:
        details = "；".join(f"{keyword}: {', '.join(names)}" for keyword, names in conflicts.items())
        raise ConfigConflictError(f"关键词冲突：{details}")

    requested_order = _unique(list(user.get("category_order", []) or []))
    default_order = _unique(list(official.get("category_priority", []) or []))
    all_order = requested_order + [
        name for name in default_order + list(effective)
        if name not in requested_order
    ]
    result["categories"] = effective
    result["category_priority"] = [name for name in _unique(all_order) if name in effective]
    return result


def save_user_config(
    path: Path, data: dict[str, Any], *, expected_revision: tuple[str, str] | None = None,
) -> None:
    validate_rule_types(data, user=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    # JSON is also YAML. Use a single representation, including when PyYAML is installed.
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    with exclusive_file_lock(path.parent / CONFIG_LOCK):
        load_user_config(path)  # Refuse to replace unparseable or newer user data.
        temp_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", dir=path.parent, prefix=path.name + ".", suffix=".tmp",
                encoding="utf-8", newline="\n", delete=False,
            ) as stream:
                temp_path = Path(stream.name)
                stream.write(text)
                stream.flush()
                os.fsync(stream.fileno())
            if expected_revision is not None and config_revision(path.parent) != expected_revision:
                raise ConfigConflictError("配置已被其他程序修改，请先重新加载。")
            os.replace(temp_path, path)
        finally:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)
