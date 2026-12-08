import ipaddress
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.config import Config
from app.state import StateStore
from scripts import deploy_remote as deploy
from scripts import rollback_remote, sync_review


ROOT = Path(__file__).resolve().parents[1]
DELIVERY_TEMPLATES = (
    "VERSION", "CHANGELOG.md", ".env.example",
    "deploy/Dockerfile", "deploy/Dockerfile.dockerignore", "deploy/docker-compose.yml",
    "deploy/init-pg/01-init-sag.sql",
    "deploy/imtask.service.tpl", "deploy/nginx-imtask.conf.tpl",
)
CONNECTION = ("release.invalid", 22, "operator", "fixture-key")
HEALTH_OK = json.dumps(dict.fromkeys(("status", "db", "channel", "crypto"), "ok"))


def run_cli(*args, env=None):
    return subprocess.run(
        [sys.executable, *args], cwd=ROOT, env=env, capture_output=True,
        text=True, encoding="utf-8", timeout=30,
    )


def test_delivery_templates_contain_only_examples():
    assert (ROOT / "VERSION").read_text(encoding="utf-8").strip() == "1.3.0"
    allowed = [ipaddress.ip_network(cidr) for cidr in ("0.0.0.0/32", "127.0.0.0/8", "192.0.2.0/24")]
    forbidden = ("德" + "阳", "春" + "促", "Hds" + "22999" + "!")
    for relative in DELIVERY_TEMPLATES:
        content = (ROOT / relative).read_text(encoding="utf-8")
        assert content.strip() and all(value not in content for value in forbidden), relative
        for match in re.findall(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])", content):
            assert any(ipaddress.ip_address(match) in network for network in allowed), relative
    template = (ROOT / ".env.example").read_text(encoding="utf-8")
    assert re.search(r"^IMT_MYSQL_PASSWORD=$", template, re.M)
    assert re.search(r"^IMT_ENC_KEY=$", template, re.M)
    assert re.search(r"^SAG_PG_PASSWORD=$", template, re.M)
    assert re.search(r"^SAG_SECRET_KEY=$", template, re.M)
    assert re.search(r"^COMPOSE_PROFILES=local-db,kb$", template, re.M)

    compose = (ROOT / "deploy/docker-compose.yml").read_text(encoding="utf-8")
    for required in (
        "sag-postgres:",
        "image: pgvector/pgvector:pg16",
        "max_connections=200",
        "sag-api:",
        "SAG_API_EXTRAS: postgres",
        "SAG_DATABASE_URL:",
        "SAG_SAG_RELATIONAL_PROVIDER: postgres",
        "SAG_SAG_VECTOR_PROVIDER: pgvector",
        "SAG_SAG_PG_HOST: sag-postgres",
        "SAG_SAG_PG_DATABASE:",
    ):
        assert required in compose, required

    init_sql = (ROOT / "deploy/init-pg/01-init-sag.sql").read_text(encoding="utf-8")
    assert "\\c sag_meta\nCREATE EXTENSION IF NOT EXISTS vector;" in init_sql
    assert "\\c sag_engine\nCREATE EXTENSION IF NOT EXISTS vector;" in init_sql


def test_standard_env_controls_channel_and_logs(tmp_path, monkeypatch):
    names = ("APP_ID", "APP_SECRET", "VERIFY_TOKEN", "ENCRYPT_KEY", "API_BASE")
    for name in names:
        monkeypatch.delenv(f"IMT_{name}", raising=False)
        monkeypatch.setenv(f"IMT_ZDXLZ_{name}", f"fixture-{name}")
    monkeypatch.setenv("IMT_LOGS_DIR", str(tmp_path / "separate-logs"))
    monkeypatch.setenv("IMT_PUBLIC_PORT", "9020")
    monkeypatch.setenv("IMT_ADMIN_PORT", "9013")
    monkeypatch.setenv("IMT_PUBLIC_BASE_URL", "https://tasks.example.com")
    cfg = Config.from_env(tmp_path / "missing.env")
    assert all(getattr(cfg, name.lower()) == f"fixture-{name}" for name in names)
    assert cfg.logs_dir == tmp_path / "separate-logs"
    monkeypatch.setenv("IMT_APP_ID", "legacy-fixture")
    assert Config.from_env(tmp_path / "missing.env").app_id == "legacy-fixture"


