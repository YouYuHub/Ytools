"""账号删除（完整注销）：delete_user 存储层 + purge_account_disk 磁盘清理。"""
import json
import sqlite3
from pathlib import Path

import pytest

from memory.identity_store import IdentityStore, Denied
from memory import task_template_store
from security.account_deletion import purge_account_disk, HISTORY_ROOT
from security.principal import CURRENT
from security.settings import SecuritySettings

PASSWORD = "correct horse battery staple 25"


@pytest.fixture
def storage(tmp_path, monkeypatch):
    from memory import chat_memory, permission_store
    root = tmp_path / "history_files"
    root.mkdir()
    monkeypatch.setattr(chat_memory, "HISTORY_ROOT", root)
    monkeypatch.setattr(task_template_store, "ROOT", root / "task_templates")
    monkeypatch.setattr(permission_store, "ROOT", root / "state")  # task_costs 预算/用量也隔离到 tmp
    import security.account_deletion as deletion
    monkeypatch.setattr(deletion, "HISTORY_ROOT", root)
    store = IdentityStore(SecuritySettings(root / "state/security", require_mfa=False))
    store.prepare()
    admin = store.create_user("admin", PASSWORD, "admin", bootstrap=True)
    member = store.create_user("member", PASSWORD, actor=admin["id"])
    yield tmp_path, root, store, admin, member
    CURRENT.set(None)


def _seed_disk(root, store, member):
    """在磁盘上铺该用户的会话目录、模板库、预算，供删除后断言清理。"""
    store.register("sess1", member["id"])
    session_dir = root / "users" / member["id"] / "sessions" / "sess1"
    session_dir.mkdir(parents=True, exist_ok=True)
    (session_dir / "sess1_chat.jsonl").write_text('{"_meta":{}}\n', encoding="utf-8")
    (session_dir / "files").mkdir(exist_ok=True)
    template_dir = root / "task_templates" / member["id"]
    template_dir.mkdir(parents=True, exist_ok=True)
    (template_dir / "templates.sqlite3").write_bytes(b"stub")
    return session_dir


def test_self_delete_removes_all_rows_and_disk(storage):
    _, root, store, admin, member = storage
    session_dir = _seed_disk(root, store, member)
    store.audit(member["id"], "user.login", member["id"])  # 留痕数据应保留
    ids = store.delete_user(member["id"], member["id"], password=PASSWORD, confirm=True)
    assert ids == ["sess1"]
    assert store.user(member["id"]) is None
    with store.database() as db:
        for table in ("users", "login_sessions", "recovery_codes", "mfa_devices", "mfa_state",
                      "mfa_changes", "mfa_recovery_required", "account_limits", "account_usage",
                      "user_preferences"):
            col = "id" if table == "users" else "user_id"
            assert db.execute(f"SELECT 1 FROM {table} WHERE {col}=?", (member["id"],)).fetchone() is None, table
        assert db.execute("SELECT 1 FROM session_catalog WHERE owner=?", (member["id"],)).fetchone() is None
        # 审计留痕保留
        assert db.execute("SELECT 1 FROM audit WHERE action='user.delete'").fetchone() is not None
    # 管理员不受影响
    assert store.user(admin["id"]) is not None
    result = purge_account_disk(member["id"], ids)
    assert not result["failed"], result
    assert not session_dir.exists()
    assert not (root / "users" / member["id"]).exists()
    assert not (root / "task_templates" / member["id"]).exists()


def test_purge_clears_task_costs(storage):
    from memory import task_cost_store as costs
    _, root, store, admin, member = storage
    _seed_disk(root, store, member)
    with costs.database() as db:
        db.execute("INSERT OR REPLACE INTO settings(scope,data) VALUES('session:sess1','{}')")
        db.execute("INSERT OR REPLACE INTO sessions(session,baseline) VALUES('sess1','{}')")
        db.execute("INSERT OR REPLACE INTO tasks(id,session,data) VALUES('t1','sess1','{}')")
        db.execute("INSERT OR REPLACE INTO calls(id,task,data) VALUES('c1','t1','{}')")
    purge_account_disk(member["id"], ["sess1"])
    with costs.database() as db:
        assert db.execute("SELECT 1 FROM settings WHERE scope='session:sess1'").fetchone() is None
        assert db.execute("SELECT 1 FROM sessions WHERE session='sess1'").fetchone() is None
        assert db.execute("SELECT 1 FROM tasks WHERE session='sess1'").fetchone() is None
        assert db.execute("SELECT 1 FROM calls WHERE id='c1'").fetchone() is None


