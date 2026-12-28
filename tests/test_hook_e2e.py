"""End-to-end test of context_check.py with a fake rollout + fake stdin.

Run:  python3 -m unittest discover -s tests -v
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent / "plugins" / "codex-context-handoff"
HOOK = ROOT / "scripts" / "context_check.py"


def make_rollout(path: Path, context_tokens: int) -> None:
    """Fake rollout whose latest per-call usage reports context_tokens."""
    path.write_text(json.dumps({
        "type": "token_count",
        "info": {"total_token_usage": {"total_tokens": context_tokens * 50}},
        "usage": {"input_tokens": context_tokens, "output_tokens": 50},
    }) + "\n", encoding="utf-8")


class HookE2ETest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        td = Path(self.tmp.name)
        self.rollout = td / "rollout.jsonl"
        self.state_root = td / "handoffs"
        self.config = td / "config.json"
        self.config.write_text(json.dumps({
            "enabled": True,
            "threshold_tokens": 1000,      # small threshold for the test
            "warn_ratio": 0.8,
            "cooldown_minutes": 10,
            "notify": False,               # never spawn real toasts in tests
            "handoff_root": str(self.state_root),
        }), encoding="utf-8")
        self.env = dict(os.environ)
        self.env["HANDOFF_NO_POPUP"] = "1"  # 测试不弹真框（避免卡等用户点确定）
        self.env["CODEX_HANDOFF_CONFIG"] = str(self.config)
        self.env["CODEX_HOME"] = str(td / "codex-home")  # 隔离真实模型目录

    def tearDown(self):
        self.tmp.cleanup()

    def run_hook(self, payload: dict) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(HOOK)],
            input=json.dumps(payload), capture_output=True, text=True,
            env=self.env, timeout=60,
        )

    def payload(self, event="UserPromptSubmit"):
        return {"session_id": "sess-test-0001", "cwd": os.getcwd(),
                "hook_event_name": event,
                "transcript_path": str(self.rollout), "model": "gpt-test"}

    def test_rollout_window_overrides_stale_config(self):
        """field regression：配置里手填 258k，实际模型 475k，曾在 44% 就误报。

        rollout 里的 model_context_window 才是真相，必须覆盖配置值。
        """
        make_rollout(self.rollout, 216000)  # 45% of 475k
        self.config.write_text(json.dumps({
            "enabled": True,
            "threshold_tokens": 200000,
            "context_window_tokens": 258000,   # stale, would fire at 193.5k
            "warn_ratio": 0.8,
            "notify": False,
            "handoff_root": str(self.state_root),
        }), encoding="utf-8")
        with open(self.rollout, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"payload": {
                "type": "token_count",
                "info": {"model_context_window": 475000}}}) + "\n")
        proc = self.run_hook(self.payload())
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout.strip(), "")  # quiet: 216k < 356.25k

    def test_below_threshold_silent(self):
        make_rollout(self.rollout, 500)
        proc = self.run_hook(self.payload())
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout.strip(), "")

    def test_warn_level_emits_message(self):
        make_rollout(self.rollout, 850)  # 85% of 1000
        proc = self.run_hook(self.payload())
        self.assertEqual(proc.returncode, 0)
        self.assertIn("hand off", proc.stdout)

    def test_messages_use_capped_threshold(self):
        """12-25 审核 major：目录 auto_compact 封顶生效时，注入文案的阈值
        必须是封顶后的数字（2,430），不能仍打印窗口×ratio 的 75,000。"""
        cfg = json.loads(self.config.read_text(encoding="utf-8"))
        cfg.update({"context_window_tokens": 100000,
                    "auto_compact_token_limit": 2700})
        self.config.write_text(json.dumps(cfg), encoding="utf-8")
        make_rollout(self.rollout, 2500)  # cap=2430 < 窗口阈值 75000
        proc = self.run_hook(self.payload())
        self.assertEqual(proc.returncode, 0)
        self.assertIn("2,430", proc.stdout)
        self.assertNotIn("75,000", proc.stdout)
        self.assertIn("压缩线 2,700", proc.stdout)
        self.assertNotIn("窗口 100,000", proc.stdout)

    def test_threshold_triggers_instruction(self):
        make_rollout(self.rollout, 1500)
        proc = self.run_hook(self.payload())
        self.assertEqual(proc.returncode, 0)
        self.assertIn("handoff threshold", proc.stdout)
        self.assertIn("codex-handoff", proc.stdout)

    def test_cooldown(self):
        make_rollout(self.rollout, 1500)
        p1 = self.run_hook(self.payload())
        p2 = self.run_hook(self.payload())
        self.assertIn("threshold", p1.stdout)
        self.assertEqual(p2.stdout.strip(), "")  # cooldown suppresses repeat

    def test_precompact_last_resort(self):
        make_rollout(self.rollout, 1500)
        proc = self.run_hook(self.payload(event="PreCompact"))
        self.assertEqual(proc.returncode, 0)
        self.assertIn("自动压缩", proc.stdout)
        self.assertIn("Auto-compact imminent", proc.stdout)
        self.assertIn("dump", proc.stdout)

    def test_precompact_silent_after_handoff(self):
        make_rollout(self.rollout, 1500)
        state = {"sessions": {"sess-test-0001": {"handoff_at": "2026-10-20T10:00:00"}}}
        (self.state_root).mkdir(parents=True, exist_ok=True)
        (self.state_root / "state.json").write_text(json.dumps(state))
        proc = self.run_hook(self.payload(event="PreCompact"))
        self.assertEqual(proc.stdout.strip(), "")

    def test_fail_open_on_garbage_stdin(self):
        proc = subprocess.run(
            [sys.executable, str(HOOK)],
            input="not json at all", capture_output=True, text=True,
            env=self.env, timeout=60)
        self.assertEqual(proc.returncode, 0)  # never breaks Codex


class HardPauseE2ETest(unittest.TestCase):
    """hard_block=true: every over-threshold message gets the
    relay-and-pause injection (exit 0 — never an invisible exit-2 block).
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        td = Path(self.tmp.name)
        self.rollout = td / "rollout.jsonl"
        self.state_root = td / "handoffs"
        self.config = td / "config.json"
        self.config.write_text(json.dumps({
            "enabled": True,
            "threshold_tokens": 1000,
            "warn_ratio": 0.8,
            "cooldown_minutes": 10,
            "hard_block": True,
            "notify": False,
            "handoff_root": str(self.state_root),
        }), encoding="utf-8")
        self.env = dict(os.environ)
        self.env["HANDOFF_NO_POPUP"] = "1"  # 测试不弹真框（避免卡等用户点确定）
        self.env["CODEX_HANDOFF_CONFIG"] = str(self.config)

    def tearDown(self):
        self.tmp.cleanup()

    def run_hook(self, payload: dict) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(HOOK)],
            input=json.dumps(payload), capture_output=True, text=True,
            env=self.env, timeout=60,
        )

    def payload(self, prompt=None, event="UserPromptSubmit"):
        data = {"session_id": "sess-hard-0001", "cwd": os.getcwd(),
                "hook_event_name": event,
                "transcript_path": str(self.rollout), "model": "gpt-test"}
        if prompt is not None:
            data["prompt"] = prompt
        return data

    def test_pause_injected_at_threshold(self):
        make_rollout(self.rollout, 1500)
        proc = self.run_hook(self.payload(prompt="继续改支付回调"))
        self.assertEqual(proc.returncode, 0)  # never blocks
        self.assertIn("交接阈值", proc.stdout)
        self.assertIn("hand off", proc.stdout)
        self.assertIn("说完等待", proc.stdout)

    def test_pause_injected_every_message(self):
        make_rollout(self.rollout, 1500)
        p1 = self.run_hook(self.payload(prompt="do something"))
        p2 = self.run_hook(self.payload(prompt="and another thing"))
        self.assertEqual(p1.returncode, 0)
        self.assertEqual(p2.returncode, 0)
        self.assertIn("交接阈值", p1.stdout)
        self.assertIn("交接阈值", p2.stdout)

    def test_handoff_suppresses_pause(self):
        make_rollout(self.rollout, 1500)
        state = {"sessions": {"sess-hard-0001":
                              {"handoff_at": "2026-10-21T10:00:00"}}}
        (self.state_root).mkdir(parents=True, exist_ok=True)
        (self.state_root / "state.json").write_text(json.dumps(state))
        proc = self.run_hook(self.payload(prompt="do something"))
        self.assertEqual(proc.returncode, 0)
        self.assertNotIn("HARD PAUSE", proc.stdout)

    def test_precompact_still_soft(self):
        make_rollout(self.rollout, 1500)
        proc = self.run_hook(self.payload(event="PreCompact"))
        self.assertEqual(proc.returncode, 0)
        self.assertIn("自动压缩", proc.stdout)

    def test_handoff_intent_message_is_not_nagged(self):
        """Asking for a handoff must never trigger the box/injection —
        the hook runs before the model sees the message."""
        make_rollout(self.rollout, 1500)
        for prompt in ("hand off", "交接一下", "保存进度"):
            proc = self.run_hook(self.payload(prompt=prompt))
            self.assertEqual(proc.returncode, 0, prompt)
            self.assertEqual(proc.stdout.strip(), "", prompt)

    def test_completed_handoff_stops_nagging(self):
        """A rollout that proves the handoff doc was written marks the
        session handed-off; no more pause injections."""
        make_rollout(self.rollout, 1500)
        with open(self.rollout, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "type": "response_item",
                "payload": {"type": "custom_tool_call", "name": "apply_patch",
                            "input": "*** Add File: docs/CODEX_HANDOFF.md"}}
            ) + "\n")
        proc = self.run_hook(self.payload(prompt="继续干别的"))
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout.strip(), "")
        state = json.loads((self.state_root / "state.json")
                           .read_text(encoding="utf-8"))
        self.assertIn("handoff_at",
                      state["sessions"]["sess-hard-0001"])

    def test_memory_index_mention_does_not_mute(self):
        """Field regression: a memory-index line mentioning the filename
        silently muted the session for a whole day."""
        make_rollout(self.rollout, 1500)
        with open(self.rollout, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"content": "- memory: `codex-handoff`, "
                                            "`CODEX_HANDOFF.md`"}) + "\n")
        proc = self.run_hook(self.payload(prompt="我们出的题目是纯coding类吗"))
        self.assertEqual(proc.returncode, 0)
        self.assertIn("交接阈值", proc.stdout)  # still nags

    def test_reopen_after_growth(self):
        """A handoff is not a permanent mute: past 1.2x the threshold the
        session starts being nagged again."""
        make_rollout(self.rollout, 1500)  # 1.5x of 1000
        state = {"sessions": {"sess-hard-0001":
                              {"handoff_at": "2026-10-23T00:00:00",
                               "handoff_writes": 0}}}
        (self.state_root).mkdir(parents=True, exist_ok=True)
        (self.state_root / "state.json").write_text(json.dumps(state))
        proc = self.run_hook(self.payload(prompt="继续干活"))
        self.assertEqual(proc.returncode, 0)
        self.assertIn("交接阈值", proc.stdout)  # reopened
        after = json.loads((self.state_root / "state.json")
                           .read_text(encoding="utf-8"))
        self.assertNotIn("handoff_at", after["sessions"]["sess-hard-0001"])

    def test_below_threshold_silent(self):
        make_rollout(self.rollout, 500)
        proc = self.run_hook(self.payload(prompt="do something"))
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout.strip(), "")


