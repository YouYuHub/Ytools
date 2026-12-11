# coding: utf-8
"""文件历史版本链（V2 文件 diff 增强）：Baseline + Version + Diff + Undo。

设计文档：docs/file_diff.md §9（本文件行为与该节契约绑定）。
存储布局（真源是磁盘，不依赖 JSONL 历史回放）：

    history_files/session_files/<session>/file_diffs/
    ├── index.json                    # key -> 展示信息索引（列表接口直接读）
    └── <key8>/                       # key = sha1(绝对路径) 前 8 位
        ├── meta.json                 # 版本链元数据（原子重写）
        └── g0/ g1/ ...               # generation：每代一份全文快照链
            ├── v000_base.txt         # 代基线（首次触碰 / keep 时的全文）
            └── v001.txt ...

核心模型（对齐 VS Code/Codex "Baseline + ChangeSet" 思路）：
- diff 是"两个版本之间计算出来的结果"，不累积增量 diff；
- Total Diff = diff(当前代基线, 当前内容)，回答"这轮任务总共改了什么"；
- 单次 Diff = diff(上一版本, 本版本)（同代内），回答"这一刀改了什么"；
- 撤销分三级：hunk_undo（单个差异块）/ rollback（单文件到任意未锁定版本
  或某轮发起时状态）/ keep（保留封版：历史代锁定，新代以保留内容为基线）。
"""
# 标准库
import hashlib
import json
import os
import re
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any

# 自定义模块
from util.timestamp_utils import now_str
from util.file_lock import cross_process_lock
from memory import file_snapshots
from memory.storage_layout import safe_session_id

HISTORY_DIFF_ROOT = Path(__file__).resolve().parents[1] / "history_files" / "session_files"
DIFF_DIRECTORY_NAME = "file_diffs"

# 全局文件历史库：跨会话的版本镜像，删除单个会话不影响。
# 复用全部读写链路（以保留字 session_id 寻址全局根），会话链保持不变：
# - record_change 双写（会话链 + 全局链，全局版本带 source_session/source_round）；
# - 删除会话前把缺失版本并入全局库（按内容 hash 去重，已双写的跳过）；
# - 编辑页 ?session_id=file_global 即全局模式（轮次下拉自动隐藏，round 全 0）。
GLOBAL_HISTORY_ID = "file_global"
GLOBAL_HISTORY_DIRNAME = "file_history"

# 逐行展示使用小预算；完整快照由 file_snapshots.MAX_BYTES 单独限制。
_FILE_HISTORY_MAX_TEXT_CHARS = 256 * 1024   # 逐行 diff/编辑视图预算；更大文本使用压缩快照
_FILE_HISTORY_MAX_VERSIONS = 512            # 自动记录上限；不自动删除可回退版本
_FILE_HISTORY_MAX_DIFF_CHARS = 20000        # 单版本 diff 文本上限，超限截断
_FILE_HISTORY_CONTEXT_LINES = 2             # hunk 上下文行数（difflib n=）
_FILE_HISTORY_MAX_FULL_ROWS = 20000         # full_view 全文渲染行数上限（超出截断）

_META_VERSION = 1

# role 白名单：hunk_keep = 编辑器"保留此处"（接受单个差异块并固化为新基线），
# source=disk_sync 的 external = "从磁盘刷新"按钮并入的外部修改
_VALID_ROLES = {"baseline", "tool", "user_edit", "hunk_undo", "rollback", "external", "hunk_keep"}

# 每会话一把进程内互斥锁：同进程 asyncio 单线程调度下防 sub_agent 并发写冲突
_LOCKS: dict[str, Any] = {}
_LOCK_DEPTH = threading.local()


@contextmanager
def _session_lock(session_id: str):
    normalized = safe_session_id(session_id)
    lock = _LOCKS.get(normalized)
    if lock is None:
        lock = _LOCKS.setdefault(normalized, __import__("threading").RLock())
    with lock:
        depths = getattr(_LOCK_DEPTH, 'depths', None)
        if depths is None:
            depths = _LOCK_DEPTH.depths = {}
        key = str(_root_dir(session_id).resolve())
        if depths.get(key):
            depths[key] += 1
            try:
                yield
            finally:
                depths[key] -= 1
        else:
            lock_path = HISTORY_DIFF_ROOT / '.file_history_locks' / (normalized + '.lock')
            with cross_process_lock(lock_path):
                depths[key] = 1
                try:
                    yield
                finally:
                    depths.pop(key,None)


def _root_dir(session_id: str) -> Path:
    if _is_global_scope_id(session_id) and not _session_registered(session_id):
        # 全局库：已登记的真实会话优先（导入保留字会被强制改名，见
        # _resolve_import_target；此处是第二道防线，防历史脏数据屏蔽全局视图）
        return _global_root_dir()
    from security.authorization import session as authorize_session
    authorize_session(session_id)
    from memory.storage_layout import files_path
    return files_path(HISTORY_DIFF_ROOT.parent, session_id) / DIFF_DIRECTORY_NAME


def _is_global_scope_id(session_id: str) -> bool:
    """是否为全局文件库保留字（与 safe_session_id 同口径比较）。"""
    return safe_session_id(session_id) == GLOBAL_HISTORY_ID


def _session_registered(session_id: str) -> bool:
    """该 ID 是否对应已登记的真实会话（全局保留字冲突时真实会话优先）。"""
    try:
        from memory.storage_layout import session_root
        return session_root(HISTORY_DIFF_ROOT.parent, session_id) is not None
    except ValueError:
        return False
    except Exception:
        # 身份/目录异常：走正常会话路径，让授权层按原语义报错
        return True


def _global_root_dir() -> Path:
    """全局文件库根目录（用户级隔离）：账号模式 users/<uid>/file_history/，
    离线/单机模式 history_files/file_history/。"""
    from memory.storage_layout import identity
    store = identity()
    if store is None:
        return HISTORY_DIFF_ROOT.parent / GLOBAL_HISTORY_DIRNAME
    from security.principal import current
    principal = current()
    user_id = principal.user_id if principal is not None else ""
    if not re.fullmatch(r"[0-9a-f]{32}", user_id or ""):
        raise PermissionError("全局文件库需要用户身份")
    return HISTORY_DIFF_ROOT.parent / "users" / user_id / GLOBAL_HISTORY_DIRNAME


def file_key(path: str) -> str:
    """文件绝对路径 → 稳定 key（sha1(normcase) 前 8 位，Windows 大小写不敏感）。"""
    normalized = os.path.normcase(os.path.normpath(str(path)))
    return hashlib.sha1(normalized.encode("utf-8", errors="replace")).hexdigest()[:8]


def _key_dir(session_id: str, key: str) -> Path:
    if not re.fullmatch(r'[a-f0-9]{8}', key):
        raise ValueError('文件历史 key 无效')
    return _root_dir(session_id) / key


def _meta_path(session_id: str, key: str) -> Path:
    return _key_dir(session_id, key) / "meta.json"


def _version_file(meta: dict[str, Any], version: dict[str, Any]) -> Path:
    root = _key_dir(meta["session_id"], meta["key"]).resolve()
    path = (root / version['file']).resolve()
    if not path.is_relative_to(root):
        raise ValueError('快照路径无效')
    return path


# ---------------- 磁盘原语：原子写 JSON / 快照文本 ----------------

def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as fp:
        json.dump(data, fp, ensure_ascii=False)
    os.replace(tmp, path)


