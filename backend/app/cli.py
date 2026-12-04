"""IMTask 运维自检与数据库初始化。"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import sys
from contextlib import closing
from html.parser import HTMLParser
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryFile
from urllib.parse import urlsplit

from .config import Config

ADMIN_STATIC = Path(__file__).resolve().parent / "admin_static"
CORE_DEPENDENCIES = (
    "fastapi", "uvicorn", "pymysql", "dbutils", "httpx", "cryptography", "PIL", "openpyxl", "Crypto",
)


def _result(status: str, message: str) -> bool:
    print(f"[{status}] {message}")
    return status != "FAIL"


def _load_config() -> Config | None:
    try:
        cfg = Config.from_env()
    except (Exception, SystemExit):
        _result("FAIL", "请核对 IMT_PUBLIC_PORT、IMT_ADMIN_PORT 和 IMT_PUBLIC_BASE_URL")
        return None
    _result("OK", f"端口与公网地址配置合法（业务 {cfg.public_port}，管理 {cfg.admin_port}）")
    return cfg


def _check_key(data_dir: Path) -> bool:
    from .channel_config import KEY_ENV, KEY_FILENAME, _parse_key

    source = KEY_ENV
    raw = os.getenv(KEY_ENV, "")
    if not raw:
        source = KEY_FILENAME
        try:
            raw = (data_dir / KEY_FILENAME).read_text(encoding="utf-8")
        except FileNotFoundError:
            return _result("WARN", "尚无加密密钥。全新安装可在首次启动时生成，恢复已有数据库需先恢复原密钥")
        except (OSError, UnicodeError):
            return _result("FAIL", f"无法读取 {source}")
    if _parse_key(raw) is None:
        return _result("FAIL", f"{source} 格式损坏，请恢复有效的 32 字节密钥")
    return _result("OK", f"{source} 格式有效")


def _check_directory(label: str, path: Path) -> bool:
    try:
        path.mkdir(parents=True, exist_ok=True)
        with TemporaryFile(dir=path) as probe:
            probe.write(b"imtask")
            probe.flush()
        usage = shutil.disk_usage(path)
    except (OSError, ValueError):
        return _result("FAIL", f"{label}目录无法写入或读取磁盘容量")
    free_ratio = usage.free / usage.total if usage.total else 0
    status = "WARN" if free_ratio < 0.10 or usage.free < 1024**3 else "OK"
    return _result(status, f"{label}目录可写，剩余空间 {usage.free / 1024**3:.2f} GiB（{free_ratio:.1%}）")


class _AssetReferences(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.scripts: set[str] = set()
        self.assets: set[str] = set()

    def handle_starttag(self, tag, attrs):
        attr = dict(attrs)
        value = attr.get("src") if tag == "script" else attr.get("href") if tag == "link" else None
        if not value:
            return
        url = urlsplit(value)
        path = url.path.removeprefix("/").removeprefix("./")
        if not url.netloc and not url.scheme and path.startswith("assets/"):
            self.assets.add(path)
            if tag == "script" and path.endswith(".js"):
                self.scripts.add(path)


def _check_admin_assets() -> bool:
    references = _AssetReferences()
    try:
        references.feed((ADMIN_STATIC / "index.html").read_text(encoding="utf-8"))
        assets = (ADMIN_STATIC / "assets").resolve()
        if references.scripts and all(
            (ADMIN_STATIC / ref).resolve().is_relative_to(assets) and (ADMIN_STATIC / ref).is_file()
            for ref in references.assets
        ):
            return _result("OK", f"后台入口和 {len(references.assets)} 个静态资源齐全")
    except (OSError, UnicodeError, ValueError, RuntimeError):
        pass
    return _result("FAIL", "后台入口或 HTML 引用的前端构建产物缺失或无效")


def _check_mysql() -> bool:
    from pymysql import connect

    from .db import mysql_config_from_env

    try:
        options = mysql_config_from_env()
        timeouts = {
            f"{kind.lower()}_timeout": int(os.getenv(f"IMT_MYSQL_{kind}_TIMEOUT", default))
            for kind, default in (("CONNECT", "5"), ("READ", "30"), ("WRITE", "30"))
        }
        if not 1 <= options["port"] <= 65535 or min(timeouts.values()) <= 0:
            raise ValueError
    except (RuntimeError, ValueError):
        return _result("FAIL", "请核对 MySQL 用户、端口及连接、读写超时配置")
    try:
        with closing(connect(**options, **timeouts)) as conn, conn.cursor() as cursor:
            cursor.execute(
                "SELECT VERSION(), @@character_set_database, @@character_set_connection, @@collation_database"
            )
            version, database_charset, connection_charset, collation = cursor.fetchone()
    except Exception:
        return _result("FAIL", "MySQL 连接或查询失败，请核对服务、库名、凭据及访问权限")

    match = re.match(r"(\d+)\.(\d+)\.(\d+)", version)
    supported = bool(match and tuple(map(int, match.groups())) >= (5, 7, 0) and "mariadb" not in version.lower())
    utf8mb4 = database_charset == connection_charset == "utf8mb4"
    _result("OK", "MySQL 连接正常")
    _result("OK" if supported else "FAIL", f"MySQL {match[0]}" if supported else "需要 MySQL 5.7 或更高版本")
    _result("OK" if utf8mb4 else "FAIL", "数据库及连接字符集均为 utf8mb4" if utf8mb4 else
            "数据库和连接字符集需使用 utf8mb4")
    if utf8mb4 and collation != "utf8mb4_unicode_ci":
        _result("WARN", "数据库默认排序规则与应用表的 utf8mb4_unicode_ci 不同")
    return supported and utf8mb4


def doctor(skip_db: bool) -> int:
    py_ok = sys.version_info >= (3, 10)
    _result("OK" if py_ok else "FAIL", f"Python {sys.version.split()[0]}（要求 3.10 或更高版本）")
    missing = set()
    for module in CORE_DEPENDENCIES:
        try:
            import_module(module)
        except Exception:
            missing.add(module)
            _result("FAIL", f"无法导入 {module}，请检查生产依赖安装")
    if not missing:
        _result("OK", "核心依赖可导入")
    cfg = _load_config()
    checks = [py_ok, not missing, cfg is not None, _check_admin_assets()]
    if cfg is not None:
        if "Crypto" not in missing:
            checks.append(_check_key(cfg.data_dir))
        checks.extend((_check_directory("数据", cfg.data_dir), _check_directory("日志", cfg.logs_dir)))
    if skip_db:
        _result("WARN", "已按参数跳过 MySQL 联机检查")
    elif "pymysql" not in missing and "dbutils" not in missing:
        checks.append(_check_mysql())
    return 0 if all(checks) else 1


def init() -> int:
    cfg = _load_config()
    if cfg is None:
        return 1
    try:
        from .state import StateStore

        if not _check_key(cfg.data_dir):
            return 1
        with closing(StateStore(data_dir=cfg.data_dir, platform=cfg.channel)) as store:
            admin = store.get_admin_by_username("admin")
    except Exception:
        _result("FAIL", "初始化或超管状态检查失败，请先运行 doctor 并核对数据库建表权限")
        return 1
    _result("OK", "数据库表结构已就绪")
    if not admin or not admin.get("pwd_hash"):
        _result("WARN", "admin 尚未设置密码。请在交付源码或容器内交互运行 "
                "python -m scripts.create_admin --username admin --must-change，按提示输入强密码")
    elif not admin.get("enabled", True):
        _result("WARN", "admin 已停用，请由授权运维核查账号状态")
    elif admin.get("must_change"):
        _result("WARN", "admin 已设置密码，首次登录后需修改密码")
    else:
        _result("OK", "admin 超管已配置")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="IMTask 运维工具")
    commands = parser.add_subparsers(dest="command", required=True)
    doctor_parser = commands.add_parser("doctor", help="检查部署环境")
    doctor_parser.add_argument("--skip-db", action="store_true", help="跳过 MySQL 联机检查")
    commands.add_parser("init", help="安全初始化数据库表结构并检查超管状态")
    args = parser.parse_args(argv)
    return doctor(args.skip_db) if args.command == "doctor" else init()


if __name__ == "__main__":
    raise SystemExit(main())