class HardPauseCooldownE2ETest(unittest.TestCase):
    """B：冷却窗口内连发多条消息，仍只弹一次。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        td = Path(self.tmp.name)
        self.rollout = td / "rollout.jsonl"
        self.state_root = td / "handoffs"
        self.config = td / "config.json"
        self.config.write_text(json.dumps({
            "enabled": True,
            "threshold_tokens": 1000,
            "hard_block": True,
            "hard_block_cooldown_minutes": 30,
            "notify": False,
            "handoff_root": str(self.state_root),
        }), encoding="utf-8")
        self.env = dict(os.environ)
        self.env["HANDOFF_NO_POPUP"] = "1"  # 测试不弹真框（避免卡等用户点确定）
        self.env["CODEX_HANDOFF_CONFIG"] = str(self.config)

    def tearDown(self):
        self.tmp.cleanup()

    def run_hook(self, payload):
        return subprocess.run(
            [sys.executable, str(HOOK)],
            input=json.dumps(payload), capture_output=True, text=True,
            env=self.env, timeout=60)

    def payload(self, prompt="继续"):
        return {"session_id": "cooldown-0001", "cwd": os.getcwd(),
                "hook_event_name": "UserPromptSubmit",
                "transcript_path": str(self.rollout), "prompt": prompt}

    def test_first_fires_second_suppressed_keeps_injection(self):
        make_rollout(self.rollout, 1500)
        p1 = self.run_hook(self.payload())
        p2 = self.run_hook(self.payload())
        self.assertEqual(p1.returncode, 0)
        self.assertEqual(p2.returncode, 0)
        # 两条都仍注入文字提醒（模型会转述）
        self.assertIn("交接阈值", p1.stdout)
        self.assertIn("交接阈值", p2.stdout)
        # 冷却真的生效：日志里第一次 popup=yes、第二次 popup=cooldown。
        # 只断言 state 有过 hard_paused_at 是假绿——设成 0（每条都弹）
        # 也照样通过。
        log_text = (self.state_root / "hook.log").read_text(encoding="utf-8")
        self.assertEqual(log_text.count("popup=yes"), 1, log_text)
        self.assertEqual(log_text.count("popup=cooldown"), 1, log_text)

    def test_state_written_on_first_fire(self):
        """第一次就该落盘 hard_paused_at（打点在阻塞弹框之前，所以即便
        用户不点框、hook 被超时杀掉，冷却也已经生效）。"""
        make_rollout(self.rollout, 1500)
        self.run_hook(self.payload())
        state = json.loads((self.state_root / "state.json")
                           .read_text(encoding="utf-8"))
        self.assertIn("hard_paused_at",
                      state["sessions"]["cooldown-0001"])


class PostCompactAmnesiaE2ETest(unittest.TestCase):
    """2026-10-31 回归：会话交接过一次后，Codex 多次自动压缩（标称 876K
    窗口实测 212K 就压），旧的 handoff_at 让所有提醒连同压缩前最后防线
    全部静音；窗口×0.75 的阈值画到永远到不了的高度。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        td = Path(self.tmp.name)
        self.rollout = td / "rollout.jsonl"
        self.state_root = td / "handoffs"
        self.config = td / "config.json"
        self.config.write_text(json.dumps({
            "enabled": True,
            "threshold_tokens": 1000,
            "hard_block": True,
            "hard_block_cooldown_minutes": 30,
            "notify": False,
            "handoff_root": str(self.state_root),
        }), encoding="utf-8")
        self.env = dict(os.environ)
        self.env["HANDOFF_NO_POPUP"] = "1"  # 测试不弹真框（避免卡等用户点确定）
        self.env["CODEX_HANDOFF_CONFIG"] = str(self.config)

    def tearDown(self):
        self.tmp.cleanup()

    def run_hook(self, payload):
        return subprocess.run(
            [sys.executable, str(HOOK)],
            input=json.dumps(payload), capture_output=True, text=True,
            env=self.env, timeout=60)

    def payload(self, prompt="继续", event="UserPromptSubmit"):
        return {"session_id": "amnesia-0001", "cwd": os.getcwd(),
                "hook_event_name": event,
                "transcript_path": str(self.rollout), "prompt": prompt}

    def _seed_handed_off(self):
        """模拟：交接完成，随后被压缩。"""
        (self.state_root).mkdir(parents=True, exist_ok=True)
        (self.state_root / "state.json").write_text(json.dumps(
            {"sessions": {"amnesia-0001": {
                "handoff_at": "2026-10-31T01:12:37",
                "handoff_tokens": 900,
                "handoff_writes": 12,
                "hard_paused_at": "2026-10-30T04:27:57",
                "last_level": "threshold"}}}), encoding="utf-8")

    def test_precompact_resets_handoff_mute(self):
        """压缩时清除交接静音：PreCompact 必须注入提醒（旧代码
        handed_off=True 直接静音），state 里的 handoff_at 必须消失。"""
        self._seed_handed_off()
        make_rollout(self.rollout, 1500)
        proc = self.run_hook(self.payload(event="PreCompact"))
        self.assertEqual(proc.returncode, 0)
        log_text = (self.state_root / "hook.log").read_text(encoding="utf-8")
        # 最后防线不再被静音：PreCompact 注入了提醒（seed 里带 handoff_at）
        self.assertIn("handed_off=True", log_text)
        self.assertIn("state-reset=1", log_text)
        state = json.loads((self.state_root / "state.json")
                           .read_text(encoding="utf-8"))
        rec = state["sessions"]["amnesia-0001"]
        self.assertNotIn("handoff_at", rec)
        self.assertNotIn("handoff_writes", rec)
        self.assertNotIn("hard_paused_at", rec)
        self.assertIn("last_compact_tokens", rec)  # 实测压缩点已记录

    def test_precompact_sets_post_compact_marker(self):
        """PreCompact 必须写 post_compact 时间戳（压缩摘要请求的
        PostModelRequest 靠它被跳过）。"""
        self._seed_handed_off()
        make_rollout(self.rollout, 1200)
        self.run_hook(self.payload(event="PreCompact"))
        state = json.loads((self.state_root / "state.json")
                           .read_text(encoding="utf-8"))
        rec = state["sessions"]["amnesia-0001"]
        self.assertIn("post_compact", rec)

    def test_precompact_missing_transcript_does_not_crash(self):
        """transcript 缺失（tokens=0）时 PreCompact 不能因读
        rec['last_compact_tokens'] 抛 KeyError 丢掉日志和提醒。"""
        payload = self.payload(event="PreCompact")
        payload["transcript_path"] = str(Path(self.tmp.name) / "nope.jsonl")
        proc = self.run_hook(payload)
        self.assertEqual(proc.returncode, 0)
        self.assertNotIn("hook error", proc.stderr.lower())

    def test_precompact_overwrites_smaller_compact_point(self):
        """12-25 回归：历史压缩点比本次大时不能粘住旧的最大值。
        seed 旧值 339113，本次实际压缩 1200 → 必须覆盖成 1200。"""
        make_rollout(self.rollout, 1200)
        self._seed_handed_off()
        state_path = self.state_root / "state.json"
        st = json.loads(state_path.read_text(encoding="utf-8"))
        st["sessions"]["amnesia-0001"]["last_compact_tokens"] = 339113
        state_path.write_text(json.dumps(st), encoding="utf-8")
        proc = self.run_hook(self.payload(event="PreCompact"))
        self.assertEqual(proc.returncode, 0)
        state = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(
            state["sessions"]["amnesia-0001"]["last_compact_tokens"], 1200,
            "压缩点必须每次覆盖为最近一次的实际值，不能保留历史最大值")

    def test_last_compact_caps_threshold(self):
        """实测压缩点给阈值封顶：标称窗口虚高时（此会话 876K 标称、
        212K 实压），阈值取 min(窗口×ratio, 实压×0.9)。"""
        make_rollout(self.rollout, 1200)
        # 先跑一次 PreCompact 记录实测压缩点 1200（并清掉 handoff 静音）
        self._seed_handed_off()
        self.run_hook(self.payload(event="PreCompact"))
        # 记录实测压缩点 1200 → 封顶 1080。压缩后紧跟的陈旧高 token 会
        # 被 post_compact 宽限跳过（2026-12-28），先用一条 QUIET 请求清标记
        make_rollout(self.rollout, 300)
        self.run_hook(self.payload())
        # 之后上下文再涨过封顶 1080（rollout 1200）→ 必须提醒
        make_rollout(self.rollout, 1200)
        proc = self.run_hook(self.payload())
        self.assertEqual(proc.returncode, 0)
        self.assertIn("交接阈值", proc.stdout)
        log_text = (self.state_root / "hook.log").read_text(encoding="utf-8")
        self.assertIn("last_compact_tokens=1200", log_text)