@pytest.fixture
def cli_env(tmp_path):
    return dict(
        os.environ, IMT_PUBLIC_PORT="9020", IMT_ADMIN_PORT="9013", PYTHONIOENCODING="utf-8",
        IMT_PUBLIC_BASE_URL="https://tasks.example.com", IMT_DATA_DIR=str(tmp_path),
        IMT_LOGS_DIR=str(tmp_path / "logs"), IMT_ENC_KEY="",
        IMT_MYSQL_CONNECT_TIMEOUT="5", IMT_MYSQL_READ_TIMEOUT="5", IMT_MYSQL_WRITE_TIMEOUT="5",
    )


@pytest.mark.parametrize("location", ["file", "env"])
@pytest.mark.parametrize("healthy", [True, False])
def test_doctor_offline_exit_and_key_redaction(tmp_path, cli_env, location, healthy):
    key = "5f" * 32 if healthy else "invalid-test-key-marker"
    key_file = tmp_path / "config_key.hex"
    if location == "file":
        key_file.write_text(key, encoding="utf-8")
    else:
        cli_env["IMT_ENC_KEY"] = key
    result = run_cli("-m", "app.cli", "doctor", "--skip-db", env=cli_env)
    output = result.stdout + result.stderr
    assert result.returncode == (0 if healthy else 1), output
    assert key not in output
    assert "已按参数跳过 MySQL 联机检查" in output
    assert ("[FAIL]" in output) is not healthy
    if location == "file":
        assert key_file.read_text(encoding="utf-8") == key
    else:
        assert not key_file.exists()


