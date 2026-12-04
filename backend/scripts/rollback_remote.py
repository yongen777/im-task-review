"""列出远端应用备份，或将服务回切到明确指定的备份。"""
from __future__ import annotations

import argparse
import subprocess
from pathlib import Path

if __package__:
    from . import deploy_remote as deploy
else:
    import deploy_remote as deploy


LIST_BACKUPS = """
import re
import sys
from pathlib import Path

root = Path(sys.argv[1])
for entry in sorted(root.iterdir(), reverse=True):
    if re.fullmatch(sys.argv[2], entry.name) and not entry.is_symlink() and entry.is_dir():
        if (entry / "admin_static/index.html").is_file():
            print(entry.name)
"""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="IMTask 远端应用回滚")
    parser.add_argument("--host", default=deploy.DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=deploy.DEFAULT_PORT)
    parser.add_argument("--user", default=deploy.DEFAULT_USER)
    parser.add_argument("--key", default=deploy.DEFAULT_KEY)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--list", action="store_true", help="列出可用的应用备份")
    action.add_argument("--to", metavar="备份名", help="回切至 app.bak-YYYYMMDD-HHMMSS 并校验 /healthz")
    args = parser.parse_args(argv)
    if not args.list and not args.to:
        parser.print_help()
        return 0
    if args.to and not deploy.BACKUP_NAME.fullmatch(args.to):
        parser.error("备份名必须使用 app.bak-YYYYMMDD-HHMMSS 格式")
    if not Path(args.key).is_file():
        print("✗ SSH 私钥文件不存在")
        return 1

    connection = (args.host, args.port, args.user, args.key)
    if args.list:
        try:
            code, output = deploy.ssh_run(
                *connection, deploy.remote_python(LIST_BACKUPS, deploy.REMOTE_DIR, deploy.BACKUP_NAME.pattern),
                timeout=30, show=0, stdout_only=True,
            )
        except (OSError, subprocess.SubprocessError):
            code = 1
        if code:
            print("✗ 无法读取远端备份列表")
            return 1
        print(output.strip() or "远端暂无可用应用备份")
        return 0
    if not deploy.acquire_release_lock(connection):
        return 1
    try:
        public_port, _ = deploy.remote_ports(connection)
        return 0 if deploy.rollback_release(connection, args.to, public_port) else 1
    finally:
        deploy.release_lock(connection)


if __name__ == "__main__":
    raise SystemExit(main())
