# -*- coding: utf-8 -*-
"""IMTask 远程一键部署（2026-10-27 重构版，ssh/scp 零依赖）。

用法：
  python scripts/deploy_remote.py               # 一键部署（默认参数已内置）
  python scripts/deploy_remote.py --dry-run     # 只打包+连通+预检，不覆盖不重启
  python scripts/deploy_remote.py --skip-deps   # 跳过 pip install

⛔ 本脚本明确不做的事（2026-10-27 workbuddy 复核约定的安全边界）：
  1. 不写 / 不改 .env（现网凭据不动，仅做只读备份）
  2. 不建 / 不重置 admin 管理员密码
  3. 不重写 systemd unit（现网 imtask.service 已正确运行）
  4. data/ 永不打包、永不上传；应用回滚保留数据库，仅恢复应用文件与版本号。
  5. 打包强制断言 admin_static/index.html + assets/*.js 存在（缺则中止，防后台白屏）
  6. ⛔ **tests/ 与任何 .db 永不进生产包**（2026-11-11 用户拍板的部署原则）——
     打包后硬性断言（assert_no_tests），生产机上也不再跑任何测试套件。

部署流程：版本库一致性检查 → 打包 → 预检 → 备份(app+.env+DB快照) → 上传覆盖 → 装依赖
→ 重启 → 验收（healthz 四项 + echostr 回显 + 后台 200 + 静态资源逐个 200）→ 清理 → 失败自动回滚。

测试口径：tests/ 只在本地与 CI 跑，按项目规定对改动分级验收。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# ── 连接参数：优先读环境变量，避免把某一套环境的地址/账号写死（2026-11-05）──
DEFAULT_HOST = os.environ.get("IMT_DEPLOY_HOST", "203.0.113.10")
DEFAULT_PORT = int(os.environ.get("IMT_DEPLOY_PORT", "20401"))
DEFAULT_USER = os.environ.get("IMT_DEPLOY_USER", "root")
DEFAULT_KEY = os.environ.get("IMT_DEPLOY_KEY", str(Path.home() / ".ssh" / "imtask_deploy_key"))
REMOTE_DIR = os.environ.get("IMT_DEPLOY_DIR", "/opt/imtask")

# 生产目录只放运行所需的 app/（含前端产物）+ 依赖清单；
# scripts（含部署脚本自身与含真实信息的工作区脚本）与 tests 不常驻生产（2026-11-05）。
# 2026-11-11 任务三：README.md 移出生产包（生产机不需要文档）。
INCLUDE = ["app", "requirements.txt", "VERSION"]
RELEASE_FILES = ("VERSION", "CHANGELOG.md", ".env.example")
EXCLUDE_DIRS = {"__pycache__", ".pytest_cache", ".venv", "node_modules", "data", "docs", "_legacy"}
EXCLUDE_SUFFIX = {".pyc", ".pyo", ".log", ".db", ".db-shm", ".db-wal"}
BACKUP_KEEP = 3
# DB 备份保留份数（2026-11-06 workbuddy 分支 165a3bc 合入：此前部署脚本完全不备份也不轮转 DB）
DB_BACKUP_KEEP = 3


def ssh_run(host, port, user, key, cmd, timeout=600, show=4, *, stdout_only=False):
    """在服务器上执行命令，按需只返回协议输出。"""
    proc = subprocess.run(
        ["ssh", "-i", key, "-p", str(port), "-o", "StrictHostKeyChecking=no",
         "-o", "BatchMode=yes", "-o", "ConnectTimeout=20", f"{user}@{host}", cmd],
        capture_output=True, text=True, timeout=timeout, encoding="utf-8", errors="replace",
    )
    text = (proc.stdout or "") + (proc.stderr or "")
    if show:
        for line in text.strip().splitlines()[-show:]:
            print("    " + line)
    return proc.returncode, (proc.stdout or "") if stdout_only else text


def scp_upload(host, port, user, key, local_path, remote_path, timeout=300):
    proc = subprocess.run(
        ["scp", "-i", key, "-P", str(port), "-o", "StrictHostKeyChecking=no",
         "-o", "BatchMode=yes", str(local_path), f"{user}@{host}:{remote_path}"],
        capture_output=True, text=True, timeout=timeout, encoding="utf-8", errors="replace",
    )
    if proc.returncode != 0:
        print("    scp 失败:", (proc.stderr or "").strip()[:200])
    return proc.returncode


REPO_ROOT = Path(os.environ.get("IMT_REPO", r"D:\im-task-review"))
REPO_PAIRS = [
    ("app", "backend/app"),
    ("tests", "backend/tests"),
    ("scripts", "backend/scripts"),
    ("deploy", "backend/deploy"),
]


def _tree_map(root: Path, sub: str) -> dict[str, Path]:
    base = root / sub
    if not base.is_dir():
        return {}
    out: dict[str, Path] = {}
    for f in base.rglob("*"):
        if not f.is_file():
            continue
        rel = f.relative_to(base)
        if any(part in EXCLUDE_DIRS for part in rel.parts):
            continue
        if f.suffix in EXCLUDE_SUFFIX:
            continue
        # 前端构建产物带哈希、且版本库会累积历史版本（工作区只留当前版），
        # 逐文件比对会产生大量假差异 → 只比 index.html，assets 交给打包断言管。
        if "admin_static/assets" in str(rel).replace("\\", "/"):
            continue
        out[str(rel).replace("\\", "/")] = f
    return out


def _same_content(fa: Path, fb: Path) -> bool:
    """内容是否等价。

    两道归一化，缺一个闸门就没用：
      1. 忽略 CRLF/LF 差异（Windows 检出与工作区行尾常不一致）；
      2. 两边都先跑一遍脱敏替换 —— 版本库里存的是**脱敏副本**（真实姓名/手机号/IP
         换成占位值），直接比字节会把每个含真实姓名的文件都判成"不同"。
    规则见 scripts/scrub_rules.py（与提交前脱敏用的是同一份）。
    """
    a, b = fa.read_bytes(), fb.read_bytes()
    if a == b:
        return True
    try:
        sys.path.insert(0, str(ROOT / "scripts"))
        from scrub_rules import scrub  # type: ignore[import-not-found]

        na = scrub(a.decode("utf-8").replace("\r\n", "\n"))
        nb = scrub(b.decode("utf-8").replace("\r\n", "\n"))
    except UnicodeDecodeError:
        return False
    except Exception:  # noqa: BLE001 - 规则文件缺失时退回纯行尾归一化
        try:
            na = a.decode("utf-8").replace("\r\n", "\n")
            nb = b.decode("utf-8").replace("\r\n", "\n")
        except UnicodeDecodeError:
            return False
    return na == nb


def check_repo_sync(allow_drift: bool) -> None:
    """部署前闸门：工作区代码必须与版本库一致，否则中止。

    为什么需要：2026-11-02~03 连续四次出现「线上已跑、代码没入库」——
    改动只落在工作区，git 里还是上一版。事后靠人工补提交，一旦漏掉，
    线上代码就和版本库脱钩，回滚/追责都失去依据。
    这里做三件事：
      1. 版本库自身必须 clean（有未提交改动 → 中止）；git 命令本身失败（如对象库损坏）也中止 ——
         stdout 为空不能当作 clean（2026-11-06 实测事故：坏 .git 时闸门静默失效）；
      2. 工作区（app/tests/scripts）与版本库逐文件比对；
      3. 前端源码（D:\\im-task-admin\\src ↔ admin-ui/src）同样逐文件比对
         （2026-11-05 实测事故：前端源码镜像漏同步 24 小时无人发现）。
    ⛔ 只读检查，不改任何文件；确实要强推时用 --allow-drift。
    """
    if not (REPO_ROOT / ".git").exists():
        print(f"    ⚠ 未找到版本库 {REPO_ROOT}，跳过一致性检查（建议设置 IMT_REPO）")
        return

    dirty_proc = subprocess.run(
        ["git", "--no-optional-locks", "-C", str(REPO_ROOT), "status", "--porcelain"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    if dirty_proc.returncode != 0:
        print("✗ 版本库状态不可读（git status 失败，仓库可能损坏），中止部署")
        tip = (dirty_proc.stderr or dirty_proc.stdout or "").strip()
        if tip:
            print(f"  {tip[:200]}")
        raise SystemExit(1)
    dirty = dirty_proc.stdout.strip()
    diffs: list[str] = []
    for ws_sub, repo_sub in REPO_PAIRS:
        a = _tree_map(ROOT, ws_sub)
        b = _tree_map(REPO_ROOT, repo_sub)
        for rel in sorted(set(a) | set(b)):
            fa, fb = a.get(rel), b.get(rel)
            if fa is None:
                diffs.append(f"{repo_sub}/{rel}（版本库有、工作区没有）")
            elif fb is None:
                diffs.append(f"{ws_sub}/{rel}（工作区有、版本库没有）")
            elif not _same_content(fa, fb):
                diffs.append(f"{ws_sub}/{rel}（内容不同）")
    # 前端源码镜像比对（admin-ui 的 src 目录对应前端工程工作区）
    ui_src = Path(os.environ.get("IMT_ADMIN_UI_SRC", r"D:\im-task-admin\src"))
    if ui_src.is_dir():
        a = _tree_map(ui_src.parent, "src")
        b = _tree_map(REPO_ROOT, "admin-ui/src")
        for rel in sorted(set(a) | set(b)):
            fa, fb = a.get(rel), b.get(rel)
            if fa is None:
                diffs.append(f"admin-ui/src/{rel}（版本库有、前端工作区没有）")
            elif fb is None:
                diffs.append(f"admin-ui/src/{rel}（前端有、版本库没有）")
            elif not _same_content(fa, fb):
                diffs.append(f"admin-ui/src/{rel}（内容不同）")
    for extra in ("README.md", "requirements.txt"):
        fa, fb = ROOT / extra, REPO_ROOT / "backend" / extra
        if fa.exists() and fb.exists() and not _same_content(fa, fb):
            diffs.append(f"{extra}（内容不同）")
    for extra in RELEASE_FILES:
        fa, fb = ROOT / extra, REPO_ROOT / "backend" / extra
        if not fa.is_file() or not fb.is_file() or not _same_content(fa, fb):
            diffs.append(f"{extra}（发布文件缺失或内容不同）")

    if not dirty and not diffs:
        print(f"    ✓ 代码与版本库一致（{REPO_ROOT.name}）")
        return

    if allow_drift:
        print(f"    ⚠ 代码与版本库不一致，但已指定 --allow-drift，继续部署")
        if dirty:
            print(f"      版本库有未提交改动：{len(dirty.splitlines())} 项")
        for d in diffs[:10]:
            print(f"      · {d}")
        return

    print("✗ 代码与版本库不一致，中止部署（防止线上代码与 git 脱钩）")
    if dirty:
        print(f"  版本库有未提交改动：{len(dirty.splitlines())} 项")
        for line in dirty.splitlines()[:10]:
            print(f"    {line}")
    for d in diffs[:10]:
        print(f"  差异：{d}")
    if len(diffs) > 10:
        print(f"  …另有 {len(diffs) - 10} 个文件不同")
    print("  处理方式：先把改动同步进版本库并提交；确需照现状上线时加 --allow-drift")
    raise SystemExit(1)


def build_tarball() -> tuple[Path, int, list[str]]:
    if not (ROOT / "VERSION").is_file():
        raise SystemExit("✗ 打包缺 VERSION，中止")
    with tempfile.NamedTemporaryFile(
        prefix="imtask_app-", suffix=".tar.gz", dir=os.environ.get("TEMP"), delete=False,
    ) as archive:
        tar_path = Path(archive.name)
    names: list[str] = []
    with tarfile.open(tar_path, "w:gz") as tar:
        for item in INCLUDE:
            src = ROOT / item
            if src.is_file():
                tar.add(src, arcname=item)
                names.append(item)
                continue
            if not src.is_dir():
                continue
            for p in sorted(src.rglob("*")):
                if any(part in EXCLUDE_DIRS for part in p.relative_to(ROOT).parts):
                    continue
                if not p.is_file() or p.suffix in EXCLUDE_SUFFIX:
                    continue
                arc = str(p.relative_to(ROOT)).replace("\\", "/")
                tar.add(p, arcname=arc)
                names.append(arc)
    return tar_path, len(names), names


def assert_no_tests(names: list[str]) -> None:
    """⛔ 2026-11-11 部署原则（用户拍板）：tests/ 与任何数据库文件坚决不进生产包。

    INCLUDE 白名单本身就不含 tests，这里做**第二道硬断言**（防御纵深）：
    任何 tests 路径、任何 .db/-wal/-shm 文件混进包内（未来有人改 INCLUDE 或打包逻辑
    出错）都会在打包阶段直接中止，而不是等到生产机上发现。
    """
    bad_tests = [n for n in names if "tests" in n.lower().split("/")]
    if bad_tests:
        raise SystemExit(f"✗ 打包混入测试文件（违反「tests 不上生产」原则）：{bad_tests[:5]}，中止")
    bad_db = [n for n in names if n.lower().endswith((".db", ".db-shm", ".db-wal"))]
    if bad_db:
        raise SystemExit(f"✗ 打包混入数据库文件：{bad_db[:5]}，中止")


def assert_admin_assets(names: list[str]) -> None:
    """后台是 Vite 构建产物：index.html 缺 → 白屏；CSS 缺 → 无样式裸页面（两次事故都出在这）。

    2026-10-29 起不只查「有没有」，而是**按 index.html 里真实引用的 /assets/* 逐个对包**，
    哈希对不上（只传了 JS 没传新 CSS）会直接中止，不用等到线上看到裸页面。
    """
    name_set = set(names)
    if "app/admin_static/index.html" not in name_set:
        raise SystemExit("✗ 打包缺 app/admin_static/index.html（后台白屏风险），中止")
    js = [n for n in names if n.startswith("app/admin_static/assets/") and n.endswith(".js")]
    css = [n for n in names if n.startswith("app/admin_static/assets/") and n.endswith(".css")]
    if not js:
        raise SystemExit("✗ 打包缺 app/admin_static/assets/*.js（Vite 产物），中止")
    if not css:
        raise SystemExit("✗ 打包缺 app/admin_static/assets/*.css（无样式裸页面风险），中止")

    index_path = ROOT / "app" / "admin_static" / "index.html"
    refs = sorted(set(re.findall(r"/assets/[A-Za-z0-9._-]+", index_path.read_text(encoding="utf-8"))))
    if not refs:
        raise SystemExit("✗ index.html 未引用任何 /assets/*，构建产物异常，中止")
    missing = [r for r in refs if f"app/admin_static{r}" not in name_set]
    if missing:
        raise SystemExit(f"✗ index.html 引用的资源不在包内：{missing}（会白屏 / 裸页面），中止")


BACKUP_NAME = re.compile(r"app\.bak-\d{8}-\d{6}")
VERSION_SNAPSHOT = ".imtask-release-version"
ASSET_REF = re.compile(r"/assets/[A-Za-z0-9._-]+")


def remote_python(source: str, *args: str) -> str:
    return shlex.join([f"{REMOTE_DIR}/.venv/bin/python", "-c", source, *args])


def remote_ports(connection: tuple) -> tuple[int, int]:
    try:
        code, output = ssh_run(*connection, remote_python(
            "import sys; from dotenv import dotenv_values; "
            "values = dotenv_values(sys.argv[1]); "
            "print(*(values.get(name) if (values.get(name) or '').strip().isascii() "
            "and (values.get(name) or '').strip().isdigit() else '-' "
            "for name in ('IMT_PUBLIC_PORT', 'IMT_ADMIN_PORT')), sep='|')",
            f"{REMOTE_DIR}/.env",
        ), timeout=30, show=0, stdout_only=True)
        values = output.strip().split("|") if code == 0 else []
    except (OSError, subprocess.SubprocessError):
        values = []

    def parse_port(index: int, default: int) -> int:
        value = values[index].strip() if index < len(values) else ""
        if re.fullmatch(r"[0-9]{1,5}", value) and 1 <= int(value) <= 65535:
            return int(value)
        print(f"    ⚠ 无法读取有效的远端端口，使用默认值 {default}")
        return default

    return parse_port(0, 9020), parse_port(1, 9013)


MYSQL_BACKUP = r"""
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from dotenv import dotenv_values

def option(value):
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return '"' + escaped.replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t") + '"'

def main():
    root, timestamp = Path(sys.argv[1]), sys.argv[2]
    dump = shutil.which("mysqldump")
    if dump is None:
        return 3
    settings = dotenv_values(root / ".env")
    if not (settings.get("IMT_MYSQL_USER") or "").strip():
        return 4
    options = {
        "host": (settings.get("IMT_MYSQL_HOST") or "").strip() or "127.0.0.1",
        "port": (settings.get("IMT_MYSQL_PORT") or "").strip() or "3306",
        "user": settings["IMT_MYSQL_USER"].strip(),
        "password": settings.get("IMT_MYSQL_PASSWORD") or "",
    }
    database = (settings.get("IMT_MYSQL_DATABASE") or "").strip() or "im_task"
    backup = root / "data" / f"im_task.mysql.bak-{timestamp}.sql"
    os.umask(0o077)
    backup.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="imtask-mysql-") as config_dir:
        config = Path(config_dir) / "client.cnf"
        config.touch(mode=0o600, exist_ok=False)
        config.write_text("[client]\n" + "".join(f"{k}={option(v)}\n" for k, v in options.items()), encoding="utf-8")
        with tempfile.TemporaryDirectory(prefix=".imtask-dump-", dir=backup.parent) as dump_dir:
            partial = Path(dump_dir) / "snapshot.sql"
            with partial.open("xb") as sql:
                result = subprocess.run(
                    [dump, f"--defaults-file={config}", "--protocol=TCP", "--single-transaction",
                     "--quick", "--skip-lock-tables", "--no-tablespaces", "--set-gtid-purged=OFF", "--hex-blob",
                     "--default-character-set=utf8mb4", "--", database],
                    stdout=sql, stderr=subprocess.DEVNULL, timeout=270,
                )
                os.fsync(sql.fileno())
            if result.returncode or not partial.stat().st_size:
                return 4
            os.link(partial, backup)
    return 0

try:
    sys.exit(main())
except Exception:
    sys.exit(4)
"""


def backup_mysql(connection: tuple, timestamp: str, required: bool) -> bool:
    try:
        code, _ = ssh_run(*connection, remote_python(MYSQL_BACKUP, REMOTE_DIR, timestamp),
                          timeout=310, show=0)
    except (OSError, subprocess.SubprocessError):
        code = 4
    if code == 0:
        print(f"    ✓ MySQL 快照：{REMOTE_DIR}/data/im_task.mysql.bak-{timestamp}.sql")
        return True
    reason = "远端未安装 mysqldump" if code == 3 else "MySQL 备份未成功，请核对连接配置、权限及磁盘"
    print(f"    {'✗' if required else '⚠'} {reason}，{'中止部署' if required else '继续部署'}")
    return not required


def _probe(connection: tuple, port: int, path: str, *, discard_body: bool = False) -> tuple[int, str]:
    url = shlex.quote(f"http://127.0.0.1:{port}{path}")
    code, output = ssh_run(
        *connection, f"""curl -fsS -m 8 {'-o /dev/null ' if discard_body else ''}-w '\\n%{{http_code}}' {url}""",
        timeout=30, show=0, stdout_only=True,
    )
    body, _, status = output.rpartition("\n")
    return (int(status), body) if code == 0 and re.fullmatch(r"[0-9]{3}", status) else (0, "")


def check_health(connection: tuple, public_port: int) -> bool:
    status, body = _probe(connection, public_port, "/healthz")
    try:
        report = json.loads(body)
    except ValueError:
        return False
    return status == 200 and isinstance(report, dict) and all(
        report.get(field) == "ok" for field in ("status", "db", "channel", "crypto")
    )


def verify_release(connection: tuple, public_port: int, admin_port: int) -> bool:
    ok = check_health(connection, public_port)
    print(f"    {'✓' if ok else '✗'} /healthz 四项检查")
    echo_ok = _probe(connection, public_port, "/api/app-events?echostr=DEPLOY_VERIFY_1") == (200, "DEPLOY_VERIFY_1")
    print(f"    {'✓' if echo_ok else '✗'} echostr 回显")
    admin_status, index = _probe(connection, admin_port, "/")
    print(f"    {'✓' if admin_status == 200 else '✗'} 后台 HTTP 200")
    refs = sorted(set(ASSET_REF.findall(index)))
    assets_ok = any(ref.endswith(".js") for ref in refs)
    for ref in refs:
        status, _ = _probe(connection, admin_port, ref, discard_body=True)
        if status != 200:
            print(f"    ✗ 静态资源异常：{ref}（HTTP {status or '请求失败'}）")
            assets_ok = False
    print(f"    {'✓' if assets_ok else '✗'} 静态资源检查（{len(refs)} 项）")
    return ok and echo_ok and admin_status == 200 and assets_ok


def restart_service(connection: tuple) -> bool:
    code, _ = ssh_run(*connection, "systemctl restart imtask && sleep 6 && systemctl is-active imtask",
                      timeout=120, show=2)
    return code == 0


RESTORE_APP = """
import subprocess
import sys
import tempfile
import time
from pathlib import Path

root, name, snapshot = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
backup = root / name
app, version = root / "app", root / "VERSION"
if not backup.is_dir() or backup.is_symlink() or not (backup / "admin_static/index.html").is_file():
    sys.exit("备份目录无效或缺少后台入口")
staging = Path(tempfile.mkdtemp(prefix=time.strftime("app.rollback-%Y%m%d-%H%M%S-"), dir=root))
candidate, previous = staging / "candidate", staging / "previous-app"
previous_version = staging / version.name
subprocess.run(["cp", "-a", "--", str(backup), str(candidate)], check=True)
try:
    if app.exists():
        app.rename(previous)
    if version.exists():
        version.rename(previous_version)
    candidate.rename(app)
    if (app / snapshot).is_file():
        (app / snapshot).rename(version)
except OSError:
    if not candidate.exists():
        app.rename(candidate)
    if previous.exists():
        previous.rename(app)
    if previous_version.exists():
        previous_version.rename(version)
    raise
print("回切前文件保留于 " + staging.name)
"""


def rollback_release(connection: tuple, backup_name: str, public_port: int) -> bool:
    if not BACKUP_NAME.fullmatch(backup_name):
        print("✗ 备份名必须使用 app.bak-YYYYMMDD-HHMMSS 格式")
        return False
    print(f"⇠ 回滚至 {backup_name}")
    try:
        code, _ = ssh_run(*connection, remote_python(RESTORE_APP, REMOTE_DIR, backup_name, VERSION_SNAPSHOT),
                          timeout=180, show=3)
        if code != 0:
            print("✗ 回滚失败，未能恢复应用文件")
        elif not restart_service(connection):
            print("✗ 回滚文件已回切，服务重启失败")
        elif not check_health(connection, public_port):
            print("✗ 回滚文件已回切，/healthz 二次校验失败")
        else:
            print("✓ 回滚完成，服务重启且 /healthz 四项通过")
            return True
    except (OSError, subprocess.SubprocessError):
        print("✗ 回滚时 SSH 或远端命令异常，请核查服务和应用目录状态")
    return False


def acquire_release_lock(connection: tuple) -> bool:
    lock = shlex.quote(f"{REMOTE_DIR}/.release-lock")
    try:
        code, _ = ssh_run(*connection, f"mkdir -- {lock}", timeout=30, show=0)
    except (OSError, subprocess.SubprocessError):
        code = 1
    if code:
        print("✗ 无法获取发布锁，请核对远端连接及是否有发布或回滚正在执行")
    return code == 0


def release_lock(connection: tuple) -> None:
    lock = shlex.quote(f"{REMOTE_DIR}/.release-lock")
    try:
        code, _ = ssh_run(*connection, f"rmdir -- {lock}", timeout=30, show=0)
    except (OSError, subprocess.SubprocessError):
        code = 1
    if code:
        print(f"⚠ 发布锁清理失败，请核查 {REMOTE_DIR}/.release-lock")


def _tar_admin_assets(tar_path: Path) -> list[str]:
    """提取本次发布包内的全部前端静态资源名（含代码分割懒加载 chunk），防止清理步骤误删。"""
    if not tar_path.is_file():
        return []
    try:
        with tarfile.open(tar_path, "r:gz") as tf:
            return sorted({
                Path(m.name).name
                for m in tf.getmembers()
                if m.isfile() and m.name.startswith("app/admin_static/assets/")
            })
    except (OSError, tarfile.TarError):
        return []


def deploy_release(connection: tuple, tar_path: Path, *, skip_deps: bool, mysql_backup: bool) -> int:
    remote_dir = shlex.quote(REMOTE_DIR)
    timestamp = time.strftime("%Y%m%d-%H%M%S")
    backup = f"app.bak-{timestamp}"
    current_assets = _tar_admin_assets(tar_path)
    print(f"③ 服务器备份（app → {backup}，并备份 VERSION 与 .env）")
    code, _ = ssh_run(
        *connection,
        f"cd {remote_dir} && test ! -e {backup} && test ! -e .env.bak-{timestamp} && "
        'stage=$(mktemp -d .app-backup-XXXXXX) && '
        'cp -a -- app "$stage/app" && '
        f'(test ! -f VERSION || cp -p -- VERSION "$stage/app/{VERSION_SNAPSHOT}") && '
        f'install -m 600 -- .env "$stage/env" && mv -T -- "$stage/app" {backup} && '
        f'mv -T -- "$stage/env" .env.bak-{timestamp} && rmdir -- "$stage"',
        timeout=120, show=2,
    )
    if code != 0:
        print("✗ 应用备份失败，中止部署")
        return 1
    if not backup_mysql(connection, timestamp, mysql_backup):
        return 1

    public_port, admin_port = remote_ports(connection)
    remote_tar = f"/tmp/{tar_path.name}"
    print("④ 上传并覆盖应用与版本文件")
    if scp_upload(*connection, tar_path, remote_tar) != 0:
        return 1

    try:
        code, _ = ssh_run(
            *connection,
            f"cd {remote_dir} && find app -name '__pycache__' -type d -exec rm -rf {{}} + && "
            f"tar -xzf {shlex.quote(remote_tar)} && rm -f -- {shlex.quote(remote_tar)}",
            timeout=180, show=2,
        )
        if code != 0:
            raise RuntimeError("解包失败")

        if not skip_deps:
            print("⑤ 依赖安装")
            code, _ = ssh_run(
                *connection,
                f"cd {remote_dir} && .venv/bin/pip install -q --disable-pip-version-check "
                "-i https://mirrors.aliyun.com/pypi/simple/ --trusted-host mirrors.aliyun.com "
                '-r requirements.txt && .venv/bin/python -c "import fastapi,uvicorn,httpx,Crypto,dotenv"',
                timeout=900, show=3,
            )
            if code != 0:
                raise RuntimeError("依赖安装失败")

        print("⑥ 重启服务")
        if not restart_service(connection):
            raise RuntimeError("服务重启失败")
        print(f"⑦ 验收（业务 {public_port}，后台 {admin_port}）")
        if not verify_release(connection, public_port, admin_port):
            raise RuntimeError("发布验收失败")
    except RuntimeError as exc:
        print(f"✗ {exc}，自动回滚")
        return 2 if rollback_release(connection, backup, public_port) else 3
    except (OSError, subprocess.SubprocessError):
        print("✗ 发布连接或远端命令异常，自动回滚")
        return 2 if rollback_release(connection, backup, public_port) else 3

    cleanup_release(connection, current_assets=current_assets)
    print("\n✅ 部署完成且验收通过")
    print(f"   应用备份：{REMOTE_DIR}/{backup}（可用 rollback_remote.py --to {backup} 回切）")
    return 0


def cleanup_release(connection: tuple, *, current_assets: list[str] | None = None) -> None:
    remote_dir = shlex.quote(REMOTE_DIR)
    print("⑧ 清理生产目录：未被引用的历史构建产物 + tests/scripts 残留")
    extra_keep = "\n".join(name for name in (current_assets or []) if re.fullmatch(r"[A-Za-z0-9._-]+", name))
    keep_cmd = (
        f"cd {remote_dir} || exit 1; "
        "KEEP=$( (cat app/admin_static/index.html; cat app.bak-*/admin_static/index.html 2>/dev/null) "
        "| grep -o '/assets/[A-Za-z0-9._-]*' | sed 's#^/assets/##' ); "
        "KEEP=$( printf '%s\\n%s\\n' \"$KEEP\" " + shlex.quote(extra_keep) + " | sed '/^$/d' | sort -u ); "
        "if [ -n \"$KEEP\" ]; then removed=0; for f in app/admin_static/assets/*; do "
        "[ -f \"$f\" ] || continue; b=$(basename \"$f\"); "
        "printf '%s\\n' \"$KEEP\" | grep -Fqx -- \"$b\" || { rm -f -- \"$f\"; removed=$((removed+1)); }; done; "
        "echo ASSETS_REMOVED=$removed; else echo ASSETS_KEEP_EMPTY_SKIP; fi; "
        "rm -rf -- scripts tests /tmp/imtask_tests.tar.gz 2>/dev/null; echo CLEAN_DONE"
    )
    ssh_run(*connection, keep_cmd, timeout=120, show=3)

    # 清理旧备份（保留最近 BACKUP_KEEP 份）
    # 备份轮转：删除前先把「将被删除的清单」打印出来留痕（workbuddy 分支 165a3bc 合入）。
    # 2026-11-06 排序修正（teleagent 实测铁证）：轮转一律用「文件名 sort」，不用 mtime 倒序列法
    #   原因：.env 自 10-29 未改过，cp -a 保留了源 mtime → 全部 .env.bak mtime 相同 →
    #   mtime 排序退化，历次部署一直在「删新留旧」（实测：mtime 排序删的是
    #   20261106-121628 最新备份；sort 删的是 20261029 最旧）。备份名含
    #   时间戳天然单调，业界（Capistrano keep last N）也一律按目录名排序。
    print("⑨ 备份轮转（删除前先列清单留痕）")
    date_glob = "[0-9]" * 8 + "-" + "[0-9]" * 6
    for pattern, keep, remove in (
        (f"app.bak-{date_glob}", BACKUP_KEEP, "-rf"),
        (f"app.rollback-{date_glob}-*", BACKUP_KEEP, "-rf"),
        (f".env.bak-{date_glob}", BACKUP_KEEP, "-f"),
        (f"data/im_task.db.bak-{date_glob}", DB_BACKUP_KEEP, "-f"),
        (f"data/im_task.mysql.bak-{date_glob}.sql", DB_BACKUP_KEEP, "-f"),
    ):
        ssh_run(*connection,
                f"cd {remote_dir} && ls -1d {pattern} 2>/dev/null | sort | head -n -{keep} | "
                f'while IFS= read -r path; do printf "将删除: %s\\n" "$path"; rm {remove} -- "$path"; done',
                timeout=60, show=40)


