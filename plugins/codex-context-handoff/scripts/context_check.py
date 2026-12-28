#!/usr/bin/env python3
"""context_check.py — Codex lifecycle hook for codex-context-handoff.

Events: UserPromptSubmit, PreCompact, PostModelRequest (async).

Codex feeds a JSON payload on stdin (session_id, cwd, hook_event_name,
transcript_path, model, ...) and treats plain-text stdout of these hook
events as additional context for the model. That is the whole interface:
soft mode injects reminders; hard mode (hard_block=true) injects a
relay-and-pause instruction at the threshold — field testing showed
exit-2 blocks are invisible in Codex Desktop, so we never block.

PostModelRequest 是“运行中检查”（async 后台跑）：每次模型请求返回后触发。
用户长时间不发消息、模型自主跑时，token 越过阈值也要能弹窗（2026-12-21
实测：2.5 小时自主运行把上下文从 580K 涨到 687K，期间没有任何
UserPromptSubmit；只挂 PostToolUse 时又漏掉了「最后一条回复请求把上下文
翻倍」——那次没有工具调用，只有模型请求，所以改挂 PostModelRequest，
它覆盖每一次模型请求，payload 的 token_usage.input_tokens 就是本次请求
的上下文大小）。**这个事件严禁写 stdout**——Codex 把 hook 的 stdout
注入模型上下文，多一行就多一份 token；只允许 native_notify 弹窗 + 写
日志。PostToolUse 仍被接受（旧 hooks.json 兼容），但新装只注册
PostModelRequest。

The hook never fails Codex: every path exits 0, and unexpected errors
degrade to a silent exit 0.
"""

from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import handoff_lib as lib  # noqa: E402


def read_stdin() -> tuple:
    """Return (payload_dict, raw_text). Malformed stdin is not fatal."""
    try:
        raw = sys.stdin.read()
        return (json.loads(raw) if raw.strip() else {}), raw
    except (json.JSONDecodeError, OSError):
        return {}, ""


