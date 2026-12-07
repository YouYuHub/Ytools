"""账号注销后的磁盘数据物理清理（与 identity_store.delete_user 配套）。

delete_user 在事务内删除身份库全部关联行并返回该用户的会话 ID 列表；
本模块负责事务外的文件系统清理：用户数据目录、任务模板库、任务预算与用量。
审计日志（identity.audit / permission journal）按留痕策略保留，不在此清理。
"""
import shutil
from pathlib import Path

HISTORY_ROOT = Path(__file__).resolve().parents[1] / "history_files"


def purge_account_disk(user_id, session_ids):
    """物理删除该用户的磁盘数据。返回 {removed:[...], failed:[...]}（尽力而为，逐项记录）。

    - history_files/users/<uid>/            全部会话（聊天记录/上传/文件版本链/sidecars）
    - history_files/task_templates/<uid>/   任务模板库
    - task_costs.sqlite3                    该用户会话的预算(settings/sessions)与用量(tasks/calls/tools)
    """
    removed, failed = [], []
    for base in (HISTORY_ROOT / "users" / str(user_id), HISTORY_ROOT / "task_templates" / str(user_id)):
        try:
            if base.is_dir():
                shutil.rmtree(base)
                removed.append(str(base))
        except OSError as exc:
            failed.append(f"{base}: {exc}")
    if session_ids:
        try:
            from memory import task_cost_store as costs
            with costs.database() as db:
                for sid in session_ids:
                    db.execute("DELETE FROM settings WHERE scope IN (?,?)", ("session:" + sid, "template:" + sid))
                    db.execute("DELETE FROM sessions WHERE session=?", (sid,))
                    db.execute("DELETE FROM calls WHERE task IN (SELECT id FROM tasks WHERE session=?)", (sid,))
                    db.execute("DELETE FROM tools WHERE task IN (SELECT id FROM tasks WHERE session=?)", (sid,))
                    db.execute("DELETE FROM tasks WHERE session=?", (sid,))
            removed.append("task_costs:" + str(len(session_ids)) + " sessions")
        except Exception as exc:  # 数据库不可用不阻断主流程（身份已删），记录待运维清理
            failed.append(f"task_costs: {exc}")
    return {"removed": removed, "failed": failed}
