"""Durable runtime state for resumable sub-agents (session sidecar storage).

展示轨迹仍归主历史 JSONL（chat_round.events，前端回放/搜索/计费口径不变）；
本模块只存“可续跑运行态”：sidecars/sub_agents/<agent_id>.json。

- 新派发：结束时落盘初始状态（含首轮快照）；
- 接续派发（sub_agent 传 agent_id）：加载上次状态，把新 task 作为 user
  消息追加后继续跑 Agent 循环，结束时覆盖写回并追加本轮快照；
- snapshots_by_round 按父轮次号保留每次调用结束时的快照，供
  delete_rounds（编辑重发/删轮）回滚：truncate 丢弃 >= 起始轮的快照并
  恢复到之前最新快照；single 丢弃 == 该轮的快照并把 > 该轮的键下移一位
  （轮次是位置编号，删中间一轮后续轮次前移）。
"""
import copy
import json
import os
import re
import sys
from pathlib import Path

from memory.storage_layout import protocol_path
from util.atomic_json import write_json
from util.file_lock import cross_process_lock

NATIVE_ROOT = Path(__file__).resolve().parents[1] / "history_files"

STATE_VERSION = 1
AGENT_ID_RE = re.compile(r"agent_[0-9a-f]{8,64}")
# 状态文件软上限：媒体 base64 已剥离，正常应远小于此值；超限只告警不拒绝
# （正确性优先：拒绝写回会导致接续链断裂）。
STATE_WARN_BYTES = 4 * 1024 * 1024


def _root():
    memory = sys.modules.get("memory.chat_memory")
    return Path(memory.HISTORY_ROOT) if memory is not None else NATIVE_ROOT


def normalize_agent_id(raw):
    """校验接续用 agent_id，返回 (agent_id|None, error|None)。"""
    text = str(raw or "").strip()
    if not text:
        return None, "agent_id 不能为空"
    if not AGENT_ID_RE.fullmatch(text):
        return None, f"agent_id 格式无效（应为 agent_<hex>，收到 {text[:32]}）"
    return text, None


def state_dir(session_id):
    return protocol_path(_root(), session_id, "sub_agents")


def state_path(session_id, agent_id):
    agent_id, error = normalize_agent_id(agent_id)
    if error:
        raise ValueError(error)
    # agent_id 字符集仅 agent_ + hex，无路径穿越风险
    return state_dir(session_id) / (agent_id + ".json")


def _guard(session_id, agent_id):
    lock = _root() / "lock" / ("sub-agent-" + re.sub(r"[^0-9a-z]+", "-", str(session_id) + "-" + str(agent_id)).strip("-") + ".lock")
    return cross_process_lock(lock)


def load_state(session_id, agent_id):
    """读取子智能体持久状态；不存在返回 None，损坏抛 ValueError。"""
    try:
        text = state_path(session_id, agent_id).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    try:
        state = json.loads(text)
    except ValueError as exc:
        raise ValueError(f"子智能体 {agent_id} 状态文件损坏，无法接续（可重新派发新任务）") from exc
    if not isinstance(state, dict) or state.get("agent_id") != agent_id:
        raise ValueError(f"子智能体 {agent_id} 状态文件内容无效，无法接续")
    return state


def save_state(session_id, agent_id, state):
    """原子写回子智能体状态（跨进程锁 + tmp/replace）。"""
    from util.logger import get_logger
    path = state_path(session_id, agent_id)
    payload = dict(state)
    payload["version"] = STATE_VERSION
    payload["agent_id"] = agent_id
    payload["session_id"] = str(session_id)
    with _guard(session_id, agent_id):
        write_json(path, payload)
    try:
        size = path.stat().st_size
        if size > STATE_WARN_BYTES:
            get_logger(__name__).warning(f"子智能体 {agent_id} 状态文件较大（{size} 字节），接续加载可能变慢")
    except OSError:
        pass
    return path