def _force_utf8_streams() -> None:
    """On Windows the default pipe encoding is the ANSI code page (GBK),
    which would mojibake the bilingual messages. Force UTF-8 on both
    stdout (context injection) and stderr (block reason)."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, OSError, ValueError):
            pass


def log(config: dict, message: str) -> None:
    try:
        path = Path(config["handoff_root"]) / "hook.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().isoformat(timespec="seconds")
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(f"{stamp} {message}\n")
    except OSError:
        pass


def notify(config: dict, body: str, session_id: str = "",
           thread_name: str = "") -> None:
    """Best-effort native popup; never fails the hook."""
    if not config.get("notify", True):
        return
    try:
        lib.native_notify(
            lib.notify_title(config, session_id, thread_name), body)
    except Exception:
        pass


# 运行中检查（PostModelRequest，async）的最小间隔（秒）。节流是硬要求：
# 每次模型请求都会触发，一小时可达数十上百次；每次起进程 0.65s + 读
# rollout，不节流会在每个请求上挂一个后台 python。60 秒一次约等于零开销。
INRUN_CHECK_SECONDS = 60
# 运行中检查只读 rollout 尾部这么多字节（实测 256KB ≈ 0.01s vs 12MB 0.45s）
INRUN_TAIL_BYTES = 256 * 1024
# 封顶 = 压缩线 × 0.9（留 10% 给请求间隔里追加的上下文）
COMPACT_CAP_RATIO = 0.9
# 压缩后多久内忽略「高于阈值」的 PostModelRequest（上限，兜底用）：
# 压缩摘要请求带着压缩前的大 input_tokens，PreCompact 又刚清冷却/降阈值，
# 不忽略就会刚压完立刻二次弹窗（2026-12-27 实测）。正常压缩后的第一条
# QUIET 请求会提前清掉这个标记；最长实测压缩 387s（12-21），留 30 分钟余量。
POST_COMPACT_GRACE_SECONDS = 1800


def _codex_home() -> Path:
    env = os.environ.get("CODEX_HOME")
    if env:
        return Path(os.path.expanduser(env))
    return Path.home() / ".codex"


def _catalog_auto_compact_limit(config: dict, model: str) -> int:
    """当前模型在 Codex 模型目录里的 auto_compact_token_limit（0=读不到）。

    2026-12-25 实测：workbuddy/deepseek-v4.1-flash 标称窗口 950K，但
    magpie-models.json 给它设了 auto_compact_token_limit=272000，Codex
    在 267,908 tokens 就自动压缩——「窗口×0.75」和「上次实测压缩点×0.9」
    都可能画在压缩点之上。直接读目录里的限制，目录改了不用等下一次压缩。
    优先用 handoff 配置的显式覆盖；否则读 Codex config.toml 的
    model_catalog_json（相对 CODEX_HOME），在该 JSON 里按 slug 找模型。
    """
    try:
        override = int(config.get("auto_compact_token_limit") or 0)
        if override > 0:
            return override
    except (TypeError, ValueError, OverflowError):
        pass
    if not model:
        return 0
    try:
        home = _codex_home()
        catalog_name = ""
        toml = home / "config.toml"
        if toml.is_file():
            text = toml.read_text(encoding="utf-8-sig", errors="replace")
            m = re.search(r'(?m)^\s*model_catalog_json\s*=\s*"([^"]+)"',
                          text)
            if m:
                catalog_name = m.group(1)
        if not catalog_name:
            return 0
        path = Path(os.path.expanduser(catalog_name))
        if not path.is_absolute():
            path = home / path
        if not path.is_file():
            return 0
        raw = path.read_text(encoding="utf-8-sig", errors="replace")
        # 目录几百 KB，绝大多数模型不在里面——先廉价字符串过滤再解析
        if f'"{model}"' not in raw:
            return 0
        data = json.loads(raw)
    except (OSError, ValueError, json.JSONDecodeError):
        return 0
    stack = [data]
    while stack:
        obj = stack.pop()
        if isinstance(obj, dict):
            if obj.get("slug") == model:
                try:
                    limit = int(obj.get("auto_compact_token_limit") or 0)
                except (TypeError, ValueError, OverflowError):
                    limit = 0
                if limit > 0:
                    return limit
            stack.extend(obj.values())
        elif isinstance(obj, list):
            stack.extend(obj)
    return 0


def _compact_point(rec: dict, catalog_limit: int = 0) -> int:
    """当前起作用的压缩线（用于封顶，也用于文案展示，两者必须同源）。

    - ``last_compact_tokens``：每次 PreCompact 覆盖写入的最近压缩点
    - ``catalog_limit``：模型目录的 auto_compact_token_limit
    取两者中较小的非零值（谁先触发跟谁走）；都无 → 0。
    """
    points = []
    try:
        last_compact = int(rec.get("last_compact_tokens") or 0)
    except (TypeError, ValueError, OverflowError):
        last_compact = 0
    if last_compact > 0:
        points.append(last_compact)
    try:
        limit = int(catalog_limit or 0)
    except (TypeError, ValueError, OverflowError):
        limit = 0
    if limit > 0:
        points.append(limit)
    return min(points) if points else 0


def _in_post_compact_grace(rec: dict, now: datetime) -> bool:
    """是否处于「刚压缩完」宽限期（POST_COMPACT_GRACE_SECONDS 内）。"""
    raw = rec.get("post_compact")
    if not raw:
        return False
    try:
        pc_at = datetime.fromisoformat(raw)
    except (TypeError, ValueError):
        return False
    if pc_at.tzinfo is None:
        pc_at = pc_at.replace(tzinfo=timezone.utc)
    delta = (now - pc_at).total_seconds()
    # 负值（时钟回拨/被写入未来时间）不算宽限，否则提醒会被永久抑制
    return 0 <= delta < POST_COMPACT_GRACE_SECONDS


def _threshold_cap(rec: dict, config: dict, model: str = "",
                   catalog_limit: int | None = None) -> int:
    """阈值封顶 = 当前压缩线 × 0.9（压缩线 = min(最近压缩点, 目录限制)）。

    两者都读不到 → 0（不封顶，退回窗口×ratio）。
    """
    limit = (catalog_limit if catalog_limit is not None
             else _catalog_auto_compact_limit(config, model))
    point = _compact_point(rec, limit)
    if point <= 0:
        return 0
    cap = int(point * COMPACT_CAP_RATIO)
    return cap if cap > 0 else 0


def _inrun_check(config: dict, session_id: str,
                 transcript: str | None,
                 payload_tokens: int | None = None,
                 event: str = "PostModelRequest",
                 model: str = "") -> int:
    """PostModelRequest（async）运行中阈值检查。

    只做一件事：token 达到交接阈值且不在冷却 → 弹一次系统弹窗。
    **绝不 print 任何东西**——Codex 把 hook 的 stdout 注入模型上下文，
    多一行就多一份 token。所有消息走 native_notify（进程内 MessageBox，
    不经过模型）。失败一律静默 exit 0。

    payload_tokens：PostModelRequest payload 的 token_usage.input_tokens，
    即本次模型请求的上下文大小。有就用它（不读 rollout、不存在旧值/竞态
    问题）；没有（或 <=0）才退回读 rollout。
    """
    try:
        if not config.get("enabled", True):
            return 0
        has_payload = bool(payload_tokens and payload_tokens > 0)
        if not transcript and not has_payload:
            return 0
        # state.json 存在但解析失败（坏文件）：没有可靠的节流/冷却依据，
        # 宁可这次不弹（否则每次工具调用都会重新弹一次 MessageBox）。
        try:
            sp = Path(config["handoff_root"]) / "state.json"
            if sp.exists():
                json.loads(sp.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError):
            return 0
        state = lib.read_state(config)
        rec = (state.get("sessions") or {}).get(session_id) or {}
        if rec.get("handoff_at"):
            return 0  # 已交接：不再打扰
        now = datetime.now(timezone.utc)
        try:
            gap = float(config.get("inrun_check_seconds", INRUN_CHECK_SECONDS))
        except (TypeError, ValueError):
            gap = float(INRUN_CHECK_SECONDS)
        raw = rec.get("last_inrun_check")
        if raw:
            try:
                last = datetime.fromisoformat(raw)
                if last.tzinfo is None:
                    last = last.replace(tzinfo=timezone.utc)
                if (now - last).total_seconds() < gap:
                    return 0  # 节流：还没到下次检查时间
            except (TypeError, ValueError):
                pass

        tail = lib.read_rollout_tail(transcript, tail_bytes=INRUN_TAIL_BYTES)
        if payload_tokens and payload_tokens > 0:
            # PostModelRequest payload 的 token_usage.input_tokens：本次模型
            # 请求的上下文大小。最准也最省（不解析 rollout，且不存在读旧值/
            # 竞态问题）。
            tokens, source = int(payload_tokens), "payload"
        else:
            # 快路径：只读尾部 256KB。尾部找不到结构化 usage 时 estimate_tokens
            # 会落到字符启发式（source="estimate"，严重低估）——必须退回全量
            # 12MB 重算（0.45s），绝不能拿估算值当结果。
            tokens, source = lib.estimate_tokens(transcript,
                                                 tail_bytes=INRUN_TAIL_BYTES)
            if tokens <= 0 or source == "estimate":
                tokens, source = lib.estimate_tokens(transcript)
                tail = lib.read_rollout_tail(transcript)
        window = lib.read_model_context_window(tail)
        if window <= 0 and tail:
            # 尾部被大段输出挤出 context_window 时退回全量读一次，别退回
            # 配置里的旧窗口（换大窗口模型会把阈值压低）
            tail = lib.read_rollout_tail(transcript)
            window = lib.read_model_context_window(tail)
        if window > 0:
            config = dict(config, context_window_tokens=window)

        threshold = lib.effective_threshold(config)
        catalog_limit = _catalog_auto_compact_limit(config, model)
        threshold_cap = _threshold_cap(rec, config, model,
                                       catalog_limit=catalog_limit)
        compact_point = _compact_point(rec, catalog_limit)
        level = lib.classify(tokens, config, threshold_cap=threshold_cap)
        if threshold_cap and threshold_cap < threshold:
            threshold = threshold_cap

        pending_log = ""
        popup_due = False
        with lib.state_transaction(config) as st:
            r = st.setdefault("sessions", {}).setdefault(session_id, {})
            r["last_inrun_check"] = now.isoformat()
            # post_compact 必须在锁内基于 r 判断：锁外读的 rec 可能落后于
            # 并发 PreCompact（它刚写入标记并清了冷却）→ 误弹（12-27 复核）。
            in_post_compact = _in_post_compact_grace(r, now)
            if in_post_compact and level == lib.LEVEL_THRESHOLD:
                # 压缩摘要请求带着压缩前的大 input_tokens：跳过，别刚压完
                # 又弹一次。等压缩后的正常小 token 请求来清掉标记。
                pending_log = (
                    f"{event} session={session_id} tokens={tokens} "
                    f"threshold={threshold} source={source} "
                    f"inrun-skip-postcompact")
            else:
                # 只在 QUIET（真正压缩后的小上下文）或标记过期时清标记；
                # 压缩摘要请求可能落在 warn 区，不能把它当"压缩已结束"。
                if r.get("post_compact") and (
                        not in_post_compact or level == lib.LEVEL_QUIET):
                    r.pop("post_compact", None)
                if (config.get("hard_block") and level == lib.LEVEL_THRESHOLD
                        and not r.get("handoff_at")):
                    # 与 UserPromptSubmit 的硬提醒共用同一冷却（hard_paused_at）：
                    # 刚在消息轮弹过窗 → 这里不会重复弹
                    popup_due = lib.should_hard_pause(st, session_id, config)
                    if popup_due:
                        lib.mark_hard_paused(st, session_id)
                    pending_log = (
                        f"inrun-pause session={session_id} tokens={tokens} "
                        f"threshold={threshold} source={source} popup="
                        f"{'yes' if popup_due else 'cooldown'}")
                else:
                    pending_log = (
                        f"{event} session={session_id} tokens={tokens} "
                        f"level={level} threshold={threshold} source={source} "
                        f"inrun-check")

        log(config, pending_log)
        if popup_due:
            thread_name = lib.read_thread_name(session_id)
            notify(config,
                   f"{lib.usage_line(tokens, config, threshold_cap, compact_point)}\n\n"
                   f"运行中检测：上下文已达交接阈值。\n\n"
                   f"建议这样交接：\n"
                   f"  1. 停止当前任务\n"
                   f"  2. 发送「交接」或 hand off\n"
                   f"     生成交接文档\n"
                   f"  3. 新开会话，贴接手提示继续\n\n"
                   f"点「确定」不影响当前任务。\n\n"
                   f"Context reached the {threshold:,} handoff threshold "
                   f"(now {tokens:,}) during a run.\n"
                   f"To hand off: stop the task, send \"hand off\" (or 交接) "
                   f"to write the document, then start a new session with the "
                   f"handoff prompt.\n"
                   f"Click OK to keep the task running.",
                   session_id, thread_name)
        return 0
    except Exception:
        return 0


def main() -> int:
    _force_utf8_streams()
    try:
        payload, raw = read_stdin()
        # 显式指定的配置路径不存在时会静默回落到 ~/.codex/codex-handoff.json，
        # 测试/临时环境很容易因此误用真实配置（notify=true 就真的弹框了，
        # 2026-10-30 踩过）。这里只提示，不改变回落行为。
        env_cfg = os.environ.get("CODEX_HANDOFF_CONFIG")
        if env_cfg and not Path(os.path.expanduser(env_cfg)).is_file():
            print(f"[codex-context-handoff] CODEX_HANDOFF_CONFIG 指向的文件"
                  f"不存在，已回落到默认配置：{env_cfg}", file=sys.stderr)
        config = lib.load_config()

        event = payload.get("hook_event_name", "UserPromptSubmit")
        session_id = str(payload.get("session_id") or "")
        transcript = payload.get("transcript_path")
        model = str(payload.get("model") or "")

        # payload 偶尔不带 session_id（日志里出现过 5 次 session=unknown）。
        # 先尝试从 transcript 文件名反推——rollout 命名里本来就嵌着 uuid。
        # 必须在 find_rollout_by_session 之前做：否则拿不到 id 就定位不到
        # 「会话级」文件，只能读 payload 给的小文件（实测差 3 倍）。
        if not session_id:
            session_id = lib.session_id_from_rollout(transcript)

        # 优先按 session_id 定位会话级 rollout：payload 的 transcript_path
        # 可能指向更小的「聊天级」文件（实测 119k vs 会话级 396k），
        # 读错文件会严重漏报。
        by_session = lib.find_rollout_by_session(session_id)
        if by_session:
            transcript = by_session
        elif not transcript:
            transcript = lib.newest_rollout()

        # 彻底拿不到 id 才退回 "unknown"（实践中极少见：文件名里就有 uuid）
        session_id = session_id or "unknown"

        # ---- PostModelRequest：运行中检查（async）----
        # 走单独的快路径：节流 + 只弹窗不输出（不增加 token）。
        # 必须在通用状态机之前分流：那个状态机会 print 注入文案。
        # PostToolUse 保留兼容（旧 hooks.json 里可能还有）。
        if event in ("PostModelRequest", "PostToolUse"):
            payload_tokens = None
            usage = payload.get("token_usage")
            if isinstance(usage, dict):
                try:
                    value = int(usage.get("input_tokens") or 0)
                    payload_tokens = value if value > 0 else None
                except (TypeError, ValueError, OverflowError):
                    payload_tokens = None
            return _inrun_check(config, session_id, transcript,
                                payload_tokens=payload_tokens, event=event,
                                model=model)

        tokens, source = lib.estimate_tokens(transcript)
        # Codex 的 rollout 里带 model_context_window（当前模型的真实窗口），
        # 优先用它——换模型后不必再手改配置（手填的 258k 曾让 475K 模型
        # 在 44% 就被提醒）。配置里的值只作为读不到时的兜底。
        tail_text = lib.read_rollout_tail(transcript)
        window = lib.read_model_context_window(tail_text)
        if window > 0:
            config = dict(config, context_window_tokens=window)

        # 侧栏上的会话名（如「工作会话」），弹窗标题用；取不到就是空串
        thread_name = lib.read_thread_name(session_id)

        # 所有对 state 的读-改-写都在同一把进程锁内完成；
        # notify/print/log 一律先记账、出锁后再执行（ctypes MessageBox
        # 会阻塞到用户点确定，绝不能占着锁）
        pending_log = ""
        pending_print = ""
        pending_notify = None

        # 目录 JSON 是 420KB 的磁盘 I/O：必须在进入状态锁之前读，
        # state_transaction 块内只允许纯内存操作（锁的契约）。
        catalog_limit = _catalog_auto_compact_limit(config, model)
        now = datetime.now(timezone.utc)

        with lib.state_transaction(config) as state:
            rec = state.setdefault("sessions", {}).setdefault(session_id, {})
            threshold = lib.effective_threshold(config)

            # 实测压缩点封顶（2026-10-31 教训）：标称 876K 窗口的模型实际在
            # 212K 就压缩了——Codex 的自动压缩并不跟随标称窗口，875900×0.75
            # 的阈值画到了永远到不了的高度，提醒完全失效。上次实测压缩点
            # × 0.9 才是可靠上限。
            threshold_cap = _threshold_cap(rec, config, model,
                                           catalog_limit=catalog_limit)
            compact_point = _compact_point(rec, catalog_limit)
            # cap 必须传给 classify：它才是真正决定提醒与否的判断，
            # 局部变量 threshold 只进日志和文案（审核抓到的失效 bug）
            level = lib.classify(tokens, config, threshold_cap=threshold_cap)
            if threshold_cap and threshold_cap < threshold:
                threshold = threshold_cap

            # 刚压缩完的宽限期判断（与 PostModelRequest 路径同一套标记）。
            # 2026-12-28 实测：压缩摘要请求的 token_count 会短暂留在
            # rollout 里（246,117），UserPromptSubmit 读到它会在压缩后
            # 立刻硬弹一次；同样要跳过。标记只由 QUIET 请求或过期清掉。
            pc_grace = _in_post_compact_grace(rec, now)
            if rec.get("post_compact") and (not pc_grace
                                            or level == lib.LEVEL_QUIET):
                rec.pop("post_compact", None)

            if event == "PreCompact":
                # Last line of defence: compaction is about to destroy context.
                # Context injection only — never a blocking box here.
                handed_off = bool(rec.get("handoff_at"))
                # ① 记录最近一次实测压缩点（每次覆盖）。2026-12-25 教训：
                # 旧代码只在 tokens 更大时才写，12-23 的 339,113 粘住了；
                # 12-25 模型目录把 auto_compact 线改到 272K、实际 267,908
                # 就压，封顶还是 305,201 → 比压缩点还高，提醒永远等不到。
                if tokens > 0:
                    rec["last_compact_tokens"] = tokens
                # ①b 刚压缩：压缩摘要请求的 PostModelRequest 不计阈值
                rec["post_compact"] = datetime.now(timezone.utc).isoformat()
                # ② 压缩即失忆：上下文马上被销毁，交接标记与冷却全部失效
                rec.pop("handoff_at", None)
                rec.pop("handoff_tokens", None)
                rec.pop("hard_paused_at", None)
                rec["last_level"] = lib.LEVEL_QUIET
                rec.pop("last_notified", None)
                # writes 计数清零：压缩摘要会引用历史工具调用
                rec.pop("handoff_writes", None)
                if not handed_off and config.get("enabled", True):
                    pending_print = lib.precompact_message(tokens, config, threshold_cap,
                                                       compact_point)
                pending_log = (
                    f"PreCompact session={session_id} tokens={tokens} "
                    f"source={source} handed_off={handed_off} "
                    f"last_compact_tokens={rec.get('last_compact_tokens', 0)} "
                    f"state-reset=1")

            else:  # ---------------- UserPromptSubmit ----------------
                # auto-detect a completed handoff: count WRITE actions that
                # produced a handoff document.
                writes = lib.count_handoff_writes(tail_text)
                if writes > int(rec.get("handoff_writes", 0)):
                    rec["handoff_writes"] = writes
                    rec["handoff_tokens"] = tokens
                    lib.mark_handoff(state, session_id)
                    pending_log = (
                        f"handoff-detected session={session_id} "
                        f"tokens={tokens} writes={writes}")

                # a handoff is not a permanent mute
                if not pending_log and rec.get("handoff_at") and threshold > 0:
                    base = rec.get("handoff_tokens")
                    reopen_at = (int(base) + threshold * 0.2) if base \
                        else threshold * float(
                            config.get("handoff_reopen_ratio", 1.2))
                    if tokens >= reopen_at:
                        rec.pop("handoff_at", None)
                        rec.pop("handoff_tokens", None)
                        pending_log = (
                            f"handoff-reopen session={session_id} "
                            f"tokens={tokens} reopen_at={int(reopen_at)}")

                handoff_intent = lib.is_handoff_intent(
                    lib.extract_prompt_text(payload), raw)
                if handoff_intent:
                    pending_log = (f"handoff-intent session={session_id} "
                                   f"tokens={tokens} level={level} (suppressed)")

                elif pc_grace and level in (lib.LEVEL_THRESHOLD,
                                            lib.LEVEL_WARN):
                    # 压缩摘要请求留下的陈旧高 token：跳过弹窗与硬暂停
                    # 注入（warn 也跳过，避免压缩后立刻弹软提醒），
                    # 等 QUIET 请求或过期清标记。
                    pending_log = (
                        f"postcompact-skip session={session_id} "
                        f"tokens={tokens} threshold={threshold} "
                        f"source={source}")

                elif (config.get("hard_block")
                      and level == lib.LEVEL_THRESHOLD
                      and config.get("enabled", True)
                      and not rec.get("handoff_at")):
                    # 硬提醒：冷却期内仍注入文字，但不再弹框
                    pause_due = lib.should_hard_pause(state, session_id, config)
                    label = lib.session_label(config, session_id, thread_name)
                    # 冷却打点在事务内完成（出锁前已落盘）——ctypes
                    # MessageBox 阻塞到用户点确定，hook 60s 超时会被杀掉
                    if pause_due:
                        lib.mark_hard_paused(state, session_id)
                    pending_log = (
                        f"hard-pause session={session_id} name={label!r} "
                        f"tokens={tokens} threshold={threshold} "
                        f"source={source} popup="
                        f"{'yes' if pause_due else 'cooldown'}")
                    pending_print = lib.hard_pause_message(tokens, config, threshold_cap,
                                                            compact_point)
                    if pause_due:
                        pending_notify = (
                            f"{lib.usage_line(tokens, config, threshold_cap, compact_point)}\n\n"
                            f"已达交接阈值。\n\n"
                            f"建议这样交接：\n"
                            f"  1. 发送「交接」或 hand off\n"
                            f"     生成交接文档\n"
                            f"  2. 新开会话，贴接手提示继续\n\n"
                            f"点「确定」只是关窗；回复「继续」继续。\n\n"
                            f"Reached the {threshold:,} handoff threshold "
                            f"(now {tokens:,}).\n"
                            f"To hand off: send \"hand off\" (or 交接) to write "
                            f"the document, then start a new session with the "
                            f"handoff prompt.\n"
                            f"Click OK to dismiss; reply \"continue\" to keep "
                            f"working.")

                elif (not rec.get("handoff_at")
                      and lib.should_notify(state, session_id, level, config)):
                    if level == lib.LEVEL_THRESHOLD:
                        pending_print = lib.threshold_message(tokens, config, threshold_cap,
                                                          compact_point)
                        pending_notify = (
                            f"{lib.usage_line(tokens, config, threshold_cap, compact_point)}\n\n"
                            f"已达交接阈值，建议尽快交接。\n\n"
                            f"建议这样交接：\n"
                            f"  1. 等本轮生成交接文档\n"
                            f"     没生成就发「交接」或 hand off\n"
                            f"  2. 新开会话，贴接手提示继续\n\n"
                            f"点「确定」可继续当前工作。\n\n"
                            f"Reached the {threshold:,} handoff threshold "
                            f"(now {tokens:,}).\n"
                            f"To hand off: let this reply write the document "
                            f"(or send \"hand off\"), then start a new session "
                            f"with the handoff prompt.\n"
                            f"Click OK to continue.")
                    elif level == lib.LEVEL_WARN:
                        pending_print = lib.warn_message(tokens, config, threshold_cap,
                                                     compact_point)
                    lib.mark_notified(state, session_id, level)
                    pending_log = (f"{event} session={session_id} "
                                   f"tokens={tokens} level={level} "
                                   f"source={source} notified")

                if not pending_log:
                    # quiet run: always log one line, so diagnosis never has
                    # to guess whether the hook ran at all
                    pending_log = (f"{event} session={session_id} "
                                   f"tokens={tokens} level={level} "
                                   f"threshold={threshold} quiet")

        # ---- 锁外 emit：写回已由事务 finally 完成 ----
        log(config, pending_log)
        if pending_print:
            print(pending_print)
            sys.stdout.flush()
        if pending_notify is not None:
            notify(config, pending_notify, session_id, thread_name)
        return 0
    except Exception as exc:  # fail-open: a broken hook must never break Codex
        try:
            print(f"[codex-context-handoff] hook error (ignored): {exc}",
                  file=sys.stderr)
        except Exception:
            pass
        return 0


if __name__ == "__main__":
    sys.exit(main())