def _read_json(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        with path.open("r", encoding="utf-8") as fp:
            return json.load(fp)
    except Exception:
        return None


def _write_snapshot(path: Path, text: str) -> int:
    return file_snapshots.write(path,text)


def _read_snapshot(path: Path) -> str:
    return file_snapshots.read(path)


def _read_version(meta, version):
    path = _version_file(meta,version)
    raw = file_snapshots.read(path,normalize_legacy=False)
    if hashlib.sha256(raw.encode('utf-8')).hexdigest()[:16] != version['hash']:
        raise ValueError('历史快照校验失败，当前文件未改动')
    return raw if version.get('newline_exact') else raw.replace('\r\n','\n').replace('\r','\n')


def _disk_state(meta, latest):
    from factory.agent_runtime.builtin_tools import _file_version
    target = Path(meta['path'])
    stamp = _file_version(target)
    if target.exists():
        with target.open('rb') as handle:
            raw = handle.read(file_snapshots.MAX_BYTES+1)
        if len(raw)>file_snapshots.MAX_BYTES:
            raise PermissionError('FILE_MODIFIED_EXTERNALLY：磁盘文件已变化，请先从磁盘刷新')
        try:
            text = raw.decode(latest.get('encoding') or 'utf-8')
        except UnicodeError as exc:
            raise PermissionError('FILE_MODIFIED_EXTERNALLY：磁盘编码已变化，已拒绝覆盖') from exc
    else:
        text = ''
    if not latest.get('newline_exact'):
        text = text.replace('\r\n','\n').replace('\r','\n')
    if hashlib.sha256(text.encode('utf-8')).hexdigest()[:16] != latest['hash']:
        raise PermissionError('FILE_MODIFIED_EXTERNALLY：磁盘文件已变化，请先从磁盘刷新')
    if 'exists' in latest and target.exists() != latest['exists']:
        raise PermissionError('FILE_MODIFIED_EXTERNALLY：文件存在状态已变化，请先从磁盘刷新')
    return stamp


def _write_target(meta, version, content, stamp):
    from factory.agent_runtime.builtin_tools import _assert_file_version
    from factory.agent_runtime.context_patch import _replace
    target = Path(meta['path'])
    _assert_file_version(target,stamp)
    if not version.get('exists',content!=''):
        target.unlink(missing_ok=True)
        return True
    if not version.get('newline_exact') and version.get('eol')=='CRLF':
        content = content.replace('\r\n','\n').replace('\r','\n').replace('\n','\r\n')
    data = content.encode(version.get('encoding') or 'utf-8')
    target.parent.mkdir(parents=True,exist_ok=True)
    _replace(target,data,target.stat().st_mode if target.exists() else 0o666,
             create=not target.exists(),expected_version=stamp)
    return False


# ---------------- diff 计算（与 V1 _build_file_diff 同语义） ----------------

def _norm_lines(text: str) -> list[str]:
    return text.replace("\r\n", "\n").replace("\r", "\n").splitlines()


def _diff_stats(old_text: str, new_text: str, display: str) -> dict[str, Any]:
    """生成 unified diff 文本与行数统计（展示用，语义同 V1）。"""
    import difflib

    if old_text == new_text:
        return {
            "diff": "", "lines_added": 0, "lines_removed": 0,
            "diff_truncated": False, "diff_skipped": "unchanged",
        }
    if max(len(old_text),len(new_text)) > _FILE_HISTORY_MAX_TEXT_CHARS:
        # Count changed lines without allocating line arrays or quadratic alignment.
        prefix = 0
        size = min(len(old_text),len(new_text))
        while prefix + 4096 <= size and old_text[prefix:prefix+4096] == new_text[prefix:prefix+4096]:
            prefix += 4096
        while prefix < size and old_text[prefix] == new_text[prefix]:
            prefix += 1
        suffix = 0
        while suffix + 4096 <= size-prefix and old_text[len(old_text)-suffix-4096:len(old_text)-suffix] == new_text[len(new_text)-suffix-4096:len(new_text)-suffix]:
            suffix += 4096
        while suffix < size-prefix and old_text[-suffix-1] == new_text[-suffix-1]:
            suffix += 1
        old_end, new_end = len(old_text)-suffix, len(new_text)-suffix
        removed = old_text.count('\n',prefix,old_end) + bool(old_end>prefix and old_text[old_end-1]!='\n')
        added = new_text.count('\n',prefix,new_end) + bool(new_end>prefix and new_text[new_end-1]!='\n')
        return dict(diff='大文件已保存完整快照；可回退到历史版本，暂不提供逐块编辑。',
                    lines_added=int(added),lines_removed=int(removed),diff_truncated=True,diff_skipped='snapshot_only')
    diff_gen = difflib.unified_diff(
        _norm_lines(old_text),
        _norm_lines(new_text),
        fromfile=f"a/{display}",
        tofile=f"b/{display}",
        n=_FILE_HISTORY_CONTEXT_LINES,
        lineterm="",
    )
    parts: list[str] = []
    added = removed = 0
    truncated = False
    diff_chars = 0  # 增量累计：禁止在循环内 sum(parts)（O(L²)，长 diff 会卡分钟级）
    for index, line in enumerate(diff_gen):
        if index < 2:
            rendered = line.rstrip("\r\n")
            parts.append(rendered)
            diff_chars += len(rendered) + 1
            continue
        if line.startswith("+"):
            added += 1
        elif line.startswith("-"):
            removed += 1
        # 计数走完全部行（截断只影响文本）：+N/-M 反映完整 diff，不再少计
        if truncated:
            continue
        rendered = line.rstrip("\r\n")
        if diff_chars + len(rendered) + 1 > _FILE_HISTORY_MAX_DIFF_CHARS:
            truncated = True
            continue
        parts.append(rendered)
        diff_chars += len(rendered) + 1
    if not parts:
        return {
            "diff": "", "lines_added": 0, "lines_removed": 0,
            "diff_truncated": False, "diff_skipped": "unchanged",
        }
    return {
        "diff": "\n".join(parts),
        "lines_added": added,
        "lines_removed": removed,
        "diff_truncated": truncated,
        "diff_skipped": "",
    }


_HUNK_HEAD_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def parse_hunks(diff_text: str) -> list[dict[str, int]]:
    """把 unified diff 解析成 hunk 头列表（old_start/old_count/new_start/new_count）。"""
    hunks: list[dict[str, int]] = []
    if not diff_text:
        return hunks
    old_start = old_count = new_start = new_count = None
    pending = False
    for line in diff_text.split("\n"):
        match = _HUNK_HEAD_RE.match(line)
        if match:
            if pending and old_start is not None:
                hunks.append({
                    "old_start": old_start, "old_count": old_count or 0,
                    "new_start": new_start or 0, "new_count": new_count or 0,
                })
            old_start = int(match.group(1))
            old_count = int(match.group(2)) if match.group(2) is not None else 1
            new_start = int(match.group(3))
            new_count = int(match.group(4)) if match.group(4) is not None else 1
            pending = True
    if pending and old_start is not None:
        hunks.append({
            "old_start": old_start, "old_count": old_count or 0,
            "new_start": new_start or 0, "new_count": new_count or 0,
        })
    return hunks


def _aligned_opcodes(baseline_text: str, current_text: str) -> list[dict[str, Any]]:
    """统一 hunk 坐标系：SequenceMatcher 对齐基线/当前全文，非 equal 段即差异块。

    这是 full_view / hunk_undo / hunk_keep 共用的唯一划分标准（unified_diff 的
    n=2 上下文会把相邻变更合并成更少的 hunk，导致两套序号错位——V2.3 修复）。
    返回：[{index, tag, old_start, old_count, new_start, new_count,
            old_lines(基线该段), new_lines(当前该段)}]，行号均为 1-based。
    """
    import difflib

    if max(len(baseline_text),len(current_text)) > _FILE_HISTORY_MAX_TEXT_CHARS:
        raise ValueError('大文件请使用完整版本回退，不支持逐块撤回或保留')
    old_lines = _norm_lines(baseline_text)
    new_lines = _norm_lines(current_text)
    hunks: list[dict[str, Any]] = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(
        a=old_lines, b=new_lines, autojunk=False
    ).get_opcodes():
        if tag == "equal":
            continue
        hunks.append({
            "index": len(hunks),
            "tag": tag,
            "old_start": i1 + 1, "old_count": i2 - i1,
            "new_start": j1 + 1, "new_count": j2 - j1,
            "old_lines": old_lines[i1:i2],
            "new_lines": new_lines[j1:j2],
        })
    return hunks


def _undo_one_hunk(baseline_text: str, current_text: str, hunk: dict[str, int]) -> str:
    """把某个 hunk 撤回：current 中该 hunk 的 +/- 区段还原为基线的旧行。"""
    baseline_lines = _norm_lines(baseline_text)
    current_lines = _norm_lines(current_text)
    old_start = max(hunk.get("old_start", 1), 1) - 1          # 1-based → 0-based
    old_count = hunk.get("old_count", 0)
    new_start = max(hunk.get("new_start", 1), 1) - 1
    new_count = hunk.get("new_count", 0)
    restored = baseline_lines[old_start:old_start + old_count]
    out = current_lines[:new_start] + restored + current_lines[new_start + new_count:]
    return "\n".join(out) + ("\n" if current_text.endswith("\n") else "")


# ---------------- meta 读写 ----------------

def _load_meta(session_id: str, key: str) -> dict[str, Any] | None:
    meta = _read_json(_meta_path(session_id, key))
    if isinstance(meta, dict):
        meta.setdefault("session_id", safe_session_id(session_id))
        return meta
    return None


def _save_meta(meta: dict[str, Any]) -> None:
    # 同步磁盘状态快照：工具链路自身写入后，外部补记扫描不再重复读盘比对
    try:
        disk_path = Path(str(meta.get("path") or ""))
        if disk_path.is_absolute():
            current = _disk_stat_of(disk_path)
            meta["disk_stat"] = current if current is not None else {"missing": True}
    except Exception:
        pass
    payload = {k: v for k, v in meta.items() if k != "session_id"}
    _atomic_write_json(_meta_path(meta["session_id"], meta["key"]), payload)
    _refresh_index(meta)


def _index_path(meta: dict[str, Any]) -> Path:
    return _root_dir(meta["session_id"]) / "index.json"


def _refresh_index(meta: dict[str, Any]) -> None:
    index = _read_json(_index_path(meta)) or {}
    total = meta.get("total") or {}
    index[meta["key"]] = {
        "key": meta["key"],
        "path": meta["path"],
        "display_path": meta["display_path"],
        "kept": bool(meta.get("kept")),
        "versions": len(meta.get("versions") or []),
        "added": total.get("lines_added", 0),
        "removed": total.get("lines_removed", 0),
        "changed": bool(total.get("changed")),
        "updated_at": (meta.get("versions") or [{}])[-1].get("at", ""),
        "last_role": (meta.get("versions") or [{}])[-1].get("role", ""),
    }
    _atomic_write_json(_index_path(meta), index)
    _refresh_rounds(meta)


_ROUNDS_FILENAME = "rounds.json"
# 索引口径版本：v2=净变化口径（剔除"本轮新建又删除"的临时文件）。
# 老索引无此字段/版本不符 → 读取判失效，首次读写时全量重建一次。
_ROUNDS_INDEX_VERSION = 2


def _rounds_path(session_id: str) -> Path:
    return _root_dir(session_id) / _ROUNDS_FILENAME


def _file_round_touches(meta: dict[str, Any]) -> dict[str, int]:
    """单文件每轮触碰次数（净变化口径，与 round_diff 保留条目一致）。

    只统计 role 非 baseline 且 round>=1 的版本；但剔除"本轮新建又删除"的
    临时文件（transient：轮初轮末都不存在，净效果为零，不该算变更）。改回型
    （unchanged：本轮前已存在、改完改回）仍计入，与 round_diff 保留 unchanged
    条目的口径一致——保证"加载前头部数字 == 加载后文件数"。
    """
    versions = meta.get("versions") or []
    by_round: dict[int, list[dict[str, Any]]] = {}
    for item in versions:
        if item.get("role") == "baseline":
            continue
        round_no = _round_of(item)
        if round_no < 1:
            continue
        by_round.setdefault(round_no, []).append(item)
    touches: dict[str, int] = {}
    for round_no, in_round in by_round.items():
        before = [v for v in versions if _round_of(v) < round_no or v.get("v") == 0]
        start_v = before[-1] if before else None
        if _round_net_effect(start_v, in_round[-1]) == "transient":
            continue
        touches[str(round_no)] = len(in_round)
    return touches


def _rebuild_rounds(session_id: str) -> dict[str, Any]:
    """全量重建轮次索引并落盘（调用方须持有会话锁）。

    老会话首次读写时转换一次；根目录不存在（无文件历史）时只返回内存
    空索引，不建空目录（与 list_files 重建守卫同口径）。
    """
    by_key: dict[str, dict[str, int]] = {}
    for key, meta in _iter_metas(session_id):
        touches = _file_round_touches(meta)
        if touches:
            by_key[key] = touches
    data = {"complete": True, "version": _ROUNDS_INDEX_VERSION, "by_key": by_key}
    if _root_dir(session_id).exists():
        _atomic_write_json(_rounds_path(session_id), data)
    return data


def _refresh_rounds(meta: dict[str, Any]) -> None:
    """增量维护轮次索引（随 _save_meta 调用；缺失/不完整时全量重建）。"""
    sid = meta["session_id"]
    try:
        data = _read_json(_rounds_path(sid))
    except OSError:
        data = None
    if not isinstance(data, dict) or not data.get("complete") or data.get("version") != _ROUNDS_INDEX_VERSION:
        _rebuild_rounds(sid)  # meta 刚落盘，重建已包含本文件；口径升级的旧索引同样重建
        return
    by_key = data.get("by_key")
    if not isinstance(by_key, dict):
        by_key = data["by_key"] = {}
    touches = _file_round_touches(meta)
    if touches:
        by_key[meta["key"]] = touches
    else:
        by_key.pop(meta["key"], None)
    _atomic_write_json(_rounds_path(sid), data)


def _purge_rounds_key(session_id: str, key: str) -> None:
    """从轮次索引移除单个文件（删除/清理留档时调用，与 index.json 同步）。"""
    try:
        data = _read_json(_rounds_path(session_id))
    except OSError:
        return
    if not isinstance(data, dict):
        return
    by_key = data.get("by_key")
    if isinstance(by_key, dict) and key in by_key:
        by_key.pop(key)
        _atomic_write_json(_rounds_path(session_id), data)


def _rounds_index(session_id: str) -> dict[str, Any] | None:
    """读轮次索引 by_key；缺失/不完整/损坏/口径过期返回 None（调用方回退全量扫描）。"""
    try:
        data = _read_json(_rounds_path(session_id))
    except OSError:
        return None
    if not isinstance(data, dict) or not data.get("complete"):
        return None
    if data.get("version") != _ROUNDS_INDEX_VERSION:
        return None  # 旧口径（含"本轮新建又删除"临时文件）→ 触发重建
    by_key = data.get("by_key")
    return by_key if isinstance(by_key, dict) else None


# 轮次 diff 结果缓存（单 worker 进程内有效）：key=(会话根目录, 轮次)。
# 命中条件 = 本轮触碰数一致 + 触碰文件 meta 最大 mtime 一致。mtime 是跨进程
# 真相：任何写入（版本追加/删除/导入覆盖/手动改盘）都会刷新对应 meta 的
# mtime；纯 disk_stat 触碰虽刷新 mtime 但不改变版本内容，至多误失配重算
# （安全方向）。key 含根目录：不同数据目录永不串扰（含单测 tmp 隔离）。
_ROUND_DIFF_CACHE_MAX = 30
_round_diff_cache: dict[tuple[str, int], dict[str, Any]] = {}
_round_diff_cache_lock = __import__("threading").Lock()


def _round_versions_fingerprint(metas: list[dict[str, Any]], wanted: int) -> int:
    """本轮相关版本的内容指纹（跨进程真相，用于缓存命中判定）。

    只取每文件 轮初版本 + 本轮末版本 的 (key, hash, exists)——这三元组唯一
    决定该文件本轮净 diff 结果。disk_stat 触碰/外部补记扫描只刷新 meta 的
    mtime 而不改变版本内容，不会导致误失效；任何真实写入（版本追加改变末版本
    哈希）、导入覆盖、删链（meta 消失）都会改变指纹 → 必失配重算（安全方向）。
    """
    parts: list[str] = []
    for meta in metas:
        start_v, in_round = _round_span(meta.get("versions") or [], wanted)
        end_v = in_round[-1] if in_round else None
        for item in (start_v, end_v):
            if item is None:
                parts.append("-")
            else:
                parts.append(f"{meta.get('key')}:{item.get('v')}:{item.get('hash')}:{_version_exists(item)}")
    return hash("|".join(parts))


def _round_diff_cached(root: Path, wanted: int, changes: int, fingerprint: int) -> dict[str, Any] | None:
    with _round_diff_cache_lock:
        entry = _round_diff_cache.get((str(root), wanted))
        if entry is not None and entry.get("changes") == changes and entry.get("fingerprint") == fingerprint:
            return entry.get("result")
        return None


def _round_diff_store(root: Path, wanted: int, changes: int, fingerprint: int, result: dict[str, Any]) -> None:
    with _round_diff_cache_lock:
        _round_diff_cache.pop((str(root), wanted), None)
        while len(_round_diff_cache) >= _ROUND_DIFF_CACHE_MAX:
            _round_diff_cache.pop(next(iter(_round_diff_cache)))
        _round_diff_cache[(str(root), wanted)] = {"changes": changes, "fingerprint": fingerprint, "result": result}


def list_files(session_id: str, hide_clean: bool = False) -> list[dict[str, Any]]:
    """主页面文件变更列表：读 index.json（缺失时扫描各 meta 兜底重建）。

    hide_clean=True 时隐藏已无未决内容/存在状态变更的文件，
    前端统计面板只展示仍有未决变更的文件；其版本链留档仍在，可经删除接口清理。
    """
    from security.authorization import is_session_registered
    if is_session_registered(session_id) is False:
        # 未登记=无数据（存储路径本就拒绝未登记 ID）：读宽限返回空列表，
        # 与中间件 UNREGISTERED_READ_OK 直通配套，不抛 404。
        return []
    with _session_lock(session_id):
        root = _root_dir(session_id)
        index = _read_json(root / "index.json")
        if index is None:
            index = {}
            if root.exists():
                for child in sorted(root.iterdir()):
                    meta = _read_json(child / "meta.json")
                    if isinstance(meta, dict):
                        meta["session_id"] = safe_session_id(session_id)
                        meta["key"] = child.name
                        _refresh_index(meta)
            index = _read_json(root / "index.json") or {}
        entries = sorted(index.values(), key=lambda item: item.get("updated_at", ""), reverse=True)
        if hide_clean:
            entries = [
                item for item in entries
                if item.get("changed") or int(item.get("added", 0)) != 0 or int(item.get("removed", 0)) != 0
            ]
        return entries


# ---------------- 版本追加（核心原语） ----------------

def _append_version(
    meta: dict[str, Any],
    content_text: str,
    *,
    role: str,
    tool: str | None,
    round_number: int,
    encoding: str,
    eol: str,
    prev_text: str | None,
    force: bool = False,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """追加一个版本快照。返回新版本条目；内容与最新版本重复且非 force 时返回 None。"""
    versions = meta.setdefault("versions", [])
    latest = versions[-1] if versions else None
    content_hash = hashlib.sha256(
        content_text.encode("utf-8", errors="replace")
    ).hexdigest()[:16]
    if latest is not None and not force and latest.get("hash") == content_hash:
        return None

    gen = (meta.get("gens") or [{"gen": 0}])[-1]["gen"]
    # gen 内首个版本即代基线；跨代基线（keep）也以 baseline 角色记录
    if not versions or gen != versions[-1]["gen"]:
        role = "baseline"
        prev_text = None
    v_number = (latest["v"] + 1) if latest else 0
    file_name = f"g{gen}/v{v_number:03d}.txt"
    if role == "baseline":
        file_name = f"g{gen}/v{v_number:03d}_base.txt"
    compressed = len(content_text)>_FILE_HISTORY_MAX_TEXT_CHARS or '\r' in content_text
    if compressed:
        file_name += '.gz'
    reusable = next((item for item in reversed(versions) if item.get('hash') == content_hash),None)
    if reusable is not None:
        file_name = reusable['file']

    if prev_text is None:
        diff_info = {
            "diff": "", "lines_added": 0, "lines_removed": 0,
            "diff_truncated": False, "diff_skipped": "" if role == "baseline" else "unchanged",
        }
    else:
        diff_info = _diff_stats(prev_text, content_text, meta["display_path"])

    version: dict[str, Any] = {
        "v": v_number,
        "gen": gen,
        "file": file_name,
        "hash": content_hash,
        "bytes": len(content_text.encode("utf-8", errors="replace")),
        "at": now_str(),
        "round": int(round_number),
        "role": role,
        "tool": tool,
        "eol": eol,
        "encoding": encoding,
        "newline_exact": role not in {'hunk_undo','hunk_keep'},
        "exists": latest.get('exists', content_text != '') if role == 'baseline' and latest else content_text != '',
        "compression": 'gzip' if file_name.endswith('.gz') else 'none',
        "added": diff_info["lines_added"],
        "removed": diff_info["lines_removed"],
        "diff": diff_info["diff"],
        "diff_truncated": diff_info["diff_truncated"],
        "diff_skipped": diff_info["diff_skipped"],
        "prev_v": latest["v"] if latest and latest["gen"] == gen else None,
        "undone_hunks": [],
    }
    if extra:
        version.update(extra)
    if reusable is None:
        version['stored_bytes'] = _write_snapshot(_key_dir(meta["session_id"], meta["key"]) / file_name, content_text)
    else:
        _read_version(meta,reusable)
        version['newline_exact'] = reusable.get('newline_exact',False)
        version['stored_bytes'] = reusable.get('stored_bytes',0)
    versions.append(version)
    meta["encoding"] = encoding
    meta["eol"] = eol
    return version


def _recompute_total(meta: dict[str, Any]) -> None:
    """Total Diff 缓存：diff(当前代基线, 最新版本)，随每次追加重算。"""
    versions = meta.get("versions") or []
    total = {"lines_added": 0, "lines_removed": 0, "diff": "",
             "diff_truncated": False, "diff_skipped": "unchanged"}
    if versions:
        current_gen = versions[-1]["gen"]
        baseline = next(
            (item for item in versions if item["gen"] == current_gen),
            None,
        )
        if baseline is not None:
            baseline_text = _read_version(meta, baseline)
            latest_text = _read_version(meta, versions[-1])
            total = _diff_stats(baseline_text, latest_text, meta["display_path"])
            latest = versions[-1]
            total['changed'] = (baseline.get('hash') != latest.get('hash') or
                baseline.get('exists', bool(baseline_text)) != latest.get('exists', bool(latest_text)))
    meta["total"] = total


def _source_extra(source_session: str | None, source_round: int | None) -> dict[str, Any]:
    """全局镜像版本的来源标注（会话链传 None，不写多余字段）。"""
    if not source_session:
        return {}
    return {"source_session": source_session, "source_round": int(source_round or 0)}


def _record_change_to_scope(
    scope_id: str,
    *,
    path: str,
    display_path: str,
    old_text: str | None,
    new_text: str | None,
    tool: str | None = None,
    round_number: int = 0,
    encoding: str = "utf-8",
    eol: str = "LF",
    old_exists: bool | None = None,
    new_exists: bool | None = None,
    old_encoding: str | None = None,
    source_session: str | None = None,
    source_round: int | None = None,
) -> dict[str, Any]:
    """一次文件写入入链（作用域内核：会话链与全局镜像共用）。

    - 首次触碰：建代（gen0），基线 = 写前磁盘内容（新建文件为空串）；
    - 内容与最新版本相同 → 幂等跳过（返回 skipped）；
    - 写前内容与最新版本不符 → 先补记 role=external（外部改动探测）；
    - 任一端全文超过上限 → 不入链（返回 truncated，不破坏既有链）。
    全局库（scope_id 为保留字）不设 512 版本上限：快照按内容去重、
    列表读索引，开销可控；配额仍 enforce。
    """
    with _session_lock(scope_id):
        key = file_key(path)
        key_dir = _key_dir(scope_id, key)
        meta = _load_meta(scope_id, key)
        result: dict[str, Any] = {"key": key, "path": path, "recorded": False}
        src_extra = _source_extra(source_session, source_round)

        if old_text is None or new_text is None or max(len(old_text.encode('utf-8')),len(new_text.encode('utf-8'))) > file_snapshots.MAX_BYTES:
            result["skipped"] = "file_too_large"
            return result
        if old_text == new_text and (old_exists is None or new_exists is None or old_exists == new_exists):
            result["skipped"] = "unchanged"
            return result
        existing = (meta or {}).get('versions', [])
        previous = existing[-1] if existing else None
        old_hash = hashlib.sha256(old_text.encode('utf-8')).hexdigest()[:16]
        external_changed = bool(previous and (previous.get('hash') != old_hash or
            (old_exists is not None and previous.get('exists', bool(old_text)) != old_exists)))
        required_versions = 1 + (1 if previous is None or external_changed else 0)
        if not _is_global_scope_id(scope_id) and len(existing) + required_versions > _FILE_HISTORY_MAX_VERSIONS:
            result['skipped'] = 'history_version_limit'
            return result
        known = {item.get('hash') for item in (meta or {}).get('versions',[])}
        additional = 0
        for text in dict.fromkeys((old_text,new_text)):
            digest = hashlib.sha256(text.encode('utf-8')).hexdigest()[:16]
            if digest not in known:
                additional += len(file_snapshots.encode(text,len(text)>_FILE_HISTORY_MAX_TEXT_CHARS or '\r' in text))
        try:
            file_snapshots.check_quota(_root_dir(scope_id),additional)
        except ValueError:
            result['skipped'] = 'history_quota_exceeded'
            return result

        if meta is None:
            meta = {
                "version": _META_VERSION,
                "key": key,
                "session_id": safe_session_id(scope_id),
                "path": path,
                "display_path": display_path,
                "kept": False,
                "gens": [{
                    "gen": 0, "at": now_str(), "round": int(round_number),
                    "reason": "task_start", "locked": False,
                }],
                "versions": [],
            }

        latest = (meta.get("versions") or [None])[-1]
        prev_text = old_text
        # 外部改动探测：工具读到的旧内容 ≠ 链上最新版本（用户在两次编辑之间手改）
        if external_changed:
            # 补记 external 版本：diff(最新版本 → 外部状态) 展示"用户改了什么"
            external = _append_version(
                meta, old_text, role="external", tool=None,
                round_number=int(round_number),
                encoding=old_encoding or encoding, eol=eol,
                prev_text=_read_version(meta, latest),
                force=True,
                extra={'exists':old_exists if old_exists is not None else bool(old_text), **src_extra},
            )
            if external is not None:
                result["external_snapshot"] = external["v"]

        if latest is None:
            # 代基线：记录写前状态（文件已存在才有意义；新建文件记空串基线）
            _append_version(
                meta, old_text, role="baseline", tool=None,
                round_number=int(round_number), encoding=old_encoding or encoding, eol=eol,
                prev_text=None, force=True,
                extra={'exists':old_exists if old_exists is not None else bool(old_text), **src_extra},
            )
        else:
            prev_text = old_text

        version = _append_version(
            meta, new_text, role="tool", tool=tool,
            round_number=int(round_number), encoding=encoding, eol=eol,
            prev_text=prev_text,
            force=old_exists is not None and new_exists is not None and old_exists != new_exists,
            extra={'exists':new_exists if new_exists is not None else bool(new_text), **src_extra},
        )
        if version is None:
            result["skipped"] = "unchanged"
            _save_meta(meta)
            return result
        _recompute_total(meta)
        result["recorded"] = True
        result["version"] = version
        result["total"] = meta.get("total")
        _save_meta(meta)
        return result


def record_change(
    session_id: str,
    *,
    path: str,
    display_path: str,
    old_text: str | None,
    new_text: str | None,
    tool: str | None = None,
    round_number: int = 0,
    encoding: str = "utf-8",
    eol: str = "LF",
    old_exists: bool | None = None,
    new_exists: bool | None = None,
    old_encoding: str | None = None,
) -> dict[str, Any]:
    """一次文件写入入链（chat_factory / sub_agent 消费点调用，签名保持不变）。

    会话链写入成功后，同步镜像到全局文件库（删除会话不影响编辑页）：
    全局版本 round 记 0，真实来源记 source_session/source_round。
    镜像失败只告警（配额/磁盘等），绝不影响会话链主写与模型工具调用。
    """
    kwargs: dict[str, Any] = dict(
        path=path, display_path=display_path, old_text=old_text, new_text=new_text,
        tool=tool, round_number=int(round_number), encoding=encoding, eol=eol,
        old_exists=old_exists, new_exists=new_exists, old_encoding=old_encoding,
    )
    result = _record_change_to_scope(session_id, **kwargs)
    if result.get("recorded") and not _is_global_scope_id(session_id):
        try:
            _record_change_to_scope(
                GLOBAL_HISTORY_ID, **{**kwargs, "round_number": 0},
                source_session=safe_session_id(session_id),
                source_round=int(round_number),
            )
        except Exception as exc:
            import logging
            logging.getLogger(__name__).warning("全局文件库镜像失败（不影响会话链）: %s", exc)
    return result


def migrate_session_to_global(session_id: str) -> dict[str, Any]:
    """删除会话前把该会话版本链并入全局库（按内容 hash 去重，已双写的跳过）。

    - 逐文件按会话版本顺序追加缺失版本，保留原时间戳/来源会话/轮次/角色；
    - 代边界展平（统一并入全局当前代，会话侧的 keep 锁定不迁移）；
    - 单文件失败只记入 errors，不阻断其他文件；调用方不得因此阻塞删除。
    返回 {migrated_files, migrated_versions, skipped_dup, skipped_quota, errors}。
    """
    summary: dict[str, Any] = {"migrated_files": 0, "migrated_versions": 0,
                               "skipped_dup": 0, "skipped_quota": 0, "errors": []}
    if _is_global_scope_id(session_id):
        return summary
    try:
        keys = [item["key"] for item in list_files(session_id, hide_clean=False)]
    except Exception as exc:
        summary["errors"].append(f"读取会话版本列表失败: {exc}")
        return summary
    for key in keys:
        try:
            migrated, dup, quota = _migrate_key_to_global(session_id, key)
        except Exception as exc:
            summary["errors"].append(f"{key}: {exc}")
            continue
        summary["migrated_versions"] += migrated
        summary["skipped_dup"] += dup
        summary["skipped_quota"] += quota
        if migrated:
            summary["migrated_files"] += 1
    return summary


def _migrate_key_to_global(session_id: str, key: str) -> tuple[int, int, int]:
    """迁移单个文件的缺失版本。返回 (migrated, skipped_dup, skipped_quota)。"""
    with _session_lock(session_id):
        src_meta = _load_meta(session_id, key)
        if src_meta is None:
            return (0, 0, 0)
        payloads = []
        for item in src_meta.get("versions") or []:
            try:
                text = _read_version(src_meta, item)
            except (ValueError, OSError):
                continue  # 快照损坏/缺失：跳过该版本
            payloads.append((item, text))
        path = src_meta.get("path", "")
        display_path = src_meta.get("display_path", path)
        encoding = src_meta.get("encoding", "utf-8")
        eol = src_meta.get("eol", "LF")
    if not payloads:
        return (0, 0, 0)
    migrated = skipped_dup = skipped_quota = 0
    with _session_lock(GLOBAL_HISTORY_ID):
        meta = _load_meta(GLOBAL_HISTORY_ID, key)
        if meta is None:
            meta = {
                "version": _META_VERSION,
                "key": key,
                "session_id": GLOBAL_HISTORY_ID,
                "path": path,
                "display_path": display_path,
                "kept": False,
                "gens": [{"gen": 0, "at": now_str(), "round": 0,
                          "reason": "global_mirror", "locked": False}],
                "versions": [],
            }
        known = {item.get("hash") for item in meta.get("versions", [])}
        for item, text in payloads:
            digest = hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:16]
            if digest in known:
                skipped_dup += 1
                continue
            try:
                additional = len(file_snapshots.encode(
                    text, len(text) > _FILE_HISTORY_MAX_TEXT_CHARS or "\r" in text))
                file_snapshots.check_quota(_root_dir(GLOBAL_HISTORY_ID), additional)
            except ValueError:
                skipped_quota += 1
                continue
            prev = (meta.get("versions") or [None])[-1]
            prev_text = _read_version(meta, prev) if prev is not None else None
            version = _append_version(
                meta, text, role=item.get("role") or "tool", tool=item.get("tool"),
                round_number=0, encoding=item.get("encoding") or encoding,
                eol=item.get("eol") or eol, prev_text=prev_text, force=True,
                extra={
                    "exists": item.get("exists", text != ""),
                    "source_session": safe_session_id(session_id),
                    "source_round": int(item.get("round") or 0),
                    "at": item.get("at") or now_str(),
                },
            )
            if version is None:
                skipped_dup += 1
                continue
            known.add(digest)
            migrated += 1
        if migrated:
            _recompute_total(meta)
            _save_meta(meta)
    return (migrated, skipped_dup, skipped_quota)


# ---------------- 读接口 ----------------

def read_content(session_id: str, key: str, v: int | None = None, offset=0, limit=256*1024) -> dict[str, Any]:
    with _session_lock(session_id):
        meta = _load_meta(session_id, key)
        if meta is None:
            raise KeyError("文件历史不存在")
        versions = meta.get("versions") or []
        if not versions:
            raise KeyError("无版本记录")
        if v is None:
            version = versions[-1]
        else:
            version = next((item for item in versions if item["v"] == v), None)
            if version is None:
                raise KeyError("版本不存在")
        content = _read_snapshot(_version_file(meta,version))
        if type(offset) is not int or type(limit) is not int or offset<0 or not 1<=limit<=1024*1024:
            raise ValueError('offset/limit 无效')
        return {
            "key": key,
            "path": meta["path"],
            "display_path": meta["display_path"],
            "v": version["v"],
            "gen": version["gen"],
            "hash": version["hash"],
            "role": version["role"],
            "tool": version["tool"],
            "round": version["round"],
            "at": version["at"],
            "source_session": version.get("source_session"),
            "source_round": version.get("source_round"),
            "encoding": version.get("encoding", "utf-8"),
            "eol": version.get("eol", "LF"),
            "kept": bool(meta.get("kept")),
            "content": content[offset:offset+limit],
            "total_chars": len(content), "next_offset": min(len(content),offset+limit),
            "has_more": offset+limit<len(content), "snapshot_only": len(content)>_FILE_HISTORY_MAX_TEXT_CHARS,
        }


def total_diff(session_id: str, key: str) -> dict[str, Any]:
    """Total Diff：diff(当前代基线, 当前内容)；读 meta 缓存，缺失时重算。"""
    with _session_lock(session_id):
        meta = _load_meta(session_id, key)
        if meta is None:
            raise KeyError("文件历史不存在")
        versions = meta.get("versions") or []
        if not versions:
            raise KeyError("无版本记录")
        total = meta.get("total")
        if not isinstance(total, dict):
            _recompute_total(meta)
            total = meta.get("total")
        baseline = next(
            (item for item in versions if item["gen"] == versions[-1]["gen"]),
            None,
        )
        return {
            "key": key,
            "display_path": meta["display_path"],
            "baseline_v": baseline["v"] if baseline else None,
            "current_v": versions[-1]["v"],
            "kept": bool(meta.get("kept")),
            **{k: total.get(k) for k in (
                "diff", "lines_added", "lines_removed",
                "diff_truncated", "diff_skipped")},
        }


def full_view(
    session_id: str,
    key: str,
    max_rows: int | None = None,
) -> dict[str, Any]:
    """全文视图（VS Code 式 inline diff）：基线全文 + 差异区块标记，一次接口给全。

    - rows：全文行序列（按 SequenceMatcher 对齐顺序），t=ctx 基线未变行 /
      del 基线被删行 / add 当前新增行；o/n 为旧/新文件 1-based 行号，
      h 为所属差异块序号；
    - hunks：差异块坐标（old_start/old_count/new_start/new_count，兼容
      parse_hunks 输出语义 + index 字段），供 hunk_undo / hunk_keep 使用；
    - max_rows：渲染行数上限（默认 20000），超出 truncated=True（前端回退
      紧凑 diff 模式）。
    """
    import difflib

    with _session_lock(session_id):
        meta = _load_meta(session_id, key)
        if meta is None:
            raise KeyError("文件历史不存在")
        versions = meta.get("versions") or []
        if not versions:
            raise KeyError("无版本记录")
        current_gen = versions[-1]["gen"]
        baseline = next((item for item in versions if item["gen"] == current_gen), None)
        latest_text = _read_version(meta, versions[-1])
        baseline_text = (
            _read_version(meta, baseline) if baseline is not None else ""
        )

        cap = int(max_rows) if max_rows else _FILE_HISTORY_MAX_FULL_ROWS
        if max(len(baseline_text),len(latest_text)) > _FILE_HISTORY_MAX_TEXT_CHARS:
            return dict(key=key,path=meta['path'],display_path=meta['display_path'],
                        baseline_v=baseline['v'] if baseline else None,current_v=versions[-1]['v'],
                        current_hash=versions[-1]['hash'],current_ends_with_nl=latest_text.endswith('\n'),
                        kept=bool(meta.get('kept')),rows=[],hunks=[],rows_total=0,truncated=True,
                        max_rows=cap,snapshot_only=True,**(meta.get('total') or {}))
        old_lines = _norm_lines(baseline_text)
        new_lines = _norm_lines(latest_text)
        rows: list[dict[str, Any]] = []
        hunks: list[dict[str, Any]] = []
        truncated = False
        matcher = difflib.SequenceMatcher(a=old_lines, b=new_lines, autojunk=False)
        for tag, i1, i2, j1, j2 in matcher.get_opcodes():
            if truncated:
                break
            if tag == "equal":
                for k in range(i1, i2):
                    if len(rows) >= cap:
                        truncated = True
                        break
                    rows.append({
                        "t": "ctx",
                        "o": k + 1,
                        "n": (k - i1) + j1 + 1,
                        "s": old_lines[k],
                    })
                continue
            hunk_index = len(hunks)
            if len(rows) >= cap:
                truncated = True
                break
            hunks.append({
                "index": hunk_index,
                "old_start": i1 + 1, "old_count": i2 - i1,
                "new_start": j1 + 1, "new_count": j2 - j1,
            })
            for k in range(i1, i2):
                if len(rows) >= cap:
                    truncated = True
                    break
                rows.append({"t": "del", "o": k + 1, "s": old_lines[k], "h": hunk_index})
            for k in range(j1, j2):
                if len(rows) >= cap:
                    truncated = True
                    break
                rows.append({"t": "add", "n": k + 1, "s": new_lines[k], "h": hunk_index})

        total = meta.get("total")
        if not isinstance(total, dict):
            _recompute_total(meta)
            total = meta.get("total")
        return {
            "key": key,
            "path": meta["path"],
            "display_path": meta["display_path"],
            "baseline_v": baseline["v"] if baseline else None,
            "current_v": versions[-1]["v"],
            "current_hash": versions[-1]["hash"],
            "current_ends_with_nl": latest_text.endswith("\n"),
            "kept": bool(meta.get("kept")),
            "rows": rows,
            "hunks": hunks,
            "rows_total": len(old_lines) if not old_lines else max(len(old_lines), len(new_lines)),
            "truncated": truncated,
            "max_rows": cap,
            **{k: (total or {}).get(k) for k in (
                "diff", "lines_added", "lines_removed",
                "diff_truncated", "diff_skipped")},
        }


def single_diff(session_id: str, key: str, v: int) -> dict[str, Any]:
    """单次修改 Diff：版本 v 相对同代上一版本（记录时算好落盘的 diff）。"""
    with _session_lock(session_id):
        meta = _load_meta(session_id, key)
        if meta is None:
            raise KeyError("文件历史不存在")
        versions = meta.get("versions") or []
        version = next((item for item in versions if item["v"] == v), None)
        if version is None:
            raise KeyError("版本不存在")
        return {
            "key": key,
            "display_path": meta["display_path"],
            "v": version["v"],
            "prev_v": version.get("prev_v"),
            "gen": version["gen"],
            "role": version["role"],
            "tool": version["tool"],
            "round": version["round"],
            "at": version["at"],
            "diff": version.get("diff", ""),
            "lines_added": version.get("added", 0),
            "lines_removed": version.get("removed", 0),
            "diff_truncated": version.get("diff_truncated", False),
            "diff_skipped": version.get("diff_skipped", ""),
        }


def versions_of(session_id: str, key: str) -> list[dict[str, Any]]:
    """版本时间线（编辑器侧栏/回退目标选择用，不含正文）。"""
    with _session_lock(session_id):
        meta = _load_meta(session_id, key)
        if meta is None:
            raise KeyError("文件历史不存在")
        return [
            {
                "v": item["v"], "gen": item["gen"], "role": item["role"],
                "tool": item.get("tool"), "round": item.get("round"),
                "at": item.get("at"), "hash": item.get("hash"),
                "added": item.get("added", 0), "removed": item.get("removed", 0),
                "source_session": item.get("source_session"),
                "source_round": item.get("source_round"),
                "kept": bool(meta.get("kept")) and item["gen"] != (meta.get("gens") or [{}])[-1].get("gen"),
            }
            for item in meta.get("versions") or []
        ]


def _round_of(version: dict[str, Any]) -> int:
    """版本号 round 字段的安全解析（缺失/非法按 0 处理）。"""
    try:
        return int(version.get("round") or 0)
    except (TypeError, ValueError):
        return 0


def _round_span(versions: list[dict[str, Any]], wanted: int) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """单遍定位本轮起止版本：返回 (轮初版本, 本轮非基线版本列表)。

    与旧“两次列表推导”语义等价（versions 按 v 递增，取最后一个即 before[-1]）：
    - v0 恒为 gen0 基线（首触前快照）：其 round 记的是首触轮次，但它是首触轮的
      正确起点，故恒纳入起点候选（只在无其他候选时被选中，不影响后续轮次）。
    """
    start_v: dict[str, Any] | None = None
    in_round: list[dict[str, Any]] = []
    for item in versions:
        r = _round_of(item)
        if r == wanted and item.get("role") != "baseline":
            in_round.append(item)
        elif r < wanted or item.get("v") == 0:
            start_v = item
    return start_v, in_round


_EMPTY_HASH = hashlib.sha256(b"").hexdigest()[:16]


def _version_exists(version: dict[str, Any] | None) -> bool:
    """版本对应的文件是否存在：优先显式 exists 标记，否则按内容哈希判空。"""
    if version is None:
        return False
    if "exists" in version:
        return bool(version.get("exists"))
    return version.get("hash") != _EMPTY_HASH


def _round_net_effect(start_v: dict[str, Any] | None, end_v: dict[str, Any]) -> str:
    """本轮净效果（仅看轮初/轮末版本，不读快照）：

    - transient：本轮前不存在、本轮后也不存在（新建又删除的临时文件）→ 汇总剔除；
    - unchanged：本轮前已存在、改完又改回（内容哈希与存在状态都与轮初一致）→ 保留条目标 unchanged；
    - changed：其余（净新增/净删除/内容有变化）→ 需读快照算 diff。
    """
    old_exists = _version_exists(start_v)
    new_exists = _version_exists(end_v)
    if not old_exists and not new_exists:
        return "transient"
    if (start_v is not None and old_exists and new_exists
            and start_v.get("hash") == end_v.get("hash")):
        return "unchanged"
    return "changed"


def _iter_metas(session_id: str):
    """逐个产出 (key, meta)；读不到/损坏的链跳过（只读接口的防御）。"""
    root = _root_dir(session_id)
    if not root.exists():
        return
    for child in sorted(root.iterdir()):
        if not child.is_dir() or not re.fullmatch(r'[a-f0-9]{8}', child.name):
            continue
        meta = _read_json(child / "meta.json")
        if not isinstance(meta, dict):
            continue
        meta.setdefault("session_id", safe_session_id(session_id))
        meta.setdefault("key", child.name)
        yield child.name, meta


def _disk_stat_of(path: Path) -> dict[str, Any] | None:
    """磁盘文件状态快照（mtime_ns/size）；缺失/不可读返回 None。"""
    try:
        stat = path.stat()
    except OSError:
        return None
    if not path.is_file():
        return None
    return {"mtime_ns": stat.st_mtime_ns, "size": stat.st_size}


def _round_windows(session_id: str) -> tuple[list[tuple[int, float, float | None]], int] | None:
    """会话轮次时间窗：([(轮次号, started_at, ended_at|None)], 已落盘轮数）。

    轮次号 = chat_round 条目序位（与 get_current_round_number 同口径）；
    started_at 解析失败的条目跳过；ended_at 缺失/非法记 None（视为
    右端未知，归因时保守按“仍可能覆盖”处理）；文件不可读返回 None。
    """
    import datetime as _dt

    try:
        from memory.storage_layout import files_path, safe_session_id as _safe

        session_dir = Path(files_path(HISTORY_DIFF_ROOT.parent, session_id)).parent
        chat_file = session_dir / f"{_safe(session_id)}_chat.jsonl"
        if not chat_file.is_file():
            return None
        rounds: list[tuple[int, float, float | None]] = []
        with chat_file.open("r", encoding="utf-8", errors="ignore") as fp:
            for line in fp:
                line = line.strip()
                if not line.startswith("{"):
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(entry, dict) or entry.get("event") != "chat_round":
                    continue
                number = len(rounds) + 1
                started = entry.get("started_at")
                if isinstance(started, str) and started:
                    try:
                        stamp = _dt.datetime.strptime(started.strip(), "%Y-%m-%d %H:%M:%S").timestamp()
                    except ValueError:
                        try:
                            stamp = _dt.datetime.fromisoformat(started.strip()).timestamp()
                        except ValueError:
                            continue
                    ended = entry.get("ended_at")
                    end_stamp: float | None = None
                    if isinstance(ended, str) and ended.strip():
                        try:
                            end_stamp = _dt.datetime.strptime(ended.strip(), "%Y-%m-%d %H:%M:%S").timestamp()
                        except ValueError:
                            try:
                                end_stamp = _dt.datetime.fromisoformat(ended.strip()).timestamp()
                            except ValueError:
                                end_stamp = None
                    rounds.append((number, stamp, end_stamp))
                else:
                    rounds.append((number, float("-inf"), None))
    except Exception:
        return None
    return rounds, len(rounds)


def _attribute_round_by_mtime(windows: list[tuple[int, float, float | None]], mtime_ns: int | None) -> int | None:
    """按文件 mtime 归因轮次：mtime 落在哪个已落盘轮次的 [开始, 结束] 区间即归哪轮。

    结束未知（None）的轮次按右端无穷处理（保守归入，不误判到 live）；
    mtime 晚于全部已落盘轮次结束（= live 期间的新改动）、早于首轮开始
    或缺失时返回 None，由调用方回退 live 轮次。
    """
    if mtime_ns is None:
        return None
    try:
        mtime_s = float(mtime_ns) / 1_000_000_000
    except (TypeError, ValueError):
        return None
    hit: int | None = None
    for number, started, ended in windows:
        if started <= mtime_s and (ended is None or mtime_s <= ended):
            hit = number
    return hit


def resync_external_changes(session_id: str, live_round: int | None = None) -> dict[str, Any]:
    """终端/外部写入补记：stat 已跟踪文件，变化者补记 external 版本。

    由终端工具执行器在进程结束后调用（单点）：run_command/poll/stop
    观察到完成态即触发。只处理已跟踪文件（新建文件仍按既有语义在首次
    工具触碰时入链）；超大/不可解码文件跳过；任何异常内部消化，
    绝不影响终端工具主流程。

    live_round：执行器注入的当前进行轮次（原地重发时 < 已落盘轮数+1，
    不能靠“落盘数+1”推导）；非法/缺失时回退“已落盘轮数+1”（无 JSONL
    时回退链上最大轮次）。
    """
    summary: dict[str, Any] = {"checked": 0, "recorded": [], "skipped": []}
    try:
        return _resync_external_changes_inner(session_id, summary, live_round=live_round)
    except Exception:
        return summary


def _resync_external_changes_inner(
    session_id: str, summary: dict[str, Any], live_round: int | None = None,
) -> dict[str, Any]:
    from security.authorization import is_session_registered

    if is_session_registered(session_id) is False:
        return summary
    with _session_lock(session_id):
        pending: list[tuple[str, dict[str, Any], str | None]] = []
        max_chain_round = 0
        for _key, meta in _iter_metas(session_id):
            versions = meta.get("versions") or []
            if not versions:
                continue
            summary["checked"] += 1
            for item in versions:
                try:
                    round_no = int(item.get("round") or 0)
                except (TypeError, ValueError):
                    continue
                if round_no > max_chain_round:
                    max_chain_round = round_no
            disk_path = Path(str(meta.get("path") or ""))
            if not disk_path.is_absolute():
                continue
            current = _disk_stat_of(disk_path)
            known = meta.get("disk_stat")
            if known is not None and current == {"mtime_ns": known.get("mtime_ns"), "size": known.get("size")} and not known.get("missing"):
                continue
            if known is not None and current is None and known.get("missing"):
                continue
            latest = versions[-1]
            if current is None:
                # 疑似删除：防原子替换竞态，重试一次
                try:
                    time.sleep(0.05)
                except Exception:
                    pass
                current = _disk_stat_of(disk_path)
                if current is not None:
                    meta["disk_stat"] = current
                    _save_meta(meta)
                    continue
                if not latest.get("exists", True):
                    meta["disk_stat"] = {"missing": True}
                    _save_meta(meta)
                    continue
                pending.append((meta["key"], meta, None, None))
                continue
            if current.get("size", 0) > file_snapshots.MAX_BYTES:
                meta["disk_stat"] = current
                _save_meta(meta)
                summary["skipped"].append(meta.get("display_path") or meta["key"])
                continue
            try:
                # 与工具读盘同口径：字节解码（不翻译换行），换行风格翻转也视为改动
                disk_text = disk_path.read_bytes().decode(latest.get("encoding") or "utf-8")
            except (OSError, ValueError, UnicodeDecodeError):
                meta["disk_stat"] = current
                _save_meta(meta)
                summary["skipped"].append(meta.get("display_path") or meta["key"])
                continue
            digest = hashlib.sha256(disk_text.encode("utf-8")).hexdigest()[:16]
            if digest == latest.get("hash"):
                meta["disk_stat"] = current
                _save_meta(meta)
                continue
            pending.append((meta["key"], meta, disk_text, current.get("mtime_ns")))
        if not pending:
            return summary
        windows = _round_windows(session_id)
        try:
            injected = int(live_round) if live_round is not None else 0
        except (TypeError, ValueError):
            injected = 0
        if windows is None:
            live_no, windows = (injected if injected >= 1 else max_chain_round), []
        else:
            live_no, windows = (injected if injected >= 1 else windows[1] + 1), windows[0]
        for _key, meta, disk_text, mtime_ns in pending:
            try:
                versions = meta.get("versions") or []
                if len(versions) + 1 > _FILE_HISTORY_MAX_VERSIONS:
                    summary["skipped"].append(meta.get("display_path") or meta["key"])
                    continue
                latest = versions[-1]
                if disk_text is None:
                    new_text, exists = "", False
                else:
                    new_text, exists = disk_text, True
                # 轮次归因：mtime 落在某已落盘轮次 [开始, 结束] 区间即归该轮
                # （历史分叉也能回到正确轮次）；mtime 晚于全部已落盘轮次结束
                # （= live 期间新改动）/早于首轮/缺失时回退 live 轮次
                round_number = _attribute_round_by_mtime(windows, mtime_ns) or live_no
                version = _append_version(
                    meta, new_text, role="external", tool=None,
                    round_number=int(round_number),
                    encoding=latest.get("encoding", "utf-8"), eol=latest.get("eol", "LF"),
                    prev_text=_read_version(meta, latest),
                    force=(disk_text is None and latest.get("hash") == hashlib.sha256(b"").hexdigest()[:16]),
                    extra={"exists": exists, "source": "terminal_resync"},
                )
                if version is None:
                    continue
                _recompute_total(meta)
                disk_path = Path(str(meta.get("path") or ""))
                current = _disk_stat_of(disk_path)
                meta["disk_stat"] = current if current is not None else {"missing": True}
                _save_meta(meta)
                summary["recorded"].append(meta.get("display_path") or meta["key"])
            except Exception:
                summary["skipped"].append(meta.get("display_path") or meta.get("key"))
    return summary


def rounds_touched(session_id: str) -> dict[str, Any]:
    """各轮次文件触碰摘要（轮次改动按钮显隐用）：读轮次索引，不读版本正文。

    只统计 role 非 baseline 且 round>=1 的版本（基线只代表起点快照，
    不代表一次改动；round=0 为未知兜底，不归因到任何轮）。无索引老会话
    首次读取时重建索引（与增量路径同口径）。
    """
    from security.authorization import is_session_registered
    if is_session_registered(session_id) is False:
        return {"rounds": []}
    touched: dict[int, dict[str, Any]] = {}
    with _session_lock(session_id):
        by_key = _rounds_index(session_id)
        if by_key is None:
            by_key = _rebuild_rounds(session_id).get("by_key") or {}
        for _key, touches in by_key.items():
            if not isinstance(touches, dict):
                continue
            for rkey, count in touches.items():
                try:
                    round_no, num = int(rkey), int(count)  # type: ignore[arg-type]
                except (TypeError, ValueError):
                    continue
                if round_no < 1 or num <= 0:
                    continue
                entry = touched.setdefault(round_no, {"round": round_no, "files": 0, "changes": 0})
                entry["changes"] += num
                entry["files"] += 1
    rounds = sorted(touched.values(), key=lambda item: item["round"])
    return {"rounds": rounds}


def round_diff(session_id: str, round_number: int) -> dict[str, Any]:
    """第 N 轮文件汇总 diff（只读）：本轮触碰过的每文件各一段净 diff。

    起点 = round<N 的最新版本（与 rollback to_round 同口径；无则按空文件，
    即本轮新建）；终点 = round==N 的最新非基线版本。一轮内多次修改只呈现
    净效果；净无变化的文件保留条目（diff_skipped=unchanged，前端显示
    “内容无变化”），与 rounds_touched 的计数口径一致。

    性能：轮次索引定位本轮文件（只读触碰过的 meta，不扫全会话）；
    净零文件（改回型/新建又删除）仅看版本元数据即可判定，不读快照、不跑
    difflib；同（根目录，轮次，触碰数，版本内容指纹）命中内存缓存直接返回。
    指纹基于本轮相关版本的 内容哈希/存在状态（disk_stat 触碰只刷 mtime 不改
    版本内容 → 不再误失效；任何真实写入/导入/删链改变版本集合 → 必失配重算）。
    快照读取与 difflib 在会话锁外执行：读计算不再阻塞模型写链，写链也不再
    阻塞读计算（快照不可变，锁外读与锁内定位一致；存入缓存前二次验证指纹，
    失配则放弃存储，防旧结果覆盖新缓存）。
    """
    try:
        wanted = int(round_number)
    except (TypeError, ValueError):
        raise ValueError("round 必须为正整数")
    if wanted < 1:
        raise ValueError("round 必须为正整数")
    from security.authorization import is_session_registered
    if is_session_registered(session_id) is False:
        return {"round": wanted, "files": [],
                "stats": {"files": 0, "added": 0, "removed": 0}}
    with _session_lock(session_id):
        by_key = _rounds_index(session_id)
        if by_key is None:
            by_key = _rebuild_rounds(session_id).get("by_key") or {}
        root = _root_dir(session_id)
        keys = _round_keys_safe(by_key, wanted)
        changes = sum(
            _round_key_changes(by_key, key, wanted) for key in keys
        )
        metas: list[dict[str, Any]] = []
        for key in keys:
            meta = _load_meta(session_id, key)
            if meta is not None:
                metas.append(meta)
        fingerprint = _round_versions_fingerprint(metas, wanted)
        cached = _round_diff_cached(root, wanted, changes, fingerprint)
        if cached is not None:
            return cached
        # 锁内只做轻量定位（单遍扫 versions，不读快照、不算 diff）
        jobs: list[tuple] = []
        for meta in metas:
            start_v, in_round = _round_span(meta.get("versions") or [], wanted)
            if in_round:
                jobs.append((meta, meta["key"], start_v, in_round[-1], in_round))
            else:
                # 索引记了触碰但 meta 无本轮版本（索引脏/链被清理）：占位保数量一致
                jobs.append((meta, meta["key"], start_v, None, []))
    # 锁外计算：读快照 + difflib（快照不可变，与锁内定位一致）
    files: list[dict[str, Any]] = []
    for meta, key, start_v, end_v, in_round in jobs:
        entry = _round_file_entry(meta, key, start_v, end_v, in_round)
        if entry is not None:
            files.append(entry)
    result = _round_diff_result(wanted, files)
    # 存入前二次验证指纹：计算期间若有新写入，放弃存储（防旧结果覆盖新缓存）
    with _session_lock(session_id):
        by_key = _rounds_index(session_id)
        if by_key is not None:
            keys = _round_keys_safe(by_key, wanted)
            metas = []
            for key in keys:
                meta = _load_meta(session_id, key)
                if meta is not None:
                    metas.append(meta)
            if _round_versions_fingerprint(metas, wanted) == fingerprint:
                _round_diff_store(root, wanted, changes, fingerprint, result)
    return result


def _round_keys_safe(by_key: dict[str, Any], wanted: int) -> list[str]:
    """索引中本轮触碰过的文件 key（脏条目跳过，不抛错）。"""
    keys: list[str] = []
    want = str(wanted)
    for key, touches in by_key.items():
        if not isinstance(touches, dict):
            continue
        try:
            if int(touches.get(want, 0) or 0) > 0:
                keys.append(key)
        except (TypeError, ValueError):
            continue
    return sorted(keys)


def _round_key_changes(by_key: dict[str, Any], key: str, wanted: int) -> int:
    """索引中某文件本轮触碰次数（脏数据按 0 计）。"""
    touches = by_key.get(key)
    if not isinstance(touches, dict):
        return 0
    try:
        return max(0, int(touches.get(str(wanted), 0) or 0))
    except (TypeError, ValueError):
        return 0


def _round_file_diff(meta: dict[str, Any], key: str, wanted: int) -> dict[str, Any] | None:
    """单个文件本轮净 diff 条目；本轮未触碰返回 None（调用方跳过）。"""
    start_v, in_round = _round_span(meta.get("versions") or [], wanted)
    if not in_round:
        return None
    return _round_file_entry(meta, key, start_v, in_round[-1], in_round)


def _round_missing_entry(meta: dict[str, Any], key: str, start_v: dict[str, Any] | None,
                         end_v: dict[str, Any] | None, in_round: list[dict[str, Any]]) -> dict[str, Any]:
    """快照缺失/索引脏的占位条目：保“展开前后文件数一致”，前端显缺失文案。"""
    display = meta.get("display_path") or key
    return {
        "key": key,
        "display_path": display,
        "path": meta.get("path", display),
        "action": "update",
        "from_v": start_v["v"] if start_v is not None else None,
        "to_v": end_v["v"] if end_v is not None else None,
        "versions": [item["v"] for item in in_round],
        "diff": "",
        "lines_added": 0,
        "lines_removed": 0,
        "diff_truncated": False,
        "diff_skipped": "missing",
    }


def _round_file_entry(meta: dict[str, Any], key: str, start_v: dict[str, Any] | None,
                      end_v: dict[str, Any] | None, in_round: list[dict[str, Any]]) -> dict[str, Any] | None:
    """由已定位的起止版本计算净 diff 条目（纯计算，不读索引；可在会话锁外调用）。

    快照不可变（版本链 append-only）：锁外读取与锁内定位到的版本一致。
    快照缺失/损坏、或索引记了触碰但 meta 无本轮版本（end_v 为 None）时返回
    missing 占位条目（保展开前后文件数一致），只在 transient 时返回 None。
    """
    if end_v is None:
        return _round_missing_entry(meta, key, start_v, None, in_round)
    display = meta.get("display_path") or key
    effect = _round_net_effect(start_v, end_v)
    if effect == "transient":
        # 本轮新建又删除的临时文件：净效果为零，不进汇总（与索引口径一致）
        return None
    if effect == "unchanged":
        # 改回型：轮初轮末内容与存在状态一致，无需读快照/跑 difflib（快速通道）
        return {
            "key": key,
            "display_path": display,
            "path": meta.get("path", display),
            "action": "update",
            "from_v": start_v["v"] if start_v is not None else None,
            "to_v": end_v["v"],
            "versions": [item["v"] for item in in_round],
            "diff": "",
            "lines_added": 0,
            "lines_removed": 0,
            "diff_truncated": False,
            "diff_skipped": "unchanged",
        }
    try:
        old_text = _read_version(meta, start_v) if start_v is not None else ""
        new_text = _read_version(meta, end_v)
    except (OSError, ValueError):
        # 快照缺失/损坏/校验失败：占位条目保数量一致，前端显缺失文案
        return _round_missing_entry(meta, key, start_v, end_v, in_round)
    info = _diff_stats(old_text, new_text, display)
    old_exists = bool(start_v.get("exists", old_text != "")) if start_v is not None else False
    new_exists = bool(end_v.get("exists", new_text != ""))
    if not old_exists and new_exists:
        action = "add"
    elif old_exists and not new_exists:
        action = "delete"
    else:
        action = "update"
    return {
        "key": key,
        "display_path": display,
        "path": meta.get("path", display),
        "action": action,
        "from_v": start_v["v"] if start_v is not None else None,
        "to_v": end_v["v"],
        "versions": [item["v"] for item in in_round],
        "diff": info["diff"],
        "lines_added": info["lines_added"],
        "lines_removed": info["lines_removed"],
        "diff_truncated": info["diff_truncated"],
        "diff_skipped": info["diff_skipped"],
    }


def _round_diff_result(wanted: int, files: list[dict[str, Any]]) -> dict[str, Any]:
    files.sort(key=lambda item: item["display_path"])
    return {
        "round": wanted,
        "files": files,
        "stats": {
            "files": len(files),
            "added": sum(int(item["lines_added"]) for item in files),
            "removed": sum(int(item["lines_removed"]) for item in files),
        },
    }


# ---------------- 写操作：hunk 撤回 / 回退 / 用户保存 / 保留 ----------------

def _check_locked_target(meta: dict[str, Any], version: dict[str, Any]) -> None:
    """保留（keep）之后：已封版的代全部锁定，其中的版本不允许作为回退/撤回目标。"""
    gens = meta.get("gens") or []
    gen_meta = next(
        (item for item in gens if item.get("gen") == version["gen"]), None
    )
    if gen_meta is not None and gen_meta.get("locked"):
        raise PermissionError("该文件已保留封版，历史代不可撤回")

def hunk_undo(
    session_id: str,
    key: str,
    hunk_index: int,
    until_hunk: bool = False,
) -> dict[str, Any]:
    """撤回 Total Diff 中的差异块（不可恢复：仅追加新版本，不删除历史）。

    - until_hunk=False（默认）：只还原 hunk_index 这一块；
    - until_hunk=True：「撤回此处及之后」——还原 hunk_index 及其后所有差异块；
    - 操作后磁盘文件同步写回（编辑器与磁盘保持一致）。
    """
    with _session_lock(session_id):
        meta = _load_meta(session_id, key)
        if meta is None:
            raise KeyError("文件历史不存在")
        versions = meta.get("versions") or []
        if len(versions) < 2:
            raise ValueError("当前没有可撤回的变更")
        current_gen = versions[-1]["gen"]
        baseline = next((item for item in versions if item["gen"] == current_gen), None)
        if baseline is None or baseline["v"] == versions[-1]["v"]:
            raise ValueError("当前代没有变更，无可撤回 hunk")
        _check_locked_target(meta, baseline)
        stamp = _disk_state(meta, versions[-1])

        baseline_text = _read_version(meta, baseline)
        latest_text = _read_version(meta, versions[-1])
        hunks = _aligned_opcodes(baseline_text, latest_text)
        if not hunks:
            raise ValueError("当前内容与基线一致，无可撤回 hunk")
        if hunk_index < 0 or hunk_index >= len(hunks):
            raise ValueError(f"hunk 序号越界（0~{len(hunks) - 1}）")

        # 区间语义：单块 = [hunk_index, hunk_index]；及之后 = [hunk_index, 末尾]
        undo_hunks = hunks[hunk_index:] if until_hunk else [hunks[hunk_index]]
        restored_text = latest_text
        for hunk in reversed(undo_hunks):   # 从后往前替换避免行号位移
            restored_text = _undo_one_hunk(baseline_text, restored_text, hunk)
        version = _append_version(
            meta, restored_text, role="hunk_undo", tool=None,
            round_number=int((versions[-1].get("round") or 0)),
            encoding=versions[-1].get("encoding", "utf-8"),
            eol=versions[-1].get("eol", "LF"),
            prev_text=latest_text, force=True,
            extra={"undone_hunks": undo_hunks, "exists": baseline.get("exists",False) if restored_text=="" else True},
        )
        _recompute_total(meta)
        _write_target(meta,version,restored_text,stamp)
        result = {
            "ok": bool(version),
            "hunk": hunks[hunk_index],
            "undone_count": len(undo_hunks),
            "total": meta.get("total"),
        }
        if version is not None:
            result["version"] = version
        _save_meta(meta)
        return result


def hunk_keep(
    session_id: str,
    key: str,
    hunk_index: int,
    until_hunk: bool = False,
) -> dict[str, Any]:
    """保留指定差异块，其余差异块还原为基线，结果固化为新代基线。

    - until_hunk=False（默认）：仅接受 hunk_index 这一块（其余还原为基线）；
    - until_hunk=True：「保留此处及之后」——接受 hunk_index 及其后所有差异块，
      其余（之前的）还原为基线；
    - 追加 role=hunk_keep 版本后开新代（不锁定旧代，历史轮次仍可回退）：
      新基线 = 该内容 → Total Diff 归零，已处理块的 diff 随之消失。
    """
    with _session_lock(session_id):
        meta = _load_meta(session_id, key)
        if meta is None:
            raise KeyError("文件历史不存在")
        versions = meta.get("versions") or []
        if len(versions) < 2:
            raise ValueError("当前没有可处理的变更")
        current_gen = versions[-1]["gen"]
        baseline = next((item for item in versions if item["gen"] == current_gen), None)
        if baseline is None or baseline["v"] == versions[-1]["v"]:
            raise ValueError("当前代没有变更，无需保留")
        _check_locked_target(meta, baseline)

        baseline_text = _read_version(meta, baseline)
        latest_text = _read_version(meta, versions[-1])
        hunks = _aligned_opcodes(baseline_text, latest_text)
        if not hunks:
            raise ValueError("当前内容与基线一致，无需保留")
        if hunk_index < 0 or hunk_index >= len(hunks):
            raise ValueError(f"hunk 序号越界（0~{len(hunks) - 1}）")

        keep_hunks = hunks[hunk_index:] if until_hunk else [hunks[hunk_index]]
        baseline_lines = _norm_lines(baseline_text)
        # 以基线全文为底：未保留的差异块不动（基线本身即还原态），
        # 仅把被保留块的旧区段替换为新区段；从后往前替换避免行号位移
        out = list(baseline_lines)
        for hunk in reversed(keep_hunks):
            start = max(hunk["old_start"] - 1, 0)
            end = start + hunk["old_count"]
            out[start:end] = hunk["new_lines"]
        content = "\n".join(out) + ("\n" if latest_text.endswith("\n") else "")

        latest = versions[-1]
        stamp = _disk_state(meta, latest)
        version = _append_version(
            meta, content, role="hunk_keep", tool=None,
            round_number=int(latest.get("round") or 0),
            encoding=latest.get("encoding", "utf-8"),
            eol="CRLF" if "\r\n" in content else "LF",
            prev_text=latest_text, force=True,
            extra={"kept_hunks": keep_hunks, "exists": bool(content) or baseline.get('exists', bool(baseline_text))},
        )
        if version is None:
            raise ValueError("内容无变化，无需保留")
        # 开新代：被接受的块固化为正常内容（Total Diff 归零），旧代不锁定
        meta.setdefault("gens", []).append({
            "gen": current_gen + 1,
            "at": now_str(),
            "round": int(latest.get("round") or 0),
            "reason": "hunk_keep",
            "locked": False,
        })
        _append_version(
            meta, content, role="baseline", tool=None,
            round_number=int(latest.get("round") or 0),
            encoding=latest.get("encoding", "utf-8"),
            eol="CRLF" if "\r\n" in content else "LF",
            prev_text=None, force=True,
        )
        _recompute_total(meta)
        # 写回磁盘（保留语义 = 磁盘同步为"仅含被接受变更"的内容）
        _write_target(meta, version, content, stamp)
        result = {
            "ok": True,
            "version": version,
            "new_gen": current_gen + 1,
            "kept_hunk": hunks[hunk_index],
            "kept_count": len(keep_hunks),
            "total": meta.get("total"),
        }
        _save_meta(meta)
        return result


def sync_from_disk(session_id: str, key: str) -> dict[str, Any]:
    """从磁盘刷新：把外部（VS Code 等）对该文件的最新修改并入版本链。

    读 meta.path 当前磁盘内容，与链上最新版本比对：
    - 内容一致 → no-op（synced=False）；
    - 内容不同 → 追加 role=external（source=disk_sync）版本（diff=外部改了什么），
      Total Diff 重算后即包含外部修改，可继续 hunk_undo / rollback。
    """
    with _session_lock(session_id):
        meta = _load_meta(session_id, key)
        if meta is None:
            raise KeyError("文件历史不存在")
        versions = meta.get("versions") or []
        if not versions:
            raise KeyError("无版本记录")
        target_path = Path(meta["path"])
        if not target_path.is_file():
            raise ValueError("文件已不存在，无法从磁盘刷新")
        with target_path.open("rb") as handle:
            data = handle.read(file_snapshots.MAX_BYTES + 1)
        if len(data) > file_snapshots.MAX_BYTES:
            raise ValueError("文件超过 64 MiB 快照上限")
        encoding = (versions[-1].get("encoding") or "utf-8")
        from factory.agent_runtime.builtin_tools import _is_probably_binary
        if _is_probably_binary(data,encoding):
            raise ValueError("疑似二进制文件，无法并入文本版本链")
        try:
            text = data.decode(encoding)
        except (LookupError, UnicodeDecodeError):
            raise ValueError('文件编码已改变，请用文件工具读取并记录变更')
        latest = versions[-1]
        latest_text = _read_version(meta, latest)
        latest_hash = hashlib.sha256(
            latest_text.encode("utf-8", errors="replace")
        ).hexdigest()[:16]
        disk_hash = hashlib.sha256(
            text.encode("utf-8", errors="replace")
        ).hexdigest()[:16]
        if disk_hash == latest_hash:
            _save_meta(meta)
            return {"synced": False, "message": "磁盘内容与版本链一致"}
        version = _append_version(
            meta, text, role="external", tool=None,
            round_number=int(latest.get("round") or 0),
            encoding=encoding,
            eol="CRLF" if "\r\n" in text else "LF",
            prev_text=latest_text, force=True,
            extra={"source": "disk_sync", "exists":True},
        )
        _recompute_total(meta)
        result = {"synced": True, "version": version, "total": meta.get("total")}
        _save_meta(meta)
        return result


def rollback(
    session_id: str,
    key: str,
    *,
    to_version: int | None = None,
    to_round: int | None = None,
    target: str = "baseline",
) -> dict[str, Any]:
    """单文件回退：把文件磁盘内容恢复为某个历史版本并追加 role=rollback 版本。

    - target="baseline"：回退到当前代基线（VS Code 的 Revert file）；
    - to_version=N：回退到指定版本（锁定代中的版本拒绝）；
    - to_round=N：回退到"第 N 轮用户会话发起时"的状态（round<=N 的最新版本）。
    """
    with _session_lock(session_id):
        meta = _load_meta(session_id, key)
        if meta is None:
            raise KeyError("文件历史不存在")
        versions = meta.get("versions") or []
        if not versions:
            raise KeyError("无版本记录")
        current_gen = versions[-1]["gen"]

        if to_round is not None:
            candidates = [
                item for item in versions
                if int(item.get("round") or 0) < int(to_round)
            ]
            if not candidates:
                raise ValueError(f"没有 round<={to_round} 的历史版本")
            target_version = candidates[-1]
        elif to_version is not None:
            target_version = next(
                (item for item in versions if item["v"] == int(to_version)), None
            )
            if target_version is None:
                raise ValueError("目标版本不存在")
        else:
            target_version = next(
                (item for item in versions if item["gen"] == current_gen), None
            )
        _check_locked_target(meta, target_version)

        content = _read_version(meta, target_version)
        latest_text = _read_version(meta, versions[-1])
        stamp = _disk_state(meta, versions[-1])
        version = _append_version(
            meta, content, role="rollback", tool=None,
            round_number=int(versions[-1].get("round") or 0),
            encoding=target_version.get("encoding", "utf-8"),
            eol=target_version.get("eol", "LF"),
            prev_text=latest_text, force=True,
            extra={"rollback_from": versions[-1]["v"], "rollback_to": target_version["v"],
                   "exists": target_version.get("exists",content!="")},
        )
        _recompute_total(meta)
        disk_removed = _write_target(meta,target_version,content,stamp)
        result = {
            "ok": True,
            "version": version,
            "restored_to": {"v": target_version["v"], "hash": target_version["hash"]},
            "total": meta.get("total"),
            "disk_removed": disk_removed,
        }
        _save_meta(meta)
        return result


def user_save(
    session_id: str,
    key: str,
    content: str,
    expected_hash: str,
) -> dict[str, Any]:
    """编辑器保存：绿色区域编辑后的全文落盘 + 入链（乐观锁校验）。"""
    with _session_lock(session_id):
        meta = _load_meta(session_id, key)
        if meta is None:
            raise KeyError("文件历史不存在")
        versions = meta.get("versions") or []
        if not versions:
            raise KeyError("无版本记录")
        latest = versions[-1]
        if latest.get("hash") != (expected_hash or "").strip():
            raise PermissionError(
                "文件已被外部修改（expected_hash 不匹配），请刷新后重试"
            )
        _check_locked_target(meta, latest)
        stamp = _disk_state(meta, latest)
        if content == _read_version(meta, latest):
            raise ValueError("内容无变化")
        eol = "CRLF" if "\r\n" in content else "LF"
        version = _append_version(
            meta, content, role="user_edit", tool=None,
            round_number=int(latest.get("round") or 0),
            encoding=latest.get("encoding", "utf-8"),
            eol=eol, prev_text=_read_version(meta, latest),
            force=True, extra={"exists":True},
        )
        _recompute_total(meta)
        _write_target(meta,version,content,stamp)
        result = {"ok": True, "version": version, "total": meta.get("total")}
        _save_meta(meta)
        return result


def keep(session_id: str, key: str) -> dict[str, Any]:
    """保留封版：当前代锁定（不可再撤回），并以当前内容开新代基线。"""
    with _session_lock(session_id):
        meta = _load_meta(session_id, key)
        if meta is None:
            raise KeyError("文件历史不存在")
        versions = meta.get("versions") or []
        if not versions:
            raise KeyError("无版本记录")
        current_gens = meta.get("gens") or []
        current_gen_number = versions[-1]["gen"]
        for gen in current_gens:
            if gen.get("gen") == current_gen_number and not gen.get("locked"):
                gen["locked"] = True
        latest = versions[-1]
        latest_text = _read_version(meta, latest)
        meta.setdefault("gens", []).append({
            "gen": current_gen_number + 1,
            "at": now_str(),
            "round": int(latest.get("round") or 0),
            "reason": "keep",
            "locked": False,
        })
        # 新代基线 = 保留时刻的内容（新增版本属于新代，prev 归零）
        baseline = _append_version(
            meta, latest_text, role="baseline", tool=None,
            round_number=int(latest.get("round") or 0),
            encoding=latest.get("encoding", "utf-8"),
            eol=latest.get("eol", "LF"),
            prev_text=None, force=True,
        )
        meta["kept"] = True
        _recompute_total(meta)
        result = {
            "ok": True,
            "kept": True,
            "new_gen": current_gen_number + 1,
            "baseline_v": baseline["v"] if baseline else None,
            "total": meta.get("total"),
        }
        _save_meta(meta)
        return result


def keep_all(session_id: str, cleanup: bool = False) -> dict[str, Any]:
    """批量保留：会话内全部未决变更一次性封版（逐文件以当前内容开新代基线）。

    与编辑器「保留封版」同语义：各文件 Total Diff 归零、当前代锁定，此后这些
    变更不可再撤回；只处理仍有行数变化的文件（已保留/已撤回的文件自动跳过）。
    单文件失败不影响其余文件（错误隔离，逐条返回 skipped 原因）。

    cleanup=True 时保留完成后顺带清理留档目录——封版后历史代已锁定（回退被
    409 拒绝），版本链仅剩"在编辑器里回看"的价值，默认随批量保留一并清掉。
    """
    with _session_lock(session_id):
        files = list_files(session_id, hide_clean=True)
        kept: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        for item in files:
            key = item.get("key") or ""
            entry = {
                "key": key,
                "path": item.get("path", ""),
                "display_path": item.get("display_path", ""),
            }
            try:
                result = keep(session_id, key)  # 会话锁 RLock 可重入
                entry["new_gen"] = result.get("new_gen")
                kept.append(entry)
            except KeyError as exc:
                entry["reason"] = str(exc.args[0]) if exc.args else "文件历史不存在"
                skipped.append(entry)
            except (PermissionError, ValueError) as exc:
                entry["reason"] = str(exc)
                skipped.append(entry)
        result: dict[str, Any] = {
            "kept_count": len(kept), "kept": kept, "skipped": skipped,
        }
        if cleanup and kept:
            cleaned = cleanup_file_histories(session_id, clean_only=True)  # 锁可重入
            result["cleaned_count"] = cleaned["removed_count"]
        return result


def revert_all(session_id: str) -> dict[str, Any]:
    """批量撤回：会话内全部未决变更一次性回退到各自当前代基线。

    与编辑器「回退基线」同语义：磁盘同步写回并追加 role=rollback 版本（可在
    编辑器历史中找回）；只处理仍有行数变化的文件，单文件失败不影响其余。
    """
    with _session_lock(session_id):
        files = list_files(session_id, hide_clean=True)
        reverted: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        for item in files:
            key = item.get("key") or ""
            entry = {
                "key": key,
                "path": item.get("path", ""),
                "display_path": item.get("display_path", ""),
            }
            try:
                result = rollback(session_id, key, target="baseline")
                entry["restored_to"] = result.get("restored_to")
                entry["disk_removed"] = bool(result.get("disk_removed"))
                reverted.append(entry)
            except KeyError as exc:
                entry["reason"] = str(exc.args[0]) if exc.args else "文件历史不存在"
                skipped.append(entry)
            except (PermissionError, ValueError) as exc:
                entry["reason"] = str(exc)
                skipped.append(entry)
        return {"reverted_count": len(reverted), "reverted": reverted, "skipped": skipped}


def delete_file_history(session_id: str, key: str) -> bool:
    """删除单个文件的版本链目录（前端"不再跟踪"或清理用）。"""
    with _session_lock(session_id):
        meta = _load_meta(session_id, key)
        key_dir = _key_dir(session_id, key)
        removed = False
        if key_dir.exists():
            import shutil
            shutil.rmtree(key_dir, ignore_errors=True)
            removed = True
        root = _root_dir(session_id)
        index = _read_json(root / "index.json")
        if isinstance(index, dict) and key in index:
            index.pop(key)
            _atomic_write_json(root / "index.json", index)
        _purge_rounds_key(session_id, key)
        return removed


def cleanup_file_histories(
    session_id: str,
    clean_only: bool = True,
) -> dict[str, Any]:
    """批量清理留档：clean_only=True 只清已无未决变更的文件链，False 清全会话。

    撤回/保留也会追加版本，时间长了会留下"已处理完但还占磁盘"的留档目录，
    本函数按当前列表快照逐个删除（内部持锁，外部无需加锁）。
    """
    with _session_lock(session_id):
        files = list_files(session_id, hide_clean=False)
        removed: list[dict[str, Any]] = []
        for item in files:
            if clean_only and (item.get("changed") or int(item.get("added", 0)) or int(item.get("removed", 0))):
                continue
            key = item.get("key") or ""
            key_dir = _key_dir(session_id, key)
            if key_dir.exists():
                import shutil
                shutil.rmtree(key_dir, ignore_errors=True)
            root = _root_dir(session_id)
            index = _read_json(root / "index.json")
            if isinstance(index, dict) and key in index:
                index.pop(key)
                _atomic_write_json(root / "index.json", index)
            _purge_rounds_key(session_id, key)
            removed.append({"key": key, "path": item.get("path", "")})
        return {"removed_count": len(removed), "removed": removed}