def test_delete_requires_confirm(storage):
    _, _, store, _, member = storage
    with pytest.raises(Denied, match="确认"):
        store.delete_user(member["id"], member["id"], password=PASSWORD, confirm=False)
    assert store.user(member["id"]) is not None


def test_self_delete_wrong_password_rejected(storage):
    _, _, store, _, member = storage
    with pytest.raises(Denied, match="密码"):
        store.delete_user(member["id"], member["id"], password="wrong", confirm=True)
    assert store.user(member["id"]) is not None


def test_last_admin_cannot_be_deleted(storage):
    _, _, store, admin, member = storage
    # 唯一启用 admin 自助删除 → 拒绝
    with pytest.raises(Denied, match="最后一个有效管理员"):
        store.delete_user(admin["id"], admin["id"], password=PASSWORD, confirm=True)
    # 管理员删除唯一启用 admin 也拒绝
    with pytest.raises(Denied, match="最后一个有效管理员"):
        store.delete_user(admin["id"], admin["id"], password=PASSWORD, confirm=True)
    assert store.user(admin["id"]) is not None


def test_admin_delete_other_without_password(storage):
    _, root, store, admin, member = storage
    # 先建第二个 admin，避免触发最后管理员保护（针对被删对象是 member，本不触发，双保险）
    store.create_user("admin2", PASSWORD, "admin", actor=admin["id"])
    ids = store.delete_user(admin["id"], member["id"], confirm=True)  # 管理员删他人不需要对方密码
    assert store.user(member["id"]) is None
    assert store.user(admin["id"]) is not None


def test_nonexistent_user_rejected(storage):
    _, _, store, admin, _ = storage
    with pytest.raises(Denied, match="不存在"):
        store.delete_user(admin["id"], "0" * 32, confirm=True)


def test_mfa_user_delete_requires_valid_code(storage):
    _, _, store, admin, member = storage
    # 给 member 设置 MFA
    principal = store.authenticate(store.login("member", PASSWORD))
    store.start_mfa(principal, PASSWORD)
    # start_mfa 只写入 pending；直接用内部方法生成并确认太繁琐，改为手动置 secret + 恢复码
    with store.database(True) as db:
        db.execute("UPDATE users SET mfa_secret=? WHERE id=?", (store.encrypt("JBSWY3DPEHPK3PXP"), member["id"]))
        db.execute("INSERT INTO recovery_codes VALUES(?,?)", (member["id"], __import__("security.crypto", fromlist=["digest"]).digest("a" * 24)))
    # 无码 → 拒绝
    with pytest.raises(Denied):
        store.delete_user(member["id"], member["id"], password=PASSWORD, code="", confirm=True)
    assert store.user(member["id"]) is not None
    # 有效恢复码（一次性）→ 通过
    ids = store.delete_user(member["id"], member["id"], password=PASSWORD, code="a" * 24, confirm=True)
    assert store.user(member["id"]) is None


def test_offline_cli_delete(storage):
    _, root, store, admin, member = storage
    _seed_disk(root, store, member)
    # 运维通道：actor="local-cli"，无需密码/MFA，仍受最后管理员保护
    ids = store.delete_user("local-cli", member["id"], confirm=True)
    assert store.user(member["id"]) is None
    assert ids == ["sess1"]
    # 运维也不能删最后一个启用管理员
    with pytest.raises(Denied, match="最后一个有效管理员"):
        store.delete_user("local-cli", admin["id"], confirm=True)