def delete_state(session_id, agent_id):
    try:
        state_path(session_id, agent_id).unlink(missing_ok=True)
    except OSError:
        pass


def _summarize_state(agent_id, state):
    """子智能体摘要条目（sub_agent_list 数据源）：身份 + 进度速览，不含消息正文。"""
    task = ""
    for message in state.get("messages") or []:
        if (isinstance(message, dict) and message.get("role") == "user"
                and isinstance(message.get("content"), str)
                and not message.get("_internal") and not message.get("_todo_initial_hint")):
            first_line = message["content"].strip().split("\n", 1)[0].strip()
            if first_line:
                task = first_line[:120]
                break
    todos = state.get("todo") or []
    done = sum(1 for item in todos if isinstance(item, dict) and item.get("status") == "done")
    pending = [str(item.get("content") or "")[:60] for item in todos
               if isinstance(item, dict) and item.get("status") in ("pending", "in_progress")][:3]
    usage = state.get("usage_total") or {}
    return {
        "agent_id": agent_id,
        "status": state.get("status") or "unknown",
        "invocation_count": state.get("invocation_count") or 0,
        "rounds_total": state.get("rounds_total") or 0,
        "updated_at": state.get("updated_at") or "",
        "saved_parent_round": state.get("saved_parent_round"),
        "task": task,
        "todo": f"{done}/{len(todos)} done" + (f"; 待办: {'; '.join(pending)}" if pending else ""),
        "total_tokens": usage.get("total_tokens") if isinstance(usage, dict) else None,
    }


def list_states(session_id, limit=50):
    """列出会话内可接续的子智能体摘要（按更新时间倒序）。

    实时读盘，不受上下文压缩影响——是压缩丢 ID 后的兜底发现通道。
    损坏文件跳过并计数；超 limit 截断并标注。
    """
    try:
        directory = state_dir(session_id)
    except ValueError:
        return {"agents": [], "total": 0, "truncated": False, "skipped": 0}
    if not directory.is_dir():
        return {"agents": [], "total": 0, "truncated": False, "skipped": 0}
    items, skipped = [], 0
    for path in sorted(directory.glob("agent_*.json")):
        agent_id = path.name[:-len(".json")]
        if not AGENT_ID_RE.fullmatch(agent_id):
            continue
        try:
            state = load_state(session_id, agent_id)
        except (ValueError, OSError):
            skipped += 1
            continue
        if state is None:
            continue
        items.append(_summarize_state(agent_id, state))
    items.sort(key=lambda item: item.get("updated_at") or "", reverse=True)
    total = len(items)
    limit = max(1, int(limit or 50))
    return {"agents": items[:limit], "total": total,
            "truncated": total > limit, "skipped": skipped}


def _snapshot_of(state):
    """本轮快照 = 全状态去掉嵌套快照（避免递归膨胀）。"""
    snap = copy.deepcopy(state)
    snap.pop("snapshots_by_round", None)
    return snap


def _restore_from_snapshot(agent_id, session_id, snapshot, snapshots):
    current = copy.deepcopy(snapshot)
    current["agent_id"] = agent_id
    current["session_id"] = str(session_id)
    current["snapshots_by_round"] = copy.deepcopy(snapshots)
    return current


