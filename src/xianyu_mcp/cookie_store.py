"""`.env` 路径解析、Cookie 字符串处理与凭证回写。

本模块不依赖 MCP / pyxianyu，便于单元测试。所有日志只记录路径、键名和长度，
绝不输出 Cookie 的具体值。
"""

from __future__ import annotations

import os
import re
import tempfile
import threading
from pathlib import Path
from typing import Iterable, Mapping

from dotenv import dotenv_values
from loguru import logger

ENV_PATH_VAR = "XIANYU_ENV_PATH"
COOKIE_KEY = "XIANYU_COOKIE"

_ENV_FILE_MODE = 0o600
_WRITE_LOCK = threading.RLock()
_KEY_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=")


def default_user_env_path() -> Path:
    """用户级持久化位置：``~/.xianyu/.env``。"""
    return Path.home() / ".xianyu" / ".env"


def resolve_env_path(
    repo_root: Path | str | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> Path:
    """解析当前生效的 `.env` 路径。

    优先级：
    1. 环境变量 ``XIANYU_ENV_PATH``（支持 ``~``）；
    2. 仓库根目录下已存在的 ``.env``（兼容旧行为）；
    3. ``~/.xianyu/.env``（uvx 等安装方式下缓存目录可能被清理，放到用户目录更持久）。
    """
    env = os.environ if environ is None else environ
    explicit = (env.get(ENV_PATH_VAR) or "").strip()
    if explicit:
        return Path(explicit).expanduser().resolve()

    if repo_root is not None:
        repo_env = Path(repo_root) / ".env"
        if repo_env.is_file():
            return repo_env.resolve()

    return default_user_env_path().resolve()


def read_env_values(env_path: Path) -> dict[str, str]:
    """读取 `.env` 中的键值（不修改 ``os.environ``）。文件不存在时返回空字典。"""
    if not env_path.is_file():
        return {}
    try:
        values = dotenv_values(env_path, encoding="utf-8")
    except Exception as e:  # pragma: no cover - 极端编码/IO 错误
        logger.warning("env_store read_failed env_path={} error={}", str(env_path), type(e).__name__)
        return {}
    return {k: v for k, v in values.items() if v is not None}


def parse_cookie_str(cookie_str: str) -> dict[str, str]:
    """把 ``a=1; b=2`` 形式的 Cookie 解析为有序字典。"""
    cookies: dict[str, str] = {}
    for part in (cookie_str or "").split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        key, value = part.split("=", 1)
        key = key.strip()
        if key:
            cookies[key] = value.strip()
    return cookies


def format_cookie_str(cookies: Mapping[str, str]) -> str:
    return "; ".join(f"{key}={value}" for key, value in cookies.items() if key)


def merge_cookies(base: Mapping[str, str], updates: Mapping[str, str]) -> tuple[dict[str, str], list[str]]:
    """把 updates 合并进 base，返回 (合并结果, 实际发生变化的键名列表)。"""
    merged = dict(base)
    changed: list[str] = []
    for key, value in updates.items():
        if not key or value is None:
            continue
        if merged.get(key) != value:
            merged[key] = value
            changed.append(key)
    return merged, changed


def _format_env_value(value: str) -> str:
    if '"' not in value:
        return f'"{value}"'
    if "'" not in value:
        return f"'{value}'"
    # Cookie 中几乎不可能同时出现单双引号；兜底使用不带引号的写法。
    return value


def _real_target(env_path: Path) -> Path:
    # 如果 .env 是软链接（例如 uvx 缓存目录链接到 ~/.xianyu/.env），
    # 写入软链接指向的真实文件，避免原子替换把软链接本身替换掉。
    try:
        if env_path.is_symlink():
            return env_path.resolve()
    except OSError:
        pass
    return env_path


def write_env_cookie(env_path: Path, cookie_str: str) -> None:
    """原子地把 ``XIANYU_COOKIE`` 写入 `.env`，保留其它行，权限设为 0600。"""
    env_path = Path(env_path)
    target = _real_target(env_path)
    new_line = f"{COOKIE_KEY}={_format_env_value(cookie_str)}"

    with _WRITE_LOCK:
        lines: list[str] = []
        if target.exists():
            lines = target.read_text(encoding="utf-8").splitlines()

        out_lines: list[str] = []
        replaced = False
        for line in lines:
            match = _KEY_RE.match(line)
            if match and match.group(1) == COOKIE_KEY:
                if not replaced:
                    out_lines.append(new_line)
                    replaced = True
                # 丢弃重复的 XIANYU_COOKIE 行
                continue
            out_lines.append(line)
        if not replaced:
            out_lines.append(new_line)

        content = "\n".join(out_lines) + "\n"

        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=f".{target.name}.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(content)
                f.flush()
                os.fsync(f.fileno())
            os.chmod(tmp_name, _ENV_FILE_MODE)
            os.replace(tmp_name, target)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        try:
            os.chmod(target, _ENV_FILE_MODE)
        except OSError:
            pass


def persist_cookie_updates(env_path: Path, updates: Mapping[str, str], *, fallback_cookie_str: str = "") -> tuple[str, list[str]]:
    """把 updates 合并到 `.env` 当前的 ``XIANYU_COOKIE`` 并回写。

    以磁盘上的 `.env` 为基准合并，避免覆盖其它进程刚刚写入的新值。
    返回 (合并后的 Cookie 字符串, 发生变化的键名)。
    """
    env_path = Path(env_path)
    with _WRITE_LOCK:
        current = (read_env_values(_real_target(env_path)).get(COOKIE_KEY) or "").strip() or fallback_cookie_str
        merged, changed = merge_cookies(parse_cookie_str(current), updates)
        merged_str = format_cookie_str(merged)
        if changed or not _real_target(env_path).exists():
            write_env_cookie(env_path, merged_str)
        return merged_str, changed


def iter_set_cookie_headers(response: object) -> list[str]:
    """取出响应中所有原始 ``Set-Cookie`` 头。"""
    raw = getattr(response, "raw", None)
    headers = getattr(raw, "headers", None)
    if headers is not None:
        for getter in ("getlist", "get_all"):
            fn = getattr(headers, getter, None)
            if callable(fn):
                try:
                    values = fn("Set-Cookie")
                except Exception:
                    values = None
                if values:
                    return [str(v) for v in values]
    resp_headers = getattr(response, "headers", None)
    if resp_headers is not None:
        value = resp_headers.get("Set-Cookie")
        if value:
            return [str(value)]
    return []


_SKIP_VALUES = {"", "deleted"}


def parse_set_cookie_headers(headers: Iterable[str]) -> dict[str, str]:
    """从原始 ``Set-Cookie`` 头中提取 ``name=value``。

    只解析每个头的第一段，因此阿里返回的 ``Partitioned`` / ``SameSite=None``
    等属性不会影响解析（Python 标准库的 Cookie 解析器遇到 ``Partitioned``
    会直接丢弃整条 Cookie）。值为空或 ``deleted`` 的删除型 Cookie 会被忽略。
    """
    updates: dict[str, str] = {}
    for header in headers:
        if not header:
            continue
        first = str(header).split(";", 1)[0].strip()
        if "=" not in first:
            continue
        key, value = first.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"')
        if not key or value.lower() in _SKIP_VALUES:
            continue
        updates[key] = value
    return updates


def extract_response_cookies(response: object) -> dict[str, str]:
    """提取响应设置的 Cookie：优先解析原始头，再补充 requests 已解析出的 Cookie。"""
    updates = parse_set_cookie_headers(iter_set_cookie_headers(response))
    try:
        parsed = response.cookies.get_dict()  # type: ignore[attr-defined]
    except Exception:
        parsed = {}
    for key, value in (parsed or {}).items():
        if key and value and key not in updates:
            updates[key] = value
    return updates