def main() -> int:
    ap = argparse.ArgumentParser(description="IMTask 远程一键部署")
    ap.add_argument("--host", default=DEFAULT_HOST)
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--user", default=DEFAULT_USER)
    ap.add_argument("--key", default=DEFAULT_KEY)
    ap.add_argument("--dry-run", action="store_true", help="只打包并预检服务器")
    ap.add_argument("--skip-deps", action="store_true")
    ap.add_argument("--mysql-backup", action="store_true", help="要求 MySQL 快照成功，失败时中止部署")
    ap.add_argument("--allow-drift", action="store_true", help="允许工作区与版本库不一致")
    args = ap.parse_args()
    connection = (args.host, args.port, args.user, args.key)
    if not Path(args.key).is_file():
        raise SystemExit(f"✗ 私钥不存在: {args.key}")

    print("⓪ 版本库一致性检查（工作区 vs git）")
    check_repo_sync(args.allow_drift)

    print("① 打包（app/、requirements.txt、VERSION）")
    tar_path, count, names = build_tarball()
    try:
        assert_no_tests(names)
        assert_admin_assets(names)
        print(f"    {count} 个文件，{tar_path.stat().st_size / 1024:.0f} KB，后台文件断言通过")

        print(f"② 连通与预检 {args.user}@{args.host}:{args.port}")
        remote_dir = shlex.quote(REMOTE_DIR)
        code, _ = ssh_run(*connection, f"cd {remote_dir} && systemctl is-active imtask && "
                          "test -f .env && test -x .venv/bin/python", timeout=40, show=5)
        if code:
            print("✗ 预检失败（SSH、服务、.env 或 .venv 不满足），中止")
            return 1
        if args.dry_run:
            print("③ --dry-run 预检完成")
            return 0
        if not acquire_release_lock(connection):
            return 1
        try:
            return deploy_release(connection, tar_path, skip_deps=args.skip_deps, mysql_backup=args.mysql_backup)
        finally:
            release_lock(connection)
    finally:
        tar_path.unlink(missing_ok=True)


if __name__ == "__main__":
    sys.exit(main())