def test_init_idempotent_and_mysql_doctor(cli_env):
    for _ in range(2):
        result = run_cli("-m", "app.cli", "init", env=cli_env)
        assert result.returncode == 0, result.stdout + result.stderr
        assert "admin 尚未设置密码" in result.stdout
    with closing(StateStore(data_dir=Path(cli_env["IMT_DATA_DIR"]))) as store:
        assert store.db.get_schema_version() > 0
        assert store.get_admin_by_username("admin") is None
        store.upsert_admin_user("admin", "Fixture-Admin-2026", must_change=True)
        before = store.get_admin_by_username("admin")
        result = run_cli("-m", "app.cli", "init", env=cli_env)
        assert result.returncode == 0 and "首次登录后需修改密码" in result.stdout
        assert store.get_admin_by_username("admin") == before
    result = run_cli("-m", "app.cli", "doctor", env=cli_env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "[OK] MySQL 连接正常" in result.stdout
    assert "[OK] 数据库及连接字符集均为 utf8mb4" in result.stdout


def test_tarball_includes_version_and_excludes_db_and_tests(tmp_path, monkeypatch):
    monkeypatch.setenv("TEMP", str(tmp_path))
    archive, count, names = deploy.build_tarball()
    with tarfile.open(archive, "r:gz") as tar:
        assert tar.getnames() == names and count == len(names)
        assert tar.extractfile("VERSION").read().strip() == b"1.3.0"
    deploy.assert_no_tests(names)
    deploy.assert_admin_assets(names)
    assert all("/tests/" not in f"/{name}/" and not name.endswith((".db", ".db-wal", ".db-shm")) for name in names)
    for forbidden in ("tests/test_release.py", "app/child/tests/fixture.py", "app/sample.DB", "x.db-wal", "x.db-shm"):
        with pytest.raises(SystemExit):
            deploy.assert_no_tests([forbidden])


@pytest.mark.parametrize("failure", [None, "restart", "healthz", "echostr", "admin", "asset", "timeout", "rollback-health"])
def test_release_validation_and_automatic_rollback(failure, tmp_path, monkeypatch, capsys):
    calls = []
    started = 0

    def fake_ssh(_host, _port, _user, _key, command, **kwargs):
        nonlocal started
        calls.append(command)
        if "systemctl restart" in command:
            started += 1
            return (1, "inactive") if failure == "restart" and started == 1 else (0, "active")
        if command.startswith("curl "):
            if "/healthz" in command:
                assert ":19020/healthz" in command
                if failure == "timeout" and started == 1:
                    raise subprocess.TimeoutExpired("fixture", 30)
                bad_health = (started == 1 and failure == "healthz") or (started == 2 and failure == "rollback-health")
                body = HEALTH_OK.replace('"crypto": "ok"', '"crypto": "unconfigured"') if bad_health else HEALTH_OK
                return 0, f"{body}\n200"
            if "echostr=" in command:
                assert ":19020/api/app-events" in command
                body = "unexpected" if failure == "echostr" else "DEPLOY_VERIFY_1"
                return 0, f"{body}\n200"
            assert ":19013/" in command
            if "/assets/" in command:
                return (22, "\n404") if failure in {"asset", "rollback-health"} else (0, "\n200")
            body = '<script src="/assets/index-fixture.js"></script><link href="/assets/index-fixture.css">'
            return 0, f"{body}\n{'302' if failure == 'admin' else '200'}"
        if "values = dotenv_values" in command:
            return 0, "19020|19013\n"
        return 0, ""

    monkeypatch.setattr(deploy, "ssh_run", fake_ssh)
    monkeypatch.setattr(deploy, "scp_upload", Mock(return_value=0))
    monkeypatch.setattr(deploy.time, "strftime", lambda _: "20261204-123456")
    status = deploy.deploy_release(CONNECTION, tmp_path / "fixture.tar.gz", skip_deps=True, mysql_backup=False)
    out = capsys.readouterr().out
    if failure is None:
        assert status == 0 and started == 1
        assert "部署完成且验收通过" in out
    else:
        assert status == (3 if failure == "rollback-health" else 2) and started == 2
        assert "自动回滚" in out
        assert ("二次校验失败" if failure == "rollback-health" else "回滚完成") in out
        assert any("app.bak-20261204-123456" in cmd and "previous-app" in cmd for cmd in calls)
        assert ":19020/healthz" in calls[-1]
        assert not any("ASSETS_REMOVED" in cmd for cmd in calls)


def test_remote_port_fallback_is_per_port(monkeypatch):
    monkeypatch.setattr(deploy, "ssh_run", Mock(return_value=(0, "19020|99999\n")))
    assert deploy.remote_ports(CONNECTION) == (19020, 9013)
    monkeypatch.setattr(deploy, "ssh_run", Mock(return_value=(1, "19020|19013\n")))
    assert deploy.remote_ports(CONNECTION) == (9020, 9013)


def test_mysql_backup_is_optional_unless_requested(monkeypatch, capsys):
    ssh = Mock(return_value=(3, "untrusted fixture output"))
    monkeypatch.setattr(deploy, "ssh_run", ssh)
    assert deploy.backup_mysql(CONNECTION, "20261204-123456", required=False)
    assert not deploy.backup_mysql(CONNECTION, "20261204-123456", required=True)
    assert "--single-transaction" in ssh.call_args.args[4]
    assert ssh.call_args.kwargs["show"] == 0
    output = capsys.readouterr().out
    assert "未安装 mysqldump" in output and "继续部署" in output and "中止部署" in output
    assert "untrusted fixture output" not in output


@pytest.mark.parametrize("dump_returncode", [0, 1])
def test_mysql_dump_passes_credentials_only_in_private_option_file(dump_returncode, tmp_path, monkeypatch, capsys):
    directory = tmp_path / "remote"
    directory.mkdir()
    password = 'test # password "with quotes"'
    (directory / ".env").write_text(
        f"IMT_MYSQL_USER=fixture-user\nIMT_MYSQL_PASSWORD='{password}'\nIMT_MYSQL_DATABASE=fixture_test\n",
        encoding="utf-8",
    )
    snapshots = []

    def fake_dump(args, *, stdout, stderr, timeout):
        assert password not in " ".join(args)
        assert args[0] == "fake-mysqldump" and "--single-transaction" in args
        assert args[-1] == "fixture_test" and stderr == subprocess.DEVNULL
        config = Path(args[1].split("=", 1)[1])
        assert config.read_text(encoding="utf-8").splitlines()[-1] == 'password="test # password \\"with quotes\\""'
        if os.name == "posix":
            assert config.stat().st_mode & 0o777 == 0o600
        snapshots.extend((config, Path(stdout.name)))
        os.write(stdout.fileno(), b"-- simulated dump\n")
        return SimpleNamespace(returncode=dump_returncode)

    monkeypatch.setattr(shutil, "which", lambda _: "fake-mysqldump")
    monkeypatch.setattr(subprocess, "run", fake_dump)
    monkeypatch.setattr(os, "umask", Mock())
    monkeypatch.setattr(sys, "argv", ["remote", str(directory), "20261204-123456"])
    with pytest.raises(SystemExit) as excinfo:
        exec(deploy.MYSQL_BACKUP, {})
    assert snapshots and all(not path.exists() for path in snapshots)
    assert excinfo.value.code == (0 if dump_returncode == 0 else 4)
    if dump_returncode == 0:
        [snapshot] = (directory / "data").glob("*.sql")
        assert snapshot.read_bytes() == b"-- simulated dump\n"
    else:
        assert not list((directory / "data").iterdir())
    assert password not in capsys.readouterr().out


@pytest.mark.parametrize("has_version", [True, False])
def test_restore_switches_app_and_version_and_keeps_backup(has_version, tmp_path, monkeypatch):
    def create_app(directory, html):
        path = directory / "admin_static" / "index.html"
        path.parent.mkdir(parents=True)
        path.write_text(html, encoding="utf-8")
        return path

    current = create_app(tmp_path / "app", "new")
    old = create_app(tmp_path / "app.bak-20261204-123456", "old")
    version = tmp_path / "VERSION"
    version.write_text("1.3.0", encoding="utf-8")
    snapshot = old.parents[1] / deploy.VERSION_SNAPSHOT
    if has_version:
        snapshot.write_text("1.2.0", encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["remote", str(tmp_path), old.parents[1].name, deploy.VERSION_SNAPSHOT])
    monkeypatch.setattr(subprocess, "run", lambda args, **kw: shutil.copytree(args[-2], args[-1]))
    exec(deploy.RESTORE_APP, {})
    assert current.read_text(encoding="utf-8") == old.read_text(encoding="utf-8") == "old"
    assert not (tmp_path / "app" / deploy.VERSION_SNAPSHOT).exists()
    if has_version:
        assert version.read_text(encoding="utf-8") == "1.2.0"
    else:
        assert not version.exists()
    [saved_version] = tmp_path.glob("app.rollback-*/VERSION")
    assert saved_version.read_text(encoding="utf-8") == "1.3.0"


def test_rollback_help_and_no_default_operation():
    for args in ((), ("--help",)):
        result = run_cli("scripts/rollback_remote.py", *args, env=dict(os.environ, PYTHONIOENCODING="utf-8"))
        assert result.returncode == 0 and "--to" in result.stdout


def test_rollback_lists_or_restores_only_on_explicit_action(tmp_path, monkeypatch, capsys):
    key = tmp_path / "fixture-key"
    key.touch()
    ssh = Mock(return_value=(0, "app.bak-20261204-123456\n"))
    monkeypatch.setattr(deploy, "ssh_run", ssh)
    assert rollback_remote.main(["--key", str(key), "--host", "fixture.invalid", "--list"]) == 0
    assert "app.bak-20261204-123456" in capsys.readouterr().out
    ssh.assert_called_once()
    assert ssh.call_args.args[0] == "fixture.invalid"
    with pytest.raises(SystemExit, match="2"):
        rollback_remote.main(["--to", "../app.bak-20261204-123456"])
    assert ssh.call_count == 1
    restore = Mock(return_value=True)
    monkeypatch.setattr(deploy, "rollback_release", restore)
    monkeypatch.setattr(deploy, "remote_ports", lambda _: (19020, 19013))
    assert rollback_remote.main(["--key", str(key), "--to", "app.bak-20261204-123456"]) == 0
    assert restore.call_args.args[1:] == ("app.bak-20261204-123456", 19020)


def test_delivery_manifest_syncs_and_gate_blocks_drift(tmp_path, monkeypatch):
    ws, review = tmp_path / "workspace", tmp_path / "review"
    (review / ".git").mkdir(parents=True)
    (review / "backend").mkdir()
    for name in DELIVERY_TEMPLATES:
        destination = ws / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / name, destination)
    monkeypatch.setattr(sync_review, "WS", ws)
    monkeypatch.setattr(sync_review, "REPO", review)
    sync_review.sync_backend()
    for name in DELIVERY_TEMPLATES:
        assert deploy._same_content(ws / name, review / "backend" / name)
    monkeypatch.setattr(deploy, "ROOT", ws)
    monkeypatch.setattr(deploy, "REPO_ROOT", review)
    monkeypatch.setenv("IMT_ADMIN_UI_SRC", str(tmp_path / "missing-src"))
    monkeypatch.setattr(deploy.subprocess, "run", Mock(return_value=SimpleNamespace(returncode=0, stdout="")))
    deploy.check_repo_sync(allow_drift=False)
    (review / "backend" / "VERSION").write_text("1.2.0\n", encoding="utf-8")
    with pytest.raises(SystemExit, match="1"):
        deploy.check_repo_sync(allow_drift=False)