class PostModelRequestInRunE2ETest(unittest.TestCase):
    """2026-12-23：PostModelRequest 运行中检查（async，只弹窗不输出）。

    背景：1201-21/12-23 实测，长自主运行里 token 越过阈值时只靠
    UserPromptSubmit + PostToolUse 仍会漏：前一次满程跑工具调用没有用户
    消息；后一次「最后一次回复请求」把上下文从 16.2 万翻倍到 33 万，之后
    直接 task_complete——没有工具调用，PostToolUse 一次都没来，直到用户
    发新消息触发压缩。PostModelRequest 每次模型请求后都会触发（payload
    的 token_usage.input_tokens 就是本次请求的上下文大小），覆盖这两处
    空窗。硬约束：这个 hook **绝不输出 stdout**（Codex 把 stdout 注入模型
    上下文 → 白烧 token），只走 native_notify 弹窗。
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        td = Path(self.tmp.name)
        self.rollout = td / "rollout.jsonl"
        self.state_root = td / "handoffs"
        self.config = td / "config.json"
        self.config.write_text(json.dumps({
            "enabled": True,
            "threshold_tokens": 1000,
            "warn_ratio": 0.8,
            "cooldown_minutes": 10,
            "hard_block": True,
            "notify": True,   # 走 notify 分支；HANDOFF_NO_POPUP 拦掉真弹窗
            "handoff_root": str(self.state_root),
        }), encoding="utf-8")
        self.env = dict(os.environ)
        self.env["HANDOFF_NO_POPUP"] = "1"
        self.env["CODEX_HANDOFF_CONFIG"] = str(self.config)
        self.env["CODEX_HOME"] = str(td / "codex-home")  # 隔离模型目录

    def tearDown(self):
        self.tmp.cleanup()

    def run_hook(self, payload):
        return subprocess.run(
            [sys.executable, str(HOOK)],
            input=json.dumps(payload), capture_output=True, text=True,
            env=self.env, timeout=60,
        )

    def payload(self, event="PostModelRequest", input_tokens=None):
        p = {"session_id": "sess-inrun-0001", "cwd": os.getcwd(),
             "hook_event_name": event,
             "transcript_path": str(self.rollout), "model": "gpt-test",
             "status": "completed", "error": None}
        if input_tokens is not None:
            p["token_usage"] = {"input_tokens": input_tokens}
        return p

    def _log(self):
        return (self.state_root / "hook.log").read_text(encoding="utf-8")

    def _state(self):
        return json.loads((self.state_root / "state.json")
                          .read_text(encoding="utf-8"))

    def test_inrun_popup_at_threshold_never_writes_stdout(self):
        """到阈值 → 弹窗；stdout 必须为空（空才不会增加 token）。"""
        make_rollout(self.rollout, 1500)
        proc = self.run_hook(self.payload())
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, "", "运行中检查绝不能输出 stdout（会增加 token）")
        log_text = self._log()
        self.assertIn("inrun-pause", log_text)
        self.assertIn("popup=yes", log_text)
        rec = self._state()["sessions"]["sess-inrun-0001"]
        self.assertIn("hard_paused_at", rec)
        self.assertIn("last_inrun_check", rec)

    def test_inrun_payload_token_usage_preferred_over_rollout(self):
        """payload 带的 token_usage.input_tokens 优先：即使 rollout 里
        还是旧的小值（竞态/还没落盘），也按 payload 判达阈值并弹窗。"""
        make_rollout(self.rollout, 500)            # rollout 低于阈值
        proc = self.run_hook(self.payload(input_tokens=1500))
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, "")
        log_text = self._log()
        self.assertIn("inrun-pause", log_text)
        self.assertIn("tokens=1500", log_text)
        self.assertIn("source=payload", log_text)
        self.assertIn("popup=yes", log_text)

    def test_inrun_zero_token_usage_falls_back_to_rollout(self):
        """token_usage 缺失/为 0（失败请求等）→ 回退读 rollout。"""
        make_rollout(self.rollout, 1500)
        proc = self.run_hook(self.payload(input_tokens=0))
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, "")
        log_text = self._log()
        self.assertIn("inrun-pause", log_text)
        self.assertIn("tokens=1500", log_text)
        self.assertIn("source=usage(input)", log_text)

    def test_inrun_invalid_token_usage_falls_back(self):
        """token_usage 字段类型不对（str/None）也不能把 hook 弄挂。"""
        make_rollout(self.rollout, 1500)
        p = self.payload()
        p["token_usage"] = {"input_tokens": "not-a-number"}
        proc = self.run_hook(p)
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, "")
        self.assertIn("inrun-pause", self._log())

    def test_inrun_log_marks_post_model_request(self):
        """低于阈值时日志仍写事件名 PostModelRequest，便于运维区分。"""
        make_rollout(self.rollout, 500)
        proc = self.run_hook(self.payload())
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, "")
        self.assertIn("PostModelRequest session=sess-inrun-0001", self._log())

    def test_inrun_below_threshold_logs_but_silent(self):
        make_rollout(self.rollout, 500)   # 低于 warn 线 800 → quiet
        proc = self.run_hook(self.payload())
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, "")
        log_text = self._log()
        self.assertIn("inrun-check", log_text)
        self.assertNotIn("inrun-pause", log_text)
        rec = self._state()["sessions"]["sess-inrun-0001"]
        self.assertNotIn("hard_paused_at", rec)

    def test_inrun_throttled_within_interval(self):
        """60 秒节流：刚检查过就再来一次 → 直接退出，不写日志。"""
        make_rollout(self.rollout, 1500)
        self.run_hook(self.payload())
        before = self._log().count("inrun-pause")
        self.assertEqual(before, 1)
        self.run_hook(self.payload())
        self.assertEqual(self._log().count("inrun-pause"), before,
                         "节流期内不应产生新的检查/日志")

    def test_inrun_uses_hard_pause_cooldown(self):
        """和 UserPromptSubmit 的硬提醒共用 hard_paused_at 冷却。"""
        make_rollout(self.rollout, 1500)
        self.run_hook(self.payload())   # 首次 → popup=yes，写入 hard_paused_at
        st = self._state()
        rec = st["sessions"]["sess-inrun-0001"]
        # 把节流时间戳拨到很久以前，但 hard_paused_at 保留（仍在冷却内）
        rec["last_inrun_check"] = "2020-01-01T00:00:00+00:00"
        (self.state_root / "state.json").write_text(json.dumps(st),
                                                    encoding="utf-8")
        proc = self.run_hook(self.payload())
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, "")
        self.assertIn("popup=cooldown", self._log())

    def test_inrun_tail_miss_falls_back_to_full_read(self):
        """尾部 256KB 里没有 token_count（后面跟着大段工具输出）时，
        不能拿字符估算（严重低估）当结果——必须回退全量 12MB 重算。"""
        make_rollout(self.rollout, 1500)
        # 追加 ~300KB 多行工具输出，把 token_count 挤出 256KB 尾窗
        filler = json.dumps({"type": "response_item", "payload": {
            "type": "function_call_output", "output": "x" * 1000}})
        with open(self.rollout, "a", encoding="utf-8") as fh:
            for _ in range(300):
                fh.write(filler + "\n")
        proc = self.run_hook(self.payload())
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, "")
        log_text = self._log()
        self.assertIn("inrun-pause", log_text)
        self.assertIn("tokens=1500", log_text)

    def test_inrun_payload_path_recovers_window_from_full_read(self):
        """走 payload token 时若 256KB 尾窗里找不到 model_context_window，
        也不能退回配置里的旧窗口（会把大窗口模型的阈值压低）。"""
        make_rollout(self.rollout, 1500)
        # token_count 带真实窗口 500000，再用大段输出把它挤出 256KB 尾窗
        with open(self.rollout, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "token_count", "info": {
                "model_context_window": 500000}}) + "\n")
            filler = json.dumps({"type": "response_item", "payload": {
                "type": "function_call_output", "output": "x" * 1000}})
            for _ in range(300):
                fh.write(filler + "\n")
        # 给配置塞一个旧窗口，确认回读失效时真的会算成 356250 而非 375000
        cfg = json.loads(self.config.read_text(encoding="utf-8"))
        cfg["context_window_tokens"] = 475000
        self.config.write_text(json.dumps(cfg), encoding="utf-8")
        proc = self.run_hook(self.payload(input_tokens=1500))
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, "")
        # 阈值 = 500000 × 0.75 = 375000（配置兜底的 475000 会算出 356250）
        self.assertIn("threshold=375000", self._log())

    def test_inrun_warn_level_does_not_popup(self):
        """hard 模式下 warn 级（未到阈值）只记日志，不弹窗。"""
        make_rollout(self.rollout, 900)   # 1000 阈值的 90% → warn
        proc = self.run_hook(self.payload())
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, "")
        log_text = self._log()
        self.assertIn("inrun-check", log_text)
        self.assertNotIn("inrun-pause", log_text)

    def test_inrun_corrupt_state_skips_popup(self):
        """state.json 坏了：没有可靠节流/冷却依据 → 这轮不弹（否则每次
        工具调用都会重弹一次 MessageBox）。"""
        make_rollout(self.rollout, 1500)
        self.state_root.mkdir(parents=True, exist_ok=True)
        (self.state_root / "state.json").write_text("{broken json",
                                                    encoding="utf-8")
        proc = self.run_hook(self.payload())
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, "")
        log_path = self.state_root / "hook.log"
        if log_path.exists():
            self.assertNotIn("inrun-pause",
                             log_path.read_text(encoding="utf-8"))

    def test_inrun_calls_notify_when_popup_due(self):
        """弹窗真的调用了 native_notify（不是只写了日志）。"""
        import importlib.util
        spec = importlib.util.spec_from_file_location("cc_inrun_mod", HOOK)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        calls = []
        mod.lib.native_notify = lambda *a, **k: calls.append(a) or True
        make_rollout(self.rollout, 1500)
        cfg = json.loads(self.config.read_text(encoding="utf-8"))
        mod._inrun_check(cfg, "sess-inrun-0001", str(self.rollout))
        self.assertEqual(len(calls), 1)
        self.assertIn("交接阈值", calls[0][1])

    def test_inrun_catalog_auto_compact_limit_caps_threshold(self):
        """12-25 回归：模型目录的 auto_compact_token_limit 封顶。
        标称窗口 100000 → 阈值 75000；目录写 auto_compact=3000 →
        cap=2700，tokens=2800 必须弹窗（否则 Codex 在 3000 就压掉）。"""
        home = Path(self.env["CODEX_HOME"])
        home.mkdir(parents=True, exist_ok=True)
        (home / "config.toml").write_text(
            'model_catalog_json = "catalog.json"\n', encoding="utf-8")
        (home / "catalog.json").write_text(json.dumps({"models": [
            {"slug": "gpt-test", "auto_compact_token_limit": 3000}]}),
            encoding="utf-8")
        cfg = json.loads(self.config.read_text(encoding="utf-8"))
        cfg["context_window_tokens"] = 100000
        self.config.write_text(json.dumps(cfg), encoding="utf-8")
        make_rollout(self.rollout, 2800)
        proc = self.run_hook(self.payload(input_tokens=2800))
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, "")
        log_text = self._log()
        self.assertIn("inrun-pause", log_text)
        self.assertIn("threshold=2700", log_text)

    def test_inrun_without_catalog_entry_uses_normal_threshold(self):
        """目录里没有当前模型 → 不封顶，退回窗口×ratio（100000×0.75）。"""
        home = Path(self.env["CODEX_HOME"])
        home.mkdir(parents=True, exist_ok=True)
        (home / "config.toml").write_text(
            'model_catalog_json = "catalog.json"\n', encoding="utf-8")
        (home / "catalog.json").write_text(json.dumps({"models": [
            {"slug": "other-model", "auto_compact_token_limit": 3000}]}),
            encoding="utf-8")
        cfg = json.loads(self.config.read_text(encoding="utf-8"))
        cfg["context_window_tokens"] = 100000
        self.config.write_text(json.dumps(cfg), encoding="utf-8")
        make_rollout(self.rollout, 2800)
        proc = self.run_hook(self.payload(input_tokens=2800))
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, "")
        log_text = self._log()
        self.assertNotIn("inrun-pause", log_text)
        self.assertIn("threshold=75000", log_text)

    def test_inrun_payload_tokens_work_without_transcript(self):
        """payload 有 token_usage 但 transcript 缺失（schema 里可空）时，
        不应直接 return 0——照样按 payload 判阈值弹窗。"""
        import importlib.util
        spec = importlib.util.spec_from_file_location("cc_inrun_notx", HOOK)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        cfg = json.loads(self.config.read_text(encoding="utf-8"))
        rc = mod._inrun_check(cfg, "sess-inrun-0001", None, payload_tokens=1500)
        self.assertEqual(rc, 0)
        log_text = self._log()
        self.assertIn("inrun-pause", log_text)
        self.assertIn("popup=yes", log_text)

    def test_postcompact_compaction_request_is_skipped(self):
        """12-27 实测：刚压缩后的 PostModelRequest 是压缩摘要请求，带着
        压缩前的大 input_tokens；PreCompact 又清了冷却、降了阈值，会立刻
        二次弹窗。post_compact 标记期内这类超阈值请求要跳过。"""
        from datetime import datetime, timezone
        self.state_root.mkdir(parents=True, exist_ok=True)
        now = datetime.now(timezone.utc).isoformat()
        (self.state_root / "state.json").write_text(json.dumps({
            "sessions": {"sess-inrun-0001": {"post_compact": now}}
        }), encoding="utf-8")
        proc = self.run_hook(self.payload(input_tokens=1500))
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, "")
        log_text = self._log()
        self.assertIn("inrun-skip-postcompact", log_text)
        self.assertNotIn("inrun-pause", log_text)
        rec = self._state()["sessions"]["sess-inrun-0001"]
        self.assertIn("post_compact", rec, "跳过时不能清标记")

    def test_postcompact_marker_cleared_by_normal_check(self):
        """压缩后的正常小 token 请求会清掉标记并恢复检查。"""
        from datetime import datetime, timezone
        self.state_root.mkdir(parents=True, exist_ok=True)
        now = datetime.now(timezone.utc).isoformat()
        (self.state_root / "state.json").write_text(json.dumps({
            "sessions": {"sess-inrun-0001": {"post_compact": now}}
        }), encoding="utf-8")
        proc = self.run_hook(self.payload(input_tokens=300))  # quiet
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, "")
        rec = self._state()["sessions"]["sess-inrun-0001"]
        self.assertNotIn("post_compact", rec)
        # 标记清掉后，把节流时间拨旧，再超阈值应正常弹窗
        st = self._state()
        st["sessions"]["sess-inrun-0001"]["last_inrun_check"] = \
            "2020-01-01T00:00:00+00:00"
        (self.state_root / "state.json").write_text(json.dumps(st),
                                                    encoding="utf-8")
        proc = self.run_hook(self.payload(input_tokens=1500))
        self.assertEqual(proc.returncode, 0)
        self.assertIn("inrun-pause", self._log())

    def test_postcompact_marker_expires(self):
        """标记过期（>1800s）后恢复正常判断，避免永远静音。"""
        from datetime import datetime, timedelta, timezone
        self.state_root.mkdir(parents=True, exist_ok=True)
        old = (datetime.now(timezone.utc)
               - timedelta(seconds=2000)).isoformat()
        (self.state_root / "state.json").write_text(json.dumps({
            "sessions": {"sess-inrun-0001": {"post_compact": old}}
        }), encoding="utf-8")
        proc = self.run_hook(self.payload(input_tokens=1500))
        self.assertEqual(proc.returncode, 0)
        self.assertIn("inrun-pause", self._log())
        self.assertNotIn("inrun-skip-postcompact", self._log())
        rec = self._state()["sessions"]["sess-inrun-0001"]
        self.assertNotIn("post_compact", rec)

    def test_postcompact_warn_request_does_not_clear_marker(self):
        """压缩摘要请求可能落在 warn 区（阈值只比它高几百 tokens）；
        warn 不是"压缩已结束"，不能清掉 post_compact 标记。"""
        from datetime import datetime, timezone
        self.state_root.mkdir(parents=True, exist_ok=True)
        now = datetime.now(timezone.utc).isoformat()
        (self.state_root / "state.json").write_text(json.dumps({
            "sessions": {"sess-inrun-0001": {
                "post_compact": now, "last_compact_tokens": 1200}}
        }), encoding="utf-8")
        # cap = 1080；tokens 900 → warn（≥864）但没到阈值
        proc = self.run_hook(self.payload(input_tokens=900))
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, "")
        rec = self._state()["sessions"]["sess-inrun-0001"]
        self.assertIn("post_compact", rec)
        self.assertNotIn("inrun-pause", self._log())

    def test_precompact_then_postmodelrequest_skips_compaction_request(self):
        """连续链路：PreCompact 后紧跟的 PostModelRequest（压缩摘要请求）
        必须被跳过，不能二次弹窗。"""
        make_rollout(self.rollout, 1500)
        p1 = self.run_hook(self.payload(event="PreCompact"))
        self.assertEqual(p1.returncode, 0)
        rec = self._state()["sessions"]["sess-inrun-0001"]
        self.assertIn("post_compact", rec)
        self.assertIn("last_compact_tokens", rec)
        p2 = self.run_hook(self.payload(input_tokens=1500))
        self.assertEqual(p2.returncode, 0)
        self.assertEqual(p2.stdout, "")
        log_text = self._log()
        self.assertIn("inrun-skip-postcompact", log_text)

    def test_inrun_popup_body_shows_compact_line(self):
        """弹窗正文也用压缩线口径（不再写标称窗口百分比）。"""
        import importlib.util
        spec = importlib.util.spec_from_file_location("cc_inrun_compact", HOOK)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        calls = []
        mod.lib.native_notify = lambda *a, **k: calls.append(a) or True
        make_rollout(self.rollout, 2500)
        cfg = json.loads(self.config.read_text(encoding="utf-8"))
        cfg.update({"context_window_tokens": 100000,
                    "auto_compact_token_limit": 2000})  # cap = 1800
        mod._inrun_check(cfg, "sess-inrun-0001", str(self.rollout))
        self.assertEqual(len(calls), 1)
        body = calls[0][1]
        self.assertIn("压缩线 2,000 的 125%", body)
        self.assertNotIn("窗口 100,000", body)
        self.assertIn("发送「交接」或 hand off", body)
        self.assertIn("生成交接文档", body)
        self.assertIn("新开会话，贴接手提示继续", body)
        self.assertIn("点「确定」不影响当前任务", body)
        self.assertNotIn("保存进度并开新会话接手", body)

    def _capture_notify(self, payload, hard_block):
        """in-process 调 main()，捕获 native_notify 的正文参数。

        注意：handoff_lib 的 CONFIG_LOCATIONS 在 import 时求值，且会
        留在 sys.modules 里被别的测试复用——每次都必须先设 env、再
        pop 掉缓存重新 import，否则会读到别的测试/真实配置。
        """
        import importlib.util
        import io
        cfg = json.loads(self.config.read_text(encoding="utf-8"))
        cfg.update({"hard_block": hard_block, "notify": True})
        self.config.write_text(json.dumps(cfg), encoding="utf-8")
        old_stdin, old_stdout = sys.stdin, sys.stdout
        old_cfg = os.environ.get("CODEX_HANDOFF_CONFIG")
        saved_lib = sys.modules.pop("handoff_lib", None)
        os.environ["CODEX_HANDOFF_CONFIG"] = str(self.config)
        calls = []
        try:
            spec = importlib.util.spec_from_file_location(
                "cc_popup_cap", HOOK)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            mod.lib.native_notify = lambda *a, **k: calls.append(a) or True
            sys.stdin = io.StringIO(json.dumps(payload))
            sys.stdout = io.StringIO()
            mod.main()
        finally:
            sys.stdin, sys.stdout = old_stdin, old_stdout
            sys.modules.pop("handoff_lib", None)
            if saved_lib is not None:
                sys.modules["handoff_lib"] = saved_lib
            if old_cfg is None:
                os.environ.pop("CODEX_HANDOFF_CONFIG", None)
            else:
                os.environ["CODEX_HANDOFF_CONFIG"] = old_cfg
        return calls

    def test_hard_pause_popup_copy(self):
        """hard 弹窗：点确定只是关窗（模型被注入暂停指令，要继续得
        回复「继续」）；步骤不能长到再折行。"""
        make_rollout(self.rollout, 1500)
        calls = self._capture_notify(
            self.payload(event="UserPromptSubmit"), hard_block=True)
        self.assertTrue(calls)
        body = calls[-1][1]
        self.assertIn("发送「交接」或 hand off", body)
        self.assertIn("生成交接文档", body)
        self.assertIn("新开会话，贴接手提示继续", body)
        self.assertIn("点「确定」只是关窗；回复「继续」继续。", body)
        self.assertNotIn("点「确定」可继续当前工作", body)

    def test_threshold_soft_popup_copy(self):
        """默认软模式（hard_block=false）：模型收到阈值注入，本轮会写交接
        文档；弹窗步骤应是「等本轮生成交接文档」。"""
        make_rollout(self.rollout, 1500)
        calls = self._capture_notify(
            self.payload(event="UserPromptSubmit"), hard_block=False)
        self.assertTrue(calls)
        body = calls[-1][1]
        self.assertIn("等本轮生成交接文档", body)
        self.assertIn("没生成就发「交接」或 hand off", body)
        self.assertIn("新开会话，贴接手提示继续", body)
        self.assertIn("点「确定」可继续当前工作", body)

    def _seed_post_compact(self, seconds_ago=0, last_compact=1200, ts=None):
        from datetime import datetime, timedelta, timezone
        self.state_root.mkdir(parents=True, exist_ok=True)
        if ts is None:
            ts = (datetime.now(timezone.utc)
                  - timedelta(seconds=seconds_ago)).isoformat()
        (self.state_root / "state.json").write_text(json.dumps({
            "sessions": {"sess-inrun-0001": {
                "post_compact": ts,
                "last_compact_tokens": last_compact}}
        }), encoding="utf-8")

    def test_user_prompt_postcompact_skips_stale_high_tokens(self):
        """12-28 实测：压缩摘要请求的 token_count 会短暂留在 rollout，
        UserPromptSubmit 读到它会在压缩后立刻硬弹一次。post_compact 宽限
        期内要跳过弹窗与注入。"""
        make_rollout(self.rollout, 1500)   # 陈旧高 token（阈值 1200*0.9）
        self._seed_post_compact(0)
        proc = self.run_hook(self.payload(event="UserPromptSubmit"))
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, "", "宽限期内不应注入硬暂停文案")
        log_text = self._log()
        self.assertIn("postcompact-skip", log_text)
        self.assertNotIn("hard-pause", log_text)
        rec = self._state()["sessions"]["sess-inrun-0001"]
        self.assertIn("post_compact", rec, "跳过时不能清标记")

    def test_user_prompt_postcompact_quiet_clears_marker(self):
        """压缩后正常的 QUIET 消息会清掉标记，恢复正常提醒。"""
        make_rollout(self.rollout, 300)
        self._seed_post_compact(0)
        proc = self.run_hook(self.payload(event="UserPromptSubmit"))
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, "")
        rec = self._state()["sessions"]["sess-inrun-0001"]
        self.assertNotIn("post_compact", rec)

    def test_user_prompt_postcompact_expired_hard_pauses(self):
        """标记过期（>1800s）后 UserPromptSubmit 恢复正常硬提醒。"""
        make_rollout(self.rollout, 1500)
        self._seed_post_compact(2000)
        proc = self.run_hook(self.payload(event="UserPromptSubmit"))
        self.assertEqual(proc.returncode, 0)
        self.assertIn("交接阈值", proc.stdout)
        log_text = self._log()
        self.assertIn("hard-pause", log_text)
        self.assertNotIn("postcompact-skip", log_text)
        rec = self._state()["sessions"]["sess-inrun-0001"]
        self.assertNotIn("post_compact", rec, "过期标记应被清掉")

    def test_user_prompt_postcompact_skips_warn_too(self):
        """宽限期内 warn 级（陈旧值落在 80%-100%）也跳过，不注入软提醒。"""
        make_rollout(self.rollout, 900)   # 阈值 1000、warn 800 → warn
        self._seed_post_compact(0)
        proc = self.run_hook(self.payload(event="UserPromptSubmit"))
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, "")
        self.assertIn("postcompact-skip", self._log())
        rec = self._state()["sessions"]["sess-inrun-0001"]
        self.assertIn("post_compact", rec)

    def test_user_prompt_postcompact_handoff_intent_wins(self):
        """宽限期内用户主动说「交接」：handoff_intent 分支优先，不被 skip
        吞掉，也不清标记。"""
        make_rollout(self.rollout, 1500)
        self._seed_post_compact(0)
        p = self.payload(event="UserPromptSubmit")
        p["prompt"] = "交接"
        proc = self.run_hook(p)
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, "")
        log_text = self._log()
        self.assertIn("handoff-intent", log_text)
        self.assertNotIn("postcompact-skip", log_text)
        rec = self._state()["sessions"]["sess-inrun-0001"]
        self.assertIn("post_compact", rec)

    def test_user_prompt_future_post_compact_is_not_grace(self):
        """未来时间戳（时钟回拨/坏状态）不能把提醒永久抑制：按过期处理。"""
        make_rollout(self.rollout, 1500)
        self._seed_post_compact(ts="2030-01-01T00:00:00+00:00")
        proc = self.run_hook(self.payload(event="UserPromptSubmit"))
        self.assertEqual(proc.returncode, 0)
        self.assertIn("交接阈值", proc.stdout)
        self.assertNotIn("postcompact-skip", self._log())
        rec = self._state()["sessions"]["sess-inrun-0001"]
        self.assertNotIn("post_compact", rec)

    def test_user_prompt_naive_post_compact_treated_as_utc(self):
        """naive 时间戳按 UTC 处理（与库内其他解析口径一致）。"""
        from datetime import datetime, timezone
        naive_now = datetime.now(timezone.utc).replace(
            tzinfo=None).isoformat()
        make_rollout(self.rollout, 1500)
        self._seed_post_compact(ts=naive_now)
        proc = self.run_hook(self.payload(event="UserPromptSubmit"))
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, "")
        self.assertIn("postcompact-skip", self._log())

    def test_inrun_silent_after_handoff(self):
        """已交接的会话：运行中检查直接退出，不写日志不弹窗。"""
        make_rollout(self.rollout, 1500)
        self.state_root.mkdir(parents=True, exist_ok=True)
        (self.state_root / "state.json").write_text(json.dumps({
            "sessions": {"sess-inrun-0001":
                         {"handoff_at": "2026-12-22T00:00:00"}}
        }), encoding="utf-8")
        proc = self.run_hook(self.payload())
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, "")
        self.assertFalse((self.state_root / "hook.log").exists(),
                         "已交接的会话不该再产生 inrun 日志")


if __name__ == "__main__":
    unittest.main()
