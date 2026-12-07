# 账号删除（完整注销）

账号删除是**物理删除、不可恢复**：账号本身 + 登录会话 + MFA/恢复码 + 配额/用量 + 偏好 + 会话归属 + 磁盘全部数据（聊天记录、上传文件、文件版本链、任务模板、任务预算与用量）。

**保留**：`username_history`（防冒名重用）、`audit` 审计日志（留痕，仅含用户 ID）。

## 角色层级（root / admin / operator / member）

| 角色 | 能删除 | 能改角色/停用/重置密码/配额 |
|------|--------|---------------------------|
| **root（最高管理员）** | 任何账户（含其他 admin/root；受最后管理员保护） | 任何账户 |
| **admin（普通管理员）** | 非管理员（member/operator）；不可删其他 admin/root | 非管理员；不可动其他 admin/root |
| **operator / member** | 仅自我注销 | 仅本人资料/偏好 |

- **root 唯一**：首个 `init-admin` 创建的账号即 root；不能通过创建接口再建第二个 root。
- **零迁移提升**：`security/app.py` 启动时 `promote_earliest_admin()` 把最早创建的启用 admin 提升为 root（老库自动生效）；root 被删且仍有其他管理员时，下次启动自动补齐。提升会 `auth_version+1` 并撤销该账号旧会话（需重新登录）。
- **root 登录名固定**：`usernames` 层禁止修改 root 登录用户名（显示名仍可改），前端禁用该表单。
- **权限收口**：`Principal.admin = role in {"admin","root"}`，root 自动拥有全部管理员能力；`IdentityStore._manageable` 统一拦截普通 admin 对其他管理员的删除/降级/停用/重置密码/配额修改。

## 三条入口

| 入口 | 位置 | 验证要求 |
|------|------|---------|
| **自助注销** | 账号与安全页 →「注销账号」→ 勾确认 → 提交 | 当前密码 + （已设 MFA 时）动态码或一次性恢复码 |
| **管理员删除他人** | 账号与安全页 → 用户管理 →「删除」 | 管理员近期 MFA 验证（5 分钟内）+ 层级校验 |
| **运维离线删除** | 服务器本机命令行 | OS 授权（同 reset-password），`--yes` 确认 |

所有入口都会先停止该用户运行中的任务（`stop_known_jobs`）、撤销全部登录会话，再删除数据；均受**最后一个启用管理员不可删除**保护。

### 自助注销
- 任意角色（含管理员）都可注销自己；若是唯一启用管理员，需先授予其他账号管理员角色。
- 二次确认：勾选「已知悉数据将被永久删除」+ 提交时 `confirm` 弹窗。

### 管理员删除
- 网页需先完成「近期身份验证」（MFA），连续两次 `confirm` 弹窗。

### 运维离线删除（服务器本机）
```powershell
C:\Python314\python.exe scripts/manage_accounts.py delete-user --username someuser --yes
```
- 通过 `actor="local-cli"` 通道，HTTP 路由不会命中该通道。
- 同步清理磁盘目录与 task_costs 预算/用量；失败项在返回 `failed` 列出，供手动补删。

## 磁盘清理范围（`security/account_deletion.py`）
- `history_files/users/<uid>/`：全部会话目录
- `history_files/task_templates/<uid>/`：模板库
- `task_costs.sqlite3`：`settings`/`sessions` 预算 + `tasks`/`calls`/`tools` 用量

## 安全要点
- CSRF 中间件对 DELETE 强制校验；`/admin/users/{id}` 自动要求管理员身份。
- 自助注销的密码哈希校验与 MFA/恢复码消费在同一事务，失败整体回滚，不会出现"密码错但已删部分"。
- 恢复码一次性（`consume_code`），用完即从 `recovery_codes` 删除。

## 相关文件
- `memory/identity_store.py` → `delete_user`、`change_user`、`reset_password`、`promote_earliest_admin`、`_manageable`
- `security/principal.py` → `admin` / `root` 属性
- `security/quotas.py` → root 计入管理员默认配额、配额修改层级校验
- `security/usernames.py` → root 登录名禁改
- `security/account_deletion.py` → `purge_account_disk`
- `routers/auth_router.py` → `DELETE /user/account`、`DELETE /admin/users/{identifier}`
- `security/middleware.py` → 路由登记
- `H5/account.html` / `H5/src/account.ts` / `H5/src/username_management.ts` / `H5/src/app/task_costs.ts` / `H5/css/account_theme.css`
- 测试：`test/test_account_deletion.py`、`test/test_account_role_hierarchy.py`、`H5/test_h5/account_security.test.js`