def rollback_on_delete_rounds(session_id, start_round, mode):
    """delete_rounds 联动：回滚/清理受影响的子智能体状态。

    统一规则（快照键/记录轮次均为父轮次位置编号）：
    - truncate：丢弃 round >= start_round 的快照；
    - single：丢弃 round == start_round 的快照，并把 > start_round 的键下移一位；
    - 若当前状态产生轮次命中丢弃谓词：恢复到剩余最新快照，无剩余则删文件。
    dry_run 调用方不得调用本函数。返回 {restored, deleted, dropped_snapshots}。
    """
    try:
        directory = state_dir(session_id)
    except ValueError:
        return {"restored": [], "deleted": [], "dropped_snapshots": 0}
    if not directory.is_dir():
        return {"restored": [], "deleted": [], "dropped_snapshots": 0}
    try:
        start_round = int(start_round)
    except (TypeError, ValueError):
        return {"restored": [], "deleted": [], "dropped_snapshots": 0}
    restored, deleted, dropped = [], [], 0
    for path in sorted(directory.glob("agent_*.json")):
        agent_id = path.name[:-len(".json")]
        if not AGENT_ID_RE.fullmatch(agent_id):
            continue
        try:
            state = load_state(session_id, agent_id)
        except ValueError:
            continue
        if state is None:
            continue
        snapshots = state.get("snapshots_by_round") or {}
        kept = {}
        for key, snap in snapshots.items():
            try:
                number = int(key)
            except (TypeError, ValueError):
                continue
            if mode == "truncate" and number >= start_round:
                dropped += 1
                continue
            if mode == "single" and number == start_round:
                dropped += 1
                continue
            kept[str(number - 1 if mode == "single" and number > start_round else number)] = snap
        saved_round = state.get("saved_parent_round")
        hit = (isinstance(saved_round, int)
               and (saved_round >= start_round if mode == "truncate" else saved_round == start_round))
        if mode == "single" and isinstance(saved_round, int) and saved_round > start_round:
            state["saved_parent_round"] = saved_round - 1
        if isinstance(state.get("created_parent_round"), int) and mode == "single" and state["created_parent_round"] > start_round:
            state["created_parent_round"] = state["created_parent_round"] - 1
        if hit:
            if not kept:
                delete_state(session_id, agent_id)
                deleted.append(agent_id)
                continue
            latest = max(int(key) for key in kept)
            state = _restore_from_snapshot(agent_id, session_id, kept[str(latest)], kept)
            restored.append(agent_id)
        else:
            state["snapshots_by_round"] = kept
        try:
            save_state(session_id, agent_id, state)
        except OSError:
            continue
    return {"restored": restored, "deleted": deleted, "dropped_snapshots": dropped}


def strip_media_for_persist(messages):
    """持久化前剥离消息中的媒体二进制部件（base64 不进状态文件）。

    仅处理 user 消息的列表 content：非 text 部件原位替换为文本占位（注明
    引用 key，需要时可用 read_media 重新读取），并把对应
    _media_injected_keys 置 None（允许重读；否则去重键会阻止模型重新查看）。
    返回 (新 messages, 剥离的引用集合 media://...)。
    """
    refs: set[str] = set()
    cleaned = []
    for message in messages or []:
        if not isinstance(message, dict):
            cleaned.append(message)
            continue
        content = message.get("content")
        if message.get("role") != "user" or not isinstance(content, list):
            cleaned.append(copy.deepcopy(message))
            continue
        keys = list(message.get("_media_injected_keys") or [])
        parts = []
        for index, part in enumerate(content):
            if not isinstance(part, dict) or part.get("type") == "text":
                parts.append(copy.deepcopy(part))
                continue
            key = keys[index - 1] if 0 < index <= len(keys) else None
            if isinstance(key, str) and key:
                ref = key.split("#", 1)[0]
                if ref.startswith("media://"):
                    refs.add(ref)
                hint = f"上次运行中读取的媒体内容已释放（{key}），需要查看时可用 read_media 重新读取该引用"
            else:
                hint = "上次运行中读取的媒体内容已释放，需要查看时可用 read_media 重新读取"
            parts.append({"type": "text", "text": "[媒体占位] " + hint})
            if 0 < index <= len(keys):
                keys[index - 1] = None
        rebuilt = copy.deepcopy(message)
        rebuilt["content"] = parts
        if "_media_injected_keys" in rebuilt:
            rebuilt["_media_injected_keys"] = keys
        cleaned.append(rebuilt)
    return cleaned, refs
