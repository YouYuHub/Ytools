"""root / 普通管理员 / 普通账户的管理层级。"""
import time

import pytest

from memory.identity_store import IdentityStore, Denied
from security.principal import Principal
from security import usernames, quotas
from security.settings import SecuritySettings

PASSWORD = "role hierarchy fixture password 2026"


@pytest.fixture
def accounts(tmp_path, monkeypatch):
    from memory import chat_memory
    monkeypatch.setattr(chat_memory, "HISTORY_ROOT", tmp_path / "history_files")
    store = IdentityStore(SecuritySettings(tmp_path / "history_files/state/security", require_mfa=False))
    store.prepare()
    root = store.create_user("first-admin", PASSWORD, "admin", bootstrap=True)
    admin = store.create_user("second-admin", PASSWORD, "admin", actor=root["id"])
    member = store.create_user("member", PASSWORD, actor=root["id"])
    operator = store.create_user("operator", PASSWORD, "operator", actor=root["id"])
    return store, root, admin, member, operator


def test_first_account_is_unique_root_and_existing_admin_promotes(accounts):
    store, root, *_ = accounts
    assert root["role"] == "root"
    with pytest.raises(ValueError, match="角色无效"):
        store.create_user("another-root", PASSWORD, "root", actor=root["id"])
    with store.database(True) as db:
        db.execute("UPDATE users SET role='admin' WHERE id=?", (root["id"],))
    assert store.promote_earliest_admin() == root["id"]
    assert store.user(root["id"])["role"] == "root"
    assert store.promote_earliest_admin() is None  # 幂等


def test_ordinary_admin_cannot_delete_demote_disable_or_reset_other_admin(accounts):
    store, root, admin, *_ = accounts
    for operation in (
        lambda: store.delete_user(admin["id"], root["id"], confirm=True),
        lambda: store.change_user(admin["id"], root["id"], role="member"),
        lambda: store.change_user(admin["id"], root["id"], enabled=False),
        lambda: store.reset_password(admin["id"], root["id"], PASSWORD + " changed"),
    ):
        with pytest.raises(Denied, match="最高管理员"):
            operation()
    assert store.user(root["id"])["role"] == "root"


def test_root_can_delete_other_admin_and_admin_can_delete_non_admin(accounts):
    store, root, admin, member, operator = accounts
    store.delete_user(root["id"], admin["id"], confirm=True)
    assert store.user(admin["id"]) is None
    store.delete_user(root["id"], operator["id"], confirm=True)
    assert store.user(operator["id"]) is None
    store.delete_user(root["id"], member["id"], confirm=True)
    assert store.user(member["id"]) is None


def test_last_enabled_admin_guard_applies_to_root_and_admin(accounts):
    store, root, admin, member, _ = accounts
    store.change_user(root["id"], admin["id"], enabled=False)
    with pytest.raises(Denied, match="最后一个有效管理员"):
        store.delete_user(root["id"], root["id"], password=PASSWORD, confirm=True)
    assert store.initialized()
    # 普通管理员也不能借运维入口绕过防失管保护。
    store.change_user(root["id"], admin["id"], role="member")
    with pytest.raises(Denied, match="最后一个有效管理员"):
        store.delete_user("local-cli", root["id"], confirm=True)


def test_root_login_name_is_fixed_but_normal_admin_can_rename(accounts):
    store, root, admin, *_ = accounts
    cookie = store.login(root["username"], PASSWORD)
    principal = store.authenticate(cookie)
    assert usernames.status(store, principal)["can_change"] is False
    assert usernames.status(store, principal)["is_root"] is True
    with pytest.raises(Denied, match="不可修改"):
        usernames.change(store, principal, "new-root-name", PASSWORD)


def test_principal_and_quota_treat_root_as_admin(accounts):
    store, root, admin, member, _ = accounts
    principal = Principal(root["id"], root["username"], "root", "login", 1, True, "csrf", store)
    assert principal.admin and principal.root
    assert quotas.limits(store, root)["daily_calls"] == 0
    with pytest.raises(Denied, match="最高管理员"):
        quotas.update(store, admin["id"], root["id"], {"daily_calls": 5})
    assert quotas.update(store, root["id"], admin["id"], {"daily_calls": 5})["daily_calls"] == 5
