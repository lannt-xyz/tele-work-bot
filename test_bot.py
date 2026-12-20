"""Unit tests cho bot.py (cầu nối Telegram Forum Topics -> Claude Code).

Chạy từ thư mục tele-work-bot:
    python3 -m unittest test_bot -v

Không cần dependency ngoài: nếu chưa cài `python-telegram-bot` thì package
`telegram` được stub lại — test chỉ kiểm tra logic của bot, không kiểm thử
thư viện telegram.
"""
import asyncio
import json
import os
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

# env bắt buộc để import bot.py (đọc lúc import).
# Gán cứng (không dùng setdefault): test có thể chạy ngay trong môi trường
# bot thật (container production) — env thật không được lọt vào làm lệch
# giá trị kiểm thử (vd TELEGRAM_ALLOWED_USER_ID của user thật).
_TMP_ENV = tempfile.mkdtemp(prefix="tg-claude-test-env-")
os.environ["TELEGRAM_BOT_TOKEN"] = "test-token"
os.environ["TELEGRAM_ALLOWED_USER_ID"] = "42"
os.environ["TELEGRAM_ALLOWED_CHAT_ID"] = ""
os.environ["HOST_WORKSPACE"] = _TMP_ENV
os.environ["CLAUDE_CONTAINER"] = "test-container"
os.environ["CLAUDE_EXEC_MODE"] = "docker"
os.environ["BASALT_ADDR"] = ""
os.environ["CLAUDE_TIMEOUT"] = "600"  # key cũ — bot vẫn đọc (fallback thành idle)
os.environ["CLAUDE_IDLE_TIMEOUT"] = ""
os.environ["CLAUDE_TOTAL_TIMEOUT"] = "3600"
os.environ["CLAUDE_STUCK_TOOL_TIMEOUT"] = "300"
os.environ["MAX_PARALLEL"] = "2"

# ---------- stub package `telegram` nếu chưa cài thư viện thật ----------
try:
    import telegram  # noqa: F401
except ImportError:
    class _Or:
        def __or__(self, other):
            return self

        def __ror__(self, other):
            return self

    telegram = types.ModuleType("telegram")
    telegram.Update = type("Update", (), {})

    constants = types.ModuleType("telegram.constants")
    constants.ChatAction = type("ChatAction", (), {"TYPING": "typing"})

    error = types.ModuleType("telegram.error")

    class RetryAfter(Exception):
        def __init__(self, retry_after: float):
            super().__init__(retry_after)
            self.retry_after = retry_after

    error.RetryAfter = RetryAfter

    ext = types.ModuleType("telegram.ext")
    ext.ApplicationBuilder = type("ApplicationBuilder", (), {})
    ext.ContextTypes = type("ContextTypes", (), {"DEFAULT_TYPE": object()})
    ext.MessageHandler = type("MessageHandler", (), {})

    class _Filters:
        TEXT = _Or()
        PHOTO = _Or()

        class Document:
            IMAGE = _Or()

    ext.filters = _Filters

    sys.modules["telegram"] = telegram
    sys.modules["telegram.constants"] = constants
    sys.modules["telegram.error"] = error
    sys.modules["telegram.ext"] = ext

import bot  # noqa: E402


# ---------- các object Telegram giả ----------
class FakeFile:
    def __init__(self, data: bytes = b"img", unique_id: str = "uid123"):
        self.data = data
        self.file_unique_id = unique_id
        self.downloaded_to = None

    async def download_to_drive(self, custom_path=None):
        Path(custom_path).write_bytes(self.data)
        self.downloaded_to = Path(custom_path)


class FakePhoto:
    def __init__(self, data: bytes = b"x", unique_id: str = "uid123"):
        self.file_unique_id = unique_id
        self._file = FakeFile(data, unique_id)

    async def get_file(self):
        return self._file


class FakeDocument:
    def __init__(self, mime_type="image/png", file_name="shot.png",
                 data=b"x", unique_id="uid123"):
        self.mime_type = mime_type
        self.file_name = file_name
        self.file_unique_id = unique_id
        self._file = FakeFile(data, unique_id)

    async def get_file(self):
        return self._file


class FakeMessage:
    def __init__(self, text=None, caption=None, photo=None, document=None,
                 chat_id=-100123456, thread_id=7, fail_reply_with_retry_after=0):
        self.text = text
        self.caption = caption
        self.photo = photo
        self.document = document
        self.chat_id = chat_id
        self.message_thread_id = thread_id
        self.message_id = 1000
        self.replies = []
        self._fail_reply = fail_reply_with_retry_after

    async def reply_text(self, text, message_thread_id=None):
        if self._fail_reply:
            self._fail_reply -= 1
            raise bot.RetryAfter(0.01)
        self.replies.append(text)


class FakeUser:
    def __init__(self, id_):
        self.id = id_


class FakeUpdate:
    def __init__(self, message, user_id=42):
        self.effective_message = message
        self.effective_user = FakeUser(user_id)


class FakeBot:
    def __init__(self):
        self.chat_actions = []
        self.sent_messages = []  # (chat_id, text, thread_id, reply_to)
        self.edits = []          # (message_id, text)
        self.deleted = []        # message_id
        self._next_id = 500

    async def send_chat_action(self, chat_id, action, message_thread_id=None):
        self.chat_actions.append((chat_id, action, message_thread_id))

    async def send_message(self, chat_id, text, message_thread_id=None,
                           reply_to_message_id=None, disable_notification=False):
        self.sent_messages.append((chat_id, text, message_thread_id,
                                   reply_to_message_id, disable_notification))
        mid = self._next_id
        self._next_id += 1
        return types.SimpleNamespace(message_id=mid)

    async def edit_message_text(self, text, chat_id, message_id):
        self.edits.append((message_id, text))

    async def delete_message(self, chat_id, message_id):
        self.deleted.append(message_id)


class FakeContext:
    def __init__(self):
        self.bot = FakeBot()


class ClaudeRunner:
    """Thay bot.run (preflight) + bot.run_claude_stream (chạy claude).

    `results`: danh sách (rc, out, err) trả theo thứ tự cho mỗi lần gọi claude;
    hết danh sách thì mặc định (0, "ok", ""). `out` được ánh xạ vào trường
    `result` của stream (out rỗng -> result None, giống claude không output).
    """

    def __init__(self, results=None, inspect_rc=0, inspect_out="true",
                 basalt_rc=0, claude_bin_rc=0, delay=0.0):
        self.results = list(results or [])
        self.inspect_rc = inspect_rc
        self.inspect_out = inspect_out
        self.basalt_rc = basalt_rc
        self.claude_bin_rc = claude_bin_rc
        self.delay = delay
        self.claude_calls = []
        self.claude_cwds = []
        # dữ liệu stream trả thêm (cho test log task)
        self.stream_tools = []
        self.stream_usage = None
        self.stream_turns = None
        self.stream_elapsed = 0.0
        self.stream_cancelled = False
        self.stream_stuck_tool = None

    async def __call__(self, *cmd, timeout, cwd=None):
        # phần preflight vẫn đi qua bot.run
        if "inspect" in cmd:
            return (self.inspect_rc, self.inspect_out, "")
        if any("/dev/tcp/" in a for a in cmd):  # check basalt trong preflight
            return (self.basalt_rc, "", "")
        if any("command -v claude" in a for a in cmd):  # preflight direct mode
            return (self.claude_bin_rc, "", "")
        return (0, "", "")

    async def stream(self, cmd, cwd=None, idle_timeout=None, max_total=None,
                     on_event=None, cancel=None):
        # phần chạy claude đi qua bot.run_claude_stream
        self.claude_calls.append(list(cmd))
        self.claude_cwds.append(cwd)
        if self.delay:
            await asyncio.sleep(self.delay)  # chỉ làm chậm phần claude
        rc, out, err = self.results.pop(0) if self.results else (0, "ok", "")
        timed_out = (rc in (124, 137) or self.stream_cancelled
                     or bool(self.stream_stuck_tool))
        if self.stream_cancelled:
            kind = "cancel"
        elif self.stream_stuck_tool:
            kind = "stuck"
        elif rc in (124, 137):
            kind = "total"
        else:
            kind = None
        return {
            "rc": rc,
            "result": out or None,
            "text": out or "",
            "err": err,
            "timed_out": timed_out,
            "timed_out_kind": kind,
            "cancelled": self.stream_cancelled,
            "stuck_tool": self.stream_stuck_tool,
            "is_error": False,
            "tools": self.stream_tools,
            "usage": self.stream_usage,
            "num_turns": self.stream_turns,
            "cost_usd": None,
            "elapsed": self.stream_elapsed,
        }

    def prompts(self):
        return [c[c.index("-p") + 1] for c in self.claude_calls]

    def uuid_of(self, i):
        c = self.claude_calls[i]
        for flag in ("--session-id", "--resume"):
            if flag in c:
                return c[c.index(flag) + 1]
        return None

    def has_flag(self, i, flag):
        return flag in self.claude_calls[i]


class BotTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="tg-claude-test-"))
        self.ws = self.tmp / "ws"
        self.ws.mkdir()
        for attr, val in (("MAP_FILE", self.tmp / "sessions.json"),
                          ("HOST_WORKSPACE", self.ws)):
            p = mock.patch.object(bot, attr, val)
            p.start()
            self.addCleanup(p.stop)
        bot.locks.clear()
        bot.running.clear()

    def key_of(self, msg):
        return f"{msg.chat_id}:{msg.message_thread_id or 0}"

    async def run_handle(self, update, runner):
        ctx = FakeContext()
        with mock.patch.object(bot, "run", runner), \
                mock.patch.object(bot, "run_claude_stream", runner.stream):
            await bot.handle(update, ctx)
        return ctx

    # ---------- sessions.json ----------
    def test_session_lifecycle(self):
        key = "-1:c1"
        s = bot.get_session(key)
        self.assertFalse(s["started"])
        self.assertEqual(s["id"], bot.get_session(key)["id"])  # ổn định
        # lưu vào file ngay từ lúc tạo (trước khi claude chạy)
        self.assertIn(key, json.loads(bot.MAP_FILE.read_text()))
        bot.mark_started(key, s["id"])
        self.assertTrue(bot.get_session(key)["started"])
        # sid không khớp -> không ghi đè
        bot.mark_started(key, "other-sid")
        self.assertTrue(bot.get_session(key)["started"])
        # /new -> xoá key; mark_started không hồi sinh key đã xoá
        bot.reset_session(key)
        bot.mark_started(key, s["id"])
        self.assertNotIn(key, bot._load())
        # tin kế tiếp được uuid mới
        self.assertNotEqual(s["id"], bot.get_session(key)["id"])

    # ---------- lệnh ----------
    async def test_new_command(self):
        msg = FakeMessage(text="/new")
        key = self.key_of(msg)
        s = bot.get_session(key)
        bot.mark_started(key, s["id"])
        runner = ClaudeRunner()
        await self.run_handle(FakeUpdate(msg), runner)
        self.assertEqual(runner.claude_calls, [])
        self.assertIn("session mới", msg.replies[0])
        self.assertNotIn(key, bot._load())

    async def test_new_command_with_bot_mention(self):
        msg = FakeMessage(text="/new@mybot")
        runner = ClaudeRunner()
        await self.run_handle(FakeUpdate(msg), runner)
        self.assertEqual(runner.claude_calls, [])
        self.assertIn("session mới", msg.replies[0])

    async def test_start_command_shows_help(self):
        msg = FakeMessage(text="/start")
        runner = ClaudeRunner()
        await self.run_handle(FakeUpdate(msg), runner)
        self.assertEqual(runner.claude_calls, [])
        self.assertIn("/new", msg.replies[0])

    async def test_unknown_command_not_sent_to_claude(self):
        msg = FakeMessage(text="/help me")
        runner = ClaudeRunner()
        await self.run_handle(FakeUpdate(msg), runner)
        self.assertEqual(runner.claude_calls, [])
        self.assertIn("không hỗ trợ", msg.replies[0])

    async def test_empty_message_ignored(self):
        msg = FakeMessage()
        runner = ClaudeRunner()
        await self.run_handle(FakeUpdate(msg), runner)
        self.assertEqual(runner.claude_calls, [])
        self.assertEqual(msg.replies, [])

    # ---------- vòng đời session khi chat ----------
    async def test_first_turn_session_id_then_resume(self):
        m1 = FakeMessage(text="hello 1")
        m2 = FakeMessage(text="hello 2")
        runner = ClaudeRunner([(0, "r1", ""), (0, "r2", "")])
        await self.run_handle(FakeUpdate(m1), runner)
        await self.run_handle(FakeUpdate(m2), runner)
        self.assertEqual(m1.replies, ["r1"])
        self.assertEqual(m2.replies, ["r2"])
        self.assertEqual(len(runner.claude_calls), 2)
        self.assertTrue(runner.has_flag(0, "--session-id"))
        self.assertTrue(runner.has_flag(1, "--resume"))
        self.assertEqual(runner.uuid_of(0), runner.uuid_of(1))  # cùng topic
        self.assertTrue(bot.get_session(self.key_of(m1))["started"])
        self.assertEqual(runner.prompts(), ["hello 1", "hello 2"])

    async def test_prompt_starting_with_dash_gets_space(self):
        msg = FakeMessage(text="-x")
        runner = ClaudeRunner()
        await self.run_handle(FakeUpdate(msg), runner)
        self.assertEqual(runner.prompts(), [" -x"])

    # ---------- tự chữa trạng thái session khi claude lỗi ----------
    async def test_retry_with_other_flag_on_claude_error(self):
        msg = FakeMessage(text="do it")
        runner = ClaudeRunner([(1, "", "session already exists"), (0, "recovered", "")])
        await self.run_handle(FakeUpdate(msg), runner)
        self.assertEqual(len(runner.claude_calls), 2)
        self.assertTrue(runner.has_flag(0, "--session-id"))
        self.assertTrue(runner.has_flag(1, "--resume"))
        self.assertEqual(msg.replies, ["recovered"])
        self.assertTrue(bot.get_session(self.key_of(msg))["started"])

    async def test_both_flags_fail_reports_first_error(self):
        msg = FakeMessage(text="do it")
        runner = ClaudeRunner([(1, "", "err-1"), (1, "", "err-2")])
        await self.run_handle(FakeUpdate(msg), runner)
        self.assertEqual(len(runner.claude_calls), 2)
        self.assertIn("err-1", msg.replies[0])
        self.assertFalse(bot.get_session(self.key_of(msg))["started"])

    async def test_retry_cancelled_adopts_cancel_reply(self):
        # lần 1 lỗi claude (rc=1, không output) -> retry; lần 2 bị /stop giữa
        # chừng (cancelled: rc âm, không output) -> PHẢI nhận kết quả retry:
        # reply là thông báo dừng, không phải "Lỗi (exit 1)" của lần 1.
        msg = FakeMessage(text="do it")

        class Runner(ClaudeRunner):
            async def stream(self, *a, **kw):
                res = await super().stream(*a, **kw)
                if len(self.claude_calls) == 2:
                    res = dict(res, rc=-15, result=None, text="",
                               timed_out=True, timed_out_kind="cancel",
                               cancelled=True)
                return res

        runner = Runner([(1, "", "session already exists")])
        await self.run_handle(FakeUpdate(msg), runner)
        self.assertEqual(len(runner.claude_calls), 2)
        self.assertEqual(msg.replies, ["Đã dừng tác vụ theo lệnh /stop."])

    async def test_no_retry_on_docker_level_error(self):
        msg = FakeMessage(text="do it")
        runner = ClaudeRunner([(127, "", "claude: not found")])
        await self.run_handle(FakeUpdate(msg), runner)
        self.assertEqual(len(runner.claude_calls), 1)
        self.assertIn("exit 127", msg.replies[0])

    async def test_output_with_error_code_still_marks_started(self):
        msg = FakeMessage(text="do it")
        runner = ClaudeRunner([(1, "partial", "")])
        await self.run_handle(FakeUpdate(msg), runner)
        self.assertEqual(len(runner.claude_calls), 1)  # có output -> không retry
        self.assertEqual(msg.replies, ["partial"])
        self.assertTrue(bot.get_session(self.key_of(msg))["started"])

    async def test_timeout_codes(self):
        for rc in (124, 137):
            bot.locks.clear()
            msg = FakeMessage(text="long job", chat_id=-2000 - rc)
            runner = ClaudeRunner([(rc, "", "")])
            await self.run_handle(FakeUpdate(msg), runner)
            self.assertIn("đã dừng tác vụ", msg.replies[0])
            self.assertTrue(bot.get_session(self.key_of(msg))["started"])

    async def test_idle_timeout_no_retry_and_marks_started(self):
        # stream im lặng quá idle timeout -> bot tự giết process: rc=-9,
        # timed_out=True, kind="idle" -> không retry flag kia, vẫn mark_started
        msg = FakeMessage(text="job")
        calls = []

        async def fake_stream(cmd, cwd=None, idle_timeout=None, max_total=None,
                              on_event=None, cancel=None):
            calls.append(list(cmd))
            return {"rc": -9, "result": None, "text": "", "err": "",
                    "timed_out": True, "timed_out_kind": "idle",
                    "is_error": False}

        with mock.patch.object(bot, "run", ClaudeRunner()), \
                mock.patch.object(bot, "run_claude_stream", fake_stream):
            await bot.handle(FakeUpdate(msg), FakeContext())
        self.assertEqual(len(calls), 1)
        self.assertIn("Không có tiến trình", msg.replies[0])
        self.assertTrue(bot.get_session(self.key_of(msg))["started"])

    # ---------- /stop: dừng tác vụ đang chạy ----------
    async def test_stop_with_no_running_task(self):
        msg = FakeMessage(text="/stop")
        await self.run_handle(FakeUpdate(msg), ClaudeRunner())
        self.assertIn("không có tác vụ nào đang chạy", msg.replies[0])

    async def test_stop_cancels_running_task(self):
        # task đang chờ trong stream -> /stop set cancel; stream quan sát thấy,
        # trả cancelled; handler báo "đã dừng"; registry dọn sạch
        async def slow_stream(cmd, cwd=None, idle_timeout=None, max_total=None,
                              on_event=None, cancel=None):
            if cancel is not None:
                await asyncio.wait_for(cancel.wait(), timeout=2.0)
            return {"rc": 0, "result": "", "text": "", "err": "",
                    "timed_out": False, "timed_out_kind": None,
                    "cancelled": bool(cancel is not None and cancel.is_set()),
                    "stuck_tool": None, "is_error": False, "tools": [],
                    "usage": None, "num_turns": None, "cost_usd": None,
                    "elapsed": 0.0}

        m1 = FakeMessage(text="long job")
        m2 = FakeMessage(text="/stop")
        with mock.patch.object(bot, "run", ClaudeRunner()), \
                mock.patch.object(bot, "run_claude_stream", slow_stream):
            t1 = asyncio.ensure_future(
                bot.handle(FakeUpdate(m1), FakeContext()))
            await asyncio.sleep(0.1)  # t1 vào sem, đăng ký entry, vào stream
            await bot.handle(FakeUpdate(m2), FakeContext())  # /stop set cancel
            self.assertIn("Đã gửi lệnh dừng", m2.replies[0])
            await t1
        self.assertIn("Đã dừng tác vụ theo lệnh /stop", m1.replies[0])
        self.assertEqual(bot.running, {})

    async def test_cancel_reply_message(self):
        runner = ClaudeRunner()
        runner.stream_cancelled = True
        msg = FakeMessage(text="do it", chat_id=-31)
        await self.run_handle(FakeUpdate(msg), runner)
        self.assertIn("/stop", msg.replies[0])

    async def test_stuck_reply_message(self):
        runner = ClaudeRunner()
        runner.stream_stuck_tool = "Read"
        msg = FakeMessage(text="read it", chat_id=-32)
        await self.run_handle(FakeUpdate(msg), runner)
        self.assertIn("Read", msg.replies[0])
        self.assertIn("kẹt", msg.replies[0])

    # ---------- chế độ chạy: docker exec vs direct ----------
    async def test_docker_mode_uses_docker_exec(self):
        msg = FakeMessage(text="hi")
        runner = ClaudeRunner()
        await self.run_handle(FakeUpdate(msg), runner)
        call = runner.claude_calls[0]
        self.assertEqual(call[:3], ["docker", "exec", "-w"])
        self.assertIn(bot.CONTAINER, call)
        self.assertEqual(runner.claude_cwds, [None])

    async def test_direct_mode_runs_claude_without_docker(self):
        msg = FakeMessage(text="hi")
        runner = ClaudeRunner()
        with mock.patch.object(bot, "EXEC_MODE", "direct"):
            await self.run_handle(FakeUpdate(msg), runner)
        call = runner.claude_calls[0]
        self.assertEqual(call[0], "timeout")  # không còn docker exec
        self.assertNotIn("docker", call)
        self.assertNotIn(bot.CONTAINER, call)
        self.assertEqual(runner.claude_cwds, [str(bot.HOST_WORKSPACE)])

    async def test_direct_mode_preflight_claude_missing(self):
        msg = FakeMessage(text="hi")
        runner = ClaudeRunner(claude_bin_rc=1)
        with mock.patch.object(bot, "EXEC_MODE", "direct"):
            await self.run_handle(FakeUpdate(msg), runner)
        self.assertEqual(runner.claude_calls, [])
        self.assertIn("không tìm thấy", msg.replies[0])

    async def test_direct_mode_image_path_is_absolute(self):
        msg = FakeMessage(photo=[FakePhoto(b"big", "uid-big")])
        runner = ClaudeRunner()
        with mock.patch.object(bot, "EXEC_MODE", "direct"):
            await self.run_handle(FakeUpdate(msg), runner)
        expect = str(self.ws / ".tg-uploads" / "7" / "uid-big.jpg")
        self.assertIn(expect, runner.prompts()[0])

    # ---------- preflight ----------
    async def test_preflight_container_down(self):
        msg = FakeMessage(text="hi")
        runner = ClaudeRunner(inspect_rc=1, inspect_out="")
        await self.run_handle(FakeUpdate(msg), runner)
        self.assertEqual(runner.claude_calls, [])
        self.assertIn("không chạy", msg.replies[0])

    async def test_preflight_basalt_down(self):
        msg = FakeMessage(text="hi")
        runner = ClaudeRunner(basalt_rc=1)
        with mock.patch.object(bot, "BASALT_ADDR", "basalt-x:8080"):
            await self.run_handle(FakeUpdate(msg), runner)
        self.assertEqual(runner.claude_calls, [])
        self.assertIn("basalt", msg.replies[0])

    async def test_preflight_basalt_up_runs_claude(self):
        msg = FakeMessage(text="hi")
        runner = ClaudeRunner([(0, "ok", "")], basalt_rc=0)
        with mock.patch.object(bot, "BASALT_ADDR", "basalt-x:8080"):
            await self.run_handle(FakeUpdate(msg), runner)
        self.assertEqual(len(runner.claude_calls), 1)

    # ---------- ảnh ----------
    async def test_photo_with_caption(self):
        msg = FakeMessage(text="what is this",
                          photo=[FakePhoto(b"small", "uid-small"),
                                 FakePhoto(b"big", "uid-big")])
        runner = ClaudeRunner()
        await self.run_handle(FakeUpdate(msg), runner)
        tid = msg.message_thread_id
        saved = self.ws / ".tg-uploads" / str(tid) / "uid-big.jpg"
        self.assertTrue(saved.exists())
        self.assertEqual(saved.read_bytes(), b"big")  # lấy ảnh to nhất (phần tử cuối)
        prompt = runner.prompts()[0]
        self.assertIn("what is this", prompt)
        self.assertIn(f"/workspace/.tg-uploads/{tid}/uid-big.jpg", prompt)

    async def test_document_image_extension_lowered(self):
        msg = FakeMessage(document=FakeDocument(mime_type="image/png",
                                                file_name="Shot.PNG",
                                                unique_id="uid-doc"))
        runner = ClaudeRunner()
        await self.run_handle(FakeUpdate(msg), runner)
        self.assertTrue((self.ws / ".tg-uploads" / str(msg.message_thread_id) / "uid-doc.png").exists())
        self.assertEqual(len(runner.claude_calls), 1)

    async def test_non_image_document_ignored(self):
        msg = FakeMessage(document=FakeDocument(mime_type="application/pdf",
                                                file_name="a.pdf"))
        runner = ClaudeRunner()
        await self.run_handle(FakeUpdate(msg), runner)
        self.assertEqual(runner.claude_calls, [])
        self.assertEqual(msg.replies, [])

    async def test_image_save_failure_reported(self):
        class BadPhoto(FakePhoto):
            async def get_file(self):
                raise RuntimeError("network down")

        msg = FakeMessage(photo=[BadPhoto()])
        runner = ClaudeRunner()
        await self.run_handle(FakeUpdate(msg), runner)
        self.assertEqual(runner.claude_calls, [])
        self.assertIn("Không lưu được ảnh", msg.replies[0])

    # ---------- kiểm soát truy cập ----------
    async def test_other_user_ignored(self):
        msg = FakeMessage(text="hi")
        runner = ClaudeRunner()
        with mock.patch.object(bot, "run", runner):
            await bot.handle(FakeUpdate(msg, user_id=999), FakeContext())
        self.assertEqual(runner.claude_calls, [])
        self.assertEqual(msg.replies, [])

    async def test_other_chat_ignored(self):
        msg = FakeMessage(text="hi", chat_id=-555)
        runner = ClaudeRunner()
        with mock.patch.object(bot, "ALLOWED_CHAT_ID", -999), \
                mock.patch.object(bot, "run", runner):
            await bot.handle(FakeUpdate(msg), FakeContext())
        self.assertEqual(runner.claude_calls, [])
        self.assertEqual(msg.replies, [])

    # ---------- gửi nhiều chunk / flood limit ----------
    async def test_long_reply_chunked(self):
        msg = FakeMessage(text="hi")
        big = "A" * 8000
        runner = ClaudeRunner([(0, big, "")])
        await self.run_handle(FakeUpdate(msg), runner)
        self.assertEqual(len(msg.replies), 3)  # 3900 + 3900 + 200
        self.assertTrue(all(len(r) <= 3900 for r in msg.replies))
        self.assertEqual("".join(msg.replies), big)

    async def test_retry_after_flood_limit(self):
        msg = FakeMessage(text="hi", fail_reply_with_retry_after=1)
        runner = ClaudeRunner([(0, "ok", "")])
        await self.run_handle(FakeUpdate(msg), runner)
        self.assertEqual(msg.replies, ["ok"])  # lần 2 thành công sau RetryAfter

    # ---------- xếp hàng / race với /new ----------
    async def test_second_message_queues_behind_lock(self):
        m1 = FakeMessage(text="first")  # không gửi cho claude: lock do test giữ
        m2 = FakeMessage(text="second")
        runner = ClaudeRunner([(0, "r2", "")])
        with mock.patch.object(bot, "run", runner), \
                mock.patch.object(bot, "run_claude_stream", runner.stream):
            async with bot.locks[self.key_of(m1)]:
                task = asyncio.create_task(bot.handle(FakeUpdate(m2), FakeContext()))
                await asyncio.sleep(0.15)
                self.assertTrue(any("xếp hàng" in r for r in m2.replies))
            await task
        self.assertEqual(len(runner.claude_calls), 1)
        self.assertEqual(m2.replies[-1], "r2")

    async def test_new_during_running_message_does_not_clobber(self):
        m_run = FakeMessage(text="long task")
        m_new = FakeMessage(text="/new")
        m_after = FakeMessage(text="after")
        key = self.key_of(m_run)
        runner = ClaudeRunner([(0, "r1", "")], delay=0.3)
        with mock.patch.object(bot, "run", runner), \
                mock.patch.object(bot, "run_claude_stream", runner.stream):
            task = asyncio.create_task(bot.handle(FakeUpdate(m_run), FakeContext()))
            await asyncio.sleep(0.1)  # tin đang chạy
            await bot.handle(FakeUpdate(m_new), FakeContext())  # /new giữa chừng
            task2 = asyncio.create_task(bot.handle(FakeUpdate(m_after), FakeContext()))
            await task
            await task2
        self.assertEqual(len(runner.claude_calls), 2)
        self.assertNotEqual(runner.uuid_of(0), runner.uuid_of(1))  # sid mới sau /new
        self.assertTrue(runner.has_flag(1, "--session-id"))
        self.assertTrue(bot.get_session(key)["started"])

    # ---------- tin trạng thái "đang làm việc" ----------
    async def test_status_message_sent_edited_and_deleted(self):
        msg = FakeMessage(text="hi")
        runner = ClaudeRunner([(0, "câu trả lời cuối", "")], delay=1.2)
        ctx = FakeContext()
        with mock.patch.object(bot, "run", runner), \
                mock.patch.object(bot, "run_claude_stream", runner.stream), \
                mock.patch.object(bot, "EDIT_INTERVAL", 0.05):
            await bot.handle(FakeUpdate(msg), ctx)
        fb = ctx.bot
        self.assertTrue(fb.sent_messages)  # đã gửi tin trạng thái
        self.assertIn("Đang làm việc", fb.sent_messages[0][1])
        self.assertTrue(fb.edits)  # và đã edit khi trạng thái thay đổi
        self.assertEqual(len(fb.deleted), 1)  # xoá khi xong
        self.assertEqual(fb.deleted[0], fb._next_id - 1)
        # câu trả lời cuối vẫn là tin riêng, không nằm trong tin trạng thái
        self.assertEqual(msg.replies, ["câu trả lời cuối"])

    async def test_stream_flags_passed_to_claude(self):
        msg = FakeMessage(text="hi")
        runner = ClaudeRunner()
        ctx = await self.run_handle(FakeUpdate(msg), runner)
        call = runner.claude_calls[0]
        self.assertEqual(call[call.index("--output-format") + 1], "stream-json")
        self.assertIn("--include-partial-messages", call)
        self.assertIn("--verbose", call)

    async def test_container_timeout_uses_total_cap(self):
        # timeout -k 10 N bọc trong container phải theo trần tuyệt đối,
        # không phải idle timeout
        msg = FakeMessage(text="hi")
        runner = ClaudeRunner()
        await self.run_handle(FakeUpdate(msg), runner)
        call = runner.claude_calls[0]
        i = call.index("timeout")
        self.assertEqual(call[i + 1:i + 4], ["-k", "10", str(bot.TOTAL_TIMEOUT)])


class StreamRunnerTest(unittest.IsolatedAsyncioTestCase):
    """Test run_claude_stream() với process thật (python phát NDJSON)."""

    @staticmethod
    async def _run(script: str, idle_timeout: float = 10.0,
                   max_total: float | None = 60.0):
        events: list = []
        res = await bot.run_claude_stream(
            [sys.executable, "-c", script], cwd=None,
            idle_timeout=idle_timeout, max_total=max_total,
            on_event=events.append,
        )
        return res, events

    async def test_parses_result_and_events(self):
        script = (
            "import json\n"
            "print(json.dumps({'type':'assistant','message':{'content':"
            "[{'type':'tool_use','name':'Read','input':{'file_path':'/x'}}]}}),"
            " flush=True)\n"
            "print(json.dumps({'type':'result','subtype':'success',"
            "'result':'done','is_error':False}), flush=True)\n"
        )
        res, events = await self._run(script)
        self.assertEqual(res["rc"], 0)
        self.assertEqual(res["result"], "done")
        self.assertFalse(res["is_error"])
        seen = [e.get("type") for e in events]
        self.assertIn("assistant", seen)
        self.assertIn("result", seen)

    async def test_collects_assistant_text(self):
        script = (
            "import json\n"
            "print(json.dumps({'type':'assistant','message':{'content':"
            "[{'type':'text','text':'hello world'}]}}), flush=True)\n"
            "print(json.dumps({'type':'result','result':'hello world'}),"
            " flush=True)\n"
        )
        res, _ = await self._run(script)
        self.assertEqual(res["text"], "hello world")
        self.assertEqual(res["result"], "hello world")

    async def test_result_missing_leaves_result_none(self):
        script = (
            "import json\n"
            "print(json.dumps({'type':'assistant','message':{'content':"
            "[{'type':'text','text':'câu trả lời dở'}]}}), flush=True)\n"
        )
        res, _ = await self._run(script)
        self.assertIsNone(res["result"])
        self.assertEqual(res["text"], "câu trả lời dở")

    async def test_ignores_non_json_noise(self):
        script = (
            "print('[claude-code:warn] noise', flush=True)\n"
            "print('không phải json', flush=True)\n"
            "import json\n"
            "print(json.dumps({'type':'result','result':'ok'}), flush=True)\n"
        )
        res, events = await self._run(script)
        self.assertEqual(res["result"], "ok")
        self.assertEqual([e.get("type") for e in events], ["result"])

    async def test_stderr_captured_and_rc(self):
        script = (
            "import sys\n"
            "print('boom', file=sys.stderr, flush=True)\n"
            "sys.exit(3)\n"
        )
        res, _ = await self._run(script)
        self.assertEqual(res["rc"], 3)
        self.assertIn("boom", res["err"])

    async def test_stderr_holder_does_not_hang_turn(self):
        # process con còn sót giữ pipe stderr sau khi process chính đã chết
        # (stdout vẫn EOF vì đã chuyển sang devnull): `await err_task` không
        # được chờ mãi — lượt phải hoàn tất trong ~EOF_GRACE với err="".
        # (code cũ: test này treo vĩnh viễn — đúng symptom lượt 12/20 12:27)
        script = (
            "import json, subprocess, sys\n"
            "print(json.dumps({'type':'result','result':'ok'}), flush=True)\n"
            "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(1)'],"
            " stdout=subprocess.DEVNULL)\n"
        )
        t0 = time.monotonic()
        with mock.patch.object(bot, "EOF_GRACE", 0.2):
            res, _ = await self._run(script)
        self.assertEqual(res["result"], "ok")
        self.assertEqual(res["rc"], 0)
        self.assertEqual(res["err"], "")
        self.assertLess(time.monotonic() - t0, 3)  # không treo chờ pipe stderr

    async def test_idle_timeout_kills_silent_process(self):
        t0 = time.monotonic()
        res, _ = await self._run("import time; time.sleep(30)",
                                 idle_timeout=0.3, max_total=None)
        self.assertTrue(res["timed_out"])
        self.assertEqual(res["timed_out_kind"], "idle")
        self.assertLess(time.monotonic() - t0, 5)  # không chờ đủ 30s

    async def test_progressing_stream_not_killed_by_idle(self):
        # event chảy đều mỗi 0.05s, tổng thời gian chạy dài hơn idle window
        # (1s > 0.4s): còn nhả chữ thì không được cắt, phải chạy tới hết
        script = (
            "import json, time\n"
            "for _ in range(20):\n"
            "    print(json.dumps({'type':'assistant','message':{'content':"
            "[{'type':'text','text':'chunk'}]}}), flush=True)\n"
            "    time.sleep(0.05)\n"
            "print(json.dumps({'type':'result','result':'done'}), flush=True)\n"
        )
        res, _ = await self._run(script, idle_timeout=0.4, max_total=None)
        self.assertFalse(res["timed_out"])
        self.assertEqual(res["result"], "done")

    async def test_total_cap_kills_even_when_progressing(self):
        # event chảy vô hạn nhưng max_total nhỏ -> trần tuyệt đối vẫn giết,
        # kind="total" (idle=5s không bao giờ chạm tới)
        script = (
            "import json, time\n"
            "while True:\n"
            "    print(json.dumps({'type':'assistant','message':{'content':"
            "[{'type':'text','text':'chunk'}]}}), flush=True)\n"
            "    time.sleep(0.05)\n"
        )
        res, _ = await self._run(script, idle_timeout=5, max_total=0.3)
        self.assertTrue(res["timed_out"])
        self.assertEqual(res["timed_out_kind"], "total")

    async def test_extracts_tools_usage_and_elapsed(self):
        script = (
            "import json\n"
            "print(json.dumps({'type':'assistant','message':{'content':"
            "[{'type':'tool_use','name':'Edit','input':{}}]}}), flush=True)\n"
            "print(json.dumps({'type':'assistant','message':{'content':"
            "[{'type':'tool_use','name':'Bash','input':{}},{"
            "'type':'text','text':'ok'}]}}), flush=True)\n"
            "print(json.dumps({'type':'assistant','message':{'content':"
            "[{'type':'tool_use','name':'Edit','input':{}}]}}), flush=True)\n"
            "print(json.dumps({'type':'result','result':'done',"
            "'usage':{'input_tokens':12,'output_tokens':7,"
            "'cache_read_input_tokens':3},"
            "'num_turns':2,'total_cost_usd':0.01}), flush=True)\n"
        )
        res, _ = await self._run(script)
        self.assertEqual(res["tools"], ["Edit", "Bash"])  # khử trùng, giữ thứ tự
        self.assertEqual(res["usage"]["input_tokens"], 12)
        self.assertEqual(res["num_turns"], 2)
        self.assertEqual(res["cost_usd"], 0.01)
        self.assertGreaterEqual(res["elapsed"], 0)

    async def test_empty_output(self):
        res, _ = await self._run("pass")
        self.assertEqual(res["rc"], 0)
        self.assertIsNone(res["result"])
        self.assertEqual(res["text"], "")

    async def test_pending_tool_suspends_idle_timeout(self):
        # kịch bản "task dài": tool_use phát ra rồi stream IM LẶNG trong lúc
        # lệnh chạy (claude không stream stdout của Bash). Im lặng > idle_timeout
        # nhưng đang chờ tool_result -> KHÔNG được coi là kẹt, phải chạy tới hết.
        script = (
            "import json, time\n"
            "print(json.dumps({'type':'assistant','message':{'content':"
            "[{'type':'tool_use','name':'Bash',"
            "'input':{'command':'sleep 1'}}]}}), flush=True)\n"
            "time.sleep(2.0)\n"  # im lặng 2s > idle_timeout=1.0
            "print(json.dumps({'type':'user','message':{'content':"
            "[{'type':'tool_result','tool_use_id':'t1','content':'ok'}]}}),"
            " flush=True)\n"
            "print(json.dumps({'type':'result','result':'done'}), flush=True)\n"
        )
        # idle_timeout=1.0 (không dùng 0.3): margin rộng cho subprocess python3
        # khởi động dưới runner chậm — tránh flaky vì lý do ngoài logic test
        res, _ = await self._run(script, idle_timeout=1.0, max_total=10.0)
        self.assertFalse(res["timed_out"])
        self.assertEqual(res["result"], "done")

    async def test_pending_tool_no_total_cap_not_killed(self):
        # max_total=None (không có trần tuyệt đối) + lệnh đang chạy: đồng hồ
        # idle cũng phải tạm dừng — bug cũ chỉ suspend khi max_total khác None,
        # nên None vẫn bị kill "idle" dù đang chờ tool_result
        script = (
            "import json, time\n"
            "print(json.dumps({'type':'assistant','message':{'content':"
            "[{'type':'tool_use','name':'Bash',"
            "'input':{'command':'sleep 1'}}]}}), flush=True)\n"
            "time.sleep(2.0)\n"  # im lặng 2s > idle_timeout=1.0
            "print(json.dumps({'type':'user','message':{'content':"
            "[{'type':'tool_result','tool_use_id':'t1','content':'ok'}]}}),"
            " flush=True)\n"
            "print(json.dumps({'type':'result','result':'done'}), flush=True)\n"
        )
        res, _ = await self._run(script, idle_timeout=1.0, max_total=None)
        self.assertFalse(res["timed_out"])
        self.assertEqual(res["result"], "done")

    async def test_pending_tool_still_hits_total_cap(self):
        # idle được "ngủ" khi chờ tool, nhưng trần tuyệt đối vẫn phải giết
        # (phòng lệnh kẹt vĩnh viễn) -> kind="total"
        script = (
            "import json, time\n"
            "print(json.dumps({'type':'assistant','message':{'content':"
            "[{'type':'tool_use','name':'Bash',"
            "'input':{'command':'sleep 30'}}]}}), flush=True)\n"
            "time.sleep(30)\n"
        )
        res, _ = await self._run(script, idle_timeout=10, max_total=0.3)
        self.assertTrue(res["timed_out"])
        self.assertEqual(res["timed_out_kind"], "total")

    async def test_idle_still_kills_after_tool_done(self):
        # tool_result về rồi (pending_meta=0) mà stream im lặng tiếp ->
        # idle timeout quay lại bình thường, vẫn giết
        script = (
            "import json, time\n"
            "print(json.dumps({'type':'assistant','message':{'content':"
            "[{'type':'tool_use','name':'Bash','input':{}}]}}), flush=True)\n"
            "print(json.dumps({'type':'user','message':{'content':"
            "[{'type':'tool_result','tool_use_id':'t1','content':'ok'}]}}),"
            " flush=True)\n"
            "time.sleep(30)\n"
        )
        res, _ = await self._run(script, idle_timeout=0.3, max_total=None)
        self.assertTrue(res["timed_out"])
        self.assertEqual(res["timed_out_kind"], "idle")

    async def test_cancel_event_stops_run(self):
        # stream phát 1 event rồi kẹt (sleep dài); set cancel -> dừng ngay,
        # kind="cancel", process bị giết (không chờ hết sleep)
        script = (
            "import json\n"
            "print(json.dumps({'type':'assistant','message':{'content':"
            "[{'type':'text','text':'hi'}]}}), flush=True)\n"
            "import time; time.sleep(30)\n"
        )
        cancel = asyncio.Event()

        async def set_later():
            await asyncio.sleep(0.3)
            cancel.set()

        t0 = time.monotonic()
        setter = asyncio.ensure_future(set_later())
        res = await bot.run_claude_stream(
            [sys.executable, "-c", script], cwd=None,
            idle_timeout=60, max_total=60, on_event=lambda e: None,
            cancel=cancel,
        )
        await setter
        self.assertTrue(res["cancelled"])
        self.assertTrue(res["timed_out"])
        self.assertEqual(res["timed_out_kind"], "cancel")
        self.assertLess(time.monotonic() - t0, 10)  # không chờ đủ 30s

    async def test_stuck_instant_tool_killed(self):
        # tool_use Read (INSTANT_TOOLS) rồi stream im lặng -> quá
        # STUCK_TOOL_TIMEOUT => kind="stuck", stuck_tool="Read"
        script = (
            "import json\n"
            "print(json.dumps({'type':'assistant','message':{'content':"
            "[{'type':'tool_use','id':'t1','name':'Read',"
            "'input':{'file_path':'/x'}}]}}), flush=True)\n"
            "import time; time.sleep(30)\n"
        )
        with mock.patch.object(bot, "STUCK_TOOL_TIMEOUT", 0.3):
            t0 = time.monotonic()
            res, _ = await self._run(script, idle_timeout=60, max_total=60)
        self.assertTrue(res["timed_out"])
        self.assertEqual(res["timed_out_kind"], "stuck")
        self.assertEqual(res["stuck_tool"], "Read")
        self.assertLess(time.monotonic() - t0, 10)

    async def test_stuck_clock_anchors_at_line_read_time(self):
        # đồng hồ stuck phải tính từ lúc ĐỌC được tool_use, không phải từ đầu
        # vòng lặp trước đó. Kịch bản: stream im lặng 1.0s (claude đang nghĩ —
        # không phải kẹt), rồi tool_use Read xuất hiện. Code cũ lấy `now` đầu
        # vòng (trước quãng im lặng) làm mốc -> ngay khi xử lý dòng tool_use,
        # now - started = 1.0 >= 0.5 -> stuck oan. Code mới: stuck đúng hạn
        # sau 0.5s kể từ lúc đọc được dòng (~1.5s tổng).
        script = (
            "import json, time\n"
            "time.sleep(1.0)\n"
            "print(json.dumps({'type':'assistant','message':{'content':"
            "[{'type':'tool_use','id':'t1','name':'Read','input':{}}]}}),"
            "flush=True)\n"
            "time.sleep(30)\n"
        )

        async def fake_sleep(_s, *a, **kw):  # bỏ grace 2s của _force_kill
            return None

        with mock.patch.object(bot, "STUCK_TOOL_TIMEOUT", 0.5), \
                mock.patch.object(bot.asyncio, "sleep", fake_sleep):
            t0 = time.monotonic()
            res, _ = await self._run(script, idle_timeout=30, max_total=60)
            elapsed = time.monotonic() - t0
        self.assertTrue(res["timed_out"])
        self.assertEqual(res["timed_out_kind"], "stuck")
        # stuck phải xảy ra sau >= 1.0s im lặng + 0.5s cửa sổ stuck
        self.assertGreaterEqual(elapsed, 1.4)
        self.assertLess(elapsed, 5)  # không chờ hết 30s sleep

    async def test_eof_hang_killed_after_grace(self):
        # claude in result xong đóng stdout nhưng process vẫn sống (kẹt bước
        # dọn dẹp): không được chờ proc.wait() vĩnh viễn — hết EOF_GRACE thì
        # kill, kết quả đã về vẫn trả đúng.
        # os.close(1) thay vì sys.stdout.close(): stream chuẩn không chắc sở
        # hữu fd 1 (close() của nó không chắc giải phóng fd), mà EOF đòi hỏi
        # đầu ghi pipe phải đóng thật — close thô đảm bảo parent nhận EOF khi
        # process con vẫn sống.
        script = (
            "import json, os, time\n"
            "print(json.dumps({'type':'result','result':'ok'}), flush=True)\n"
            "os.close(1)\n"
            "time.sleep(30)\n"
        )

        async def fake_sleep(_s, *a, **kw):  # bỏ grace 2s của _force_kill
            return None

        with mock.patch.object(bot, "EOF_GRACE", 0.2), \
                mock.patch.object(bot.asyncio, "sleep", fake_sleep):
            t0 = time.monotonic()
            res, _ = await self._run(script, idle_timeout=10, max_total=60)
            elapsed = time.monotonic() - t0
        self.assertFalse(res["timed_out"])  # kết quả đã về — không phải timeout
        self.assertEqual(res["result"], "ok")
        self.assertIn(res["rc"], (-15, -9, 143, 137))  # bị kill sau grace
        self.assertLess(elapsed, 10)  # không chờ hết 30s sleep


class DockerKillTreeTest(unittest.IsolatedAsyncioTestCase):
    """Script giết cây process trong container (_docker_kill_script): quét
    /proc tìm root theo cmdline, BFS theo ppid, TERM -> grace -> KILL toàn bộ
    từ danh sách pid đã thu thập (process con mồ côi vẫn bị giết)."""

    SID = "TREETEST7f3a9c2e"

    def test_script_embeds_split_pattern_and_kill_phases(self):
        p = f"--session-id {self.SID}"
        script = bot._docker_kill_script([p])
        self.assertIsNotNone(script)
        # pattern LIÊN TỤC không được xuất hiện trong text script — nếu không,
        # root scan sẽ khớp chính cmdline của `sh -c <script>` và tự giết mình
        self.assertNotIn(p, script)
        # nhưng phải có dạng tách đôi nháy để sh ghép lại thành pattern đủ
        mid = len(p) // 2
        self.assertIn(f'"{p[:mid]}""{p[mid:]}"', script)
        # đủ pha: quét /proc, TERM, grace, KILL
        for frag in ("/proc/", "kill -TERM", "sleep 2", "kill -KILL"):
            self.assertIn(frag, script)

    def test_script_skips_unsafe_or_empty_patterns(self):
        self.assertIsNone(bot._docker_kill_script([]))
        # ký tự shell nguy hiểm -> bỏ qua hẳn (không nhúng vào script)
        self.assertIsNone(bot._docker_kill_script(['--session-id a"; rm -rf /']))
        self.assertIsNone(bot._docker_kill_script(["bad$pat"]))
        # pattern an toàn vẫn được giữ khi lẫn pattern không an toàn
        s = bot._docker_kill_script(["bad$pat", "--session-id abc123"])
        self.assertIsNotNone(s)
        self.assertIn("abc123", s)

    async def test_kills_tree_including_patternless_children(self):
        # cây giả giống claude thật: wrapper (cmdline chứa pattern sau exec -a)
        # + 2 sleep con KHÔNG chứa pattern trong cmdline — chính loại process
        # mà pkill -f bỏ sót. Chạy script thật qua sh trên máy này (cùng cơ
        # chế /proc như trong container).
        sid = self.SID
        wrapper = await asyncio.create_subprocess_exec(
            "bash", "-c",
            f'exec -a "claude --session-id {sid}" bash -c '
            f'"sleep 41 & sleep 42 & wait"',
            start_new_session=True,
        )
        try:
            await asyncio.sleep(0.6)
            #.pid sleep con theo ppid của wrapper (không phụ thuộc pattern)
            kids = []
            for d in Path("/proc").glob("[0-9]*"):
                try:
                    st = (d / "stat").read_bytes().decode(errors="replace")
                    cl = (d / "cmdline").read_bytes()
                except OSError:
                    continue
                st = st[st.rfind(")") + 2:]
                if st.split()[1] == str(wrapper.pid) and cl.startswith(b"sleep"):
                    kids.append(int(d.name))
            self.assertEqual(len(kids), 2)

            script = bot._docker_kill_script([f"--session-id {sid}"])
            await bot.run("sh", "-c", script, timeout=30)

            # wrapper phải chết theo signal
            wrc = await asyncio.wait_for(wrapper.wait(), 5)
            self.assertIn(wrc, (-15, -9, 143, 137))
            # sleeps phải biến mất (zombie có cmdline rỗng = đã chết)
            for _ in range(20):  # tối đa ~2s
                alive = []
                for kid in kids:
                    try:
                        if Path(f"/proc/{kid}/cmdline").read_bytes():
                            alive.append(kid)
                    except OSError:
                        pass
                if not alive:
                    break
                await asyncio.sleep(0.1)
            else:
                self.fail(f"sleep mồ côi còn sống sau kill: {alive}")
        finally:
            if wrapper.returncode is None:
                wrapper.kill()
                await wrapper.wait()


class TaskLogTest(unittest.IsolatedAsyncioTestCase):
    """Log task JSONL: lượt "làm task" ghi finished đầy đủ, hỏi đáp thuần ghi
    finished tối thiểu; exception giữa chừng vẫn phải có cặp started/finished."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="tg-claude-tasklog-"))
        self.ws = self.tmp / "ws"
        self.ws.mkdir()
        for attr, val in (("MAP_FILE", self.tmp / "sessions.json"),
                          ("HOST_WORKSPACE", self.ws)):
            p = mock.patch.object(bot, attr, val)
            p.start()
            self.addCleanup(p.stop)
        bot.locks.clear()

    def entries(self):
        path = bot.task_log_path()
        if not path.exists():
            return []
        return [json.loads(l) for l in
                path.read_text(encoding="utf-8").splitlines() if l.strip()]

    async def run_one(self, runner, msg):
        ctx = FakeContext()
        with mock.patch.object(bot, "run", runner), \
                mock.patch.object(bot, "run_claude_stream", runner.stream):
            await bot.handle(FakeUpdate(msg), ctx)
        return ctx

    async def test_task_turn_logged_with_usage_and_duration(self):
        runner = ClaudeRunner()
        runner.stream_tools = ["Edit", "Bash"]
        runner.stream_usage = {"input_tokens": 100, "output_tokens": 50,
                               "cache_read_input_tokens": 10,
                               "cache_creation_input_tokens": 5}
        runner.stream_turns = 4
        runner.stream_elapsed = 3.2
        msg = FakeMessage(text="sửa file A rồi chạy test giùm tôi")
        await self.run_one(runner, msg)
        es = self.entries()
        # ledger: mỗi lượt có cặp started -> finished
        self.assertEqual([e.get("event") for e in es], ["started", "finished"])
        e = es[-1]  # finished (dòng giàu thông tin)
        self.assertEqual(e["task"], "sửa file A rồi chạy test giùm tôi")
        self.assertEqual(e["summary"], "ok")  # out mặc định của ClaudeRunner
        self.assertEqual(e["tokens_in"], 100)
        self.assertEqual(e["tokens_out"], 50)
        self.assertEqual(e["cache_read"], 10)
        self.assertEqual(e["cache_write"], 5)
        self.assertEqual(e["duration_s"], 3.2)
        self.assertEqual(e["turns"], 4)
        self.assertEqual(e["tools"], ["Edit", "Bash"])
        self.assertEqual(e["rc"], 0)
        self.assertFalse(e["timed_out"])
        self.assertEqual(e["chat_id"], msg.chat_id)
        self.assertEqual(e["topic_id"], msg.message_thread_id)
        self.assertIn("session_id", e)
        self.assertIn("ts", e)

    async def test_long_task_truncated(self):
        runner = ClaudeRunner()
        runner.stream_tools = ["Write"]
        msg = FakeMessage(text="làm " + "x" * 500)
        await self.run_one(runner, msg)
        e = [x for x in self.entries() if x.get("event") == "finished"][0]
        self.assertLessEqual(len(e["task"]), 200)
        self.assertTrue(e["task"].endswith("…"))

    async def test_qa_turn_logs_minimal_not_rich(self):
        # hỏi đáp thuần (chỉ tool đọc/tìm, hoặc không dùng tool): vẫn có cặp
        # started/finished để ledger không lệch, nhưng finished TỐI THIỂU —
        # không summary/tokens (không coi là "làm task")
        r1 = ClaudeRunner()
        r1.stream_tools = ["Read", "Grep"]
        await self.run_one(r1, FakeMessage(text="hàm này làm gì?", chat_id=-11))
        # không dùng tool nào (trả lời text thuần) -> cũng ledger tối thiểu
        r2 = ClaudeRunner()
        await self.run_one(r2, FakeMessage(text="hello", chat_id=-12))
        es = self.entries()
        self.assertEqual([e.get("event") for e in es],
                         ["started", "finished", "started", "finished"])
        fins = [e for e in es if e.get("event") == "finished"]
        self.assertEqual(len(fins), 2)
        for e in fins:
            self.assertNotIn("summary", e)
            self.assertNotIn("tokens_in", e)

    async def test_timeout_turn_logged(self):
        runner = ClaudeRunner([(137, "", "")])
        runner.stream_tools = ["Bash"]
        runner.stream_elapsed = 601.0
        await self.run_one(runner, FakeMessage(text="review PR 73", chat_id=-13))
        es = self.entries()
        self.assertEqual([e.get("event") for e in es], ["started", "finished"])
        e = es[-1]
        self.assertTrue(e["timed_out"])
        self.assertEqual(e["rc"], 137)
        self.assertEqual(e["duration_s"], 601.0)

    async def test_log_failure_does_not_break_reply(self):
        runner = ClaudeRunner()
        runner.stream_tools = ["Edit"]
        msg = FakeMessage(text="viết cho tôi tập script", chat_id=-14)
        with mock.patch.object(bot, "append_task_log",
                               side_effect=OSError("đầy đĩa")):
            await self.run_one(runner, msg)
        self.assertEqual(msg.replies, ["ok"])  # vẫn trả lời bình thường

    async def test_stream_error_still_logs_finished(self):
        # exception giữa chừng (stream nổ) -> bắt buộc vẫn có finished để cặp
        # started/finished không lệch — hết bệnh "started mồ côi" 19/12
        class BoomRunner(ClaudeRunner):
            async def stream(self, *a, **kw):
                raise OSError("đĩa đầy")

        msg = FakeMessage(text="làm gì đó", chat_id=-15)
        await self.run_one(BoomRunner(), msg)
        es = self.entries()
        self.assertEqual([e.get("event") for e in es], ["started", "finished"])
        self.assertEqual(es[-1]["task"], "làm gì đó")
        self.assertEqual(msg.replies, ["Lỗi thực thi: đĩa đầy"])

    async def test_timeout_error_still_logs_finished(self):
        class BoomRunner(ClaudeRunner):
            async def stream(self, *a, **kw):
                raise asyncio.TimeoutError()

        msg = FakeMessage(text="lệnh kẹt", chat_id=-16)
        await self.run_one(BoomRunner(), msg)
        es = self.entries()
        self.assertEqual([e.get("event") for e in es], ["started", "finished"])
        self.assertEqual(msg.replies, ["Hết thời gian chờ."])


class LiveStatusTest(unittest.IsolatedAsyncioTestCase):
    def test_feed_tool_use_shows_command(self):
        st = bot.LiveStatus(FakeBot(), -1, None, None)
        st.feed({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Bash",
             "input": {"command": "npm test"}}]}})
        self.assertIn("npm test", st.tool)
        self.assertIn("💻", st.tool)

    def test_feed_tool_use_truncates_long_command(self):
        st = bot.LiveStatus(FakeBot(), -1, None, None)
        st.feed({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Bash",
             "input": {"command": "x" * 500}}]}})
        self.assertTrue(st.tool.endswith("…"))
        self.assertLessEqual(len(st.tool), 150)

    def test_feed_text_deltas_accumulate(self):
        st = bot.LiveStatus(FakeBot(), -1, None, None)
        for chunk in ("Xin ", "chào ", "bạn"):
            st.feed({"type": "stream_event", "event": {
                "type": "content_block_delta",
                "delta": {"type": "text_delta", "text": chunk}}})
        self.assertEqual(st.tail, "Xin chào bạn")
        self.assertIn("Đang viết", st.phase)

    def test_message_start_resets_tail(self):
        st = bot.LiveStatus(FakeBot(), -1, None, None)
        st.tail = "câu cũ"
        st.feed({"type": "stream_event", "event": {"type": "message_start"}})
        self.assertEqual(st.tail, "")

    def test_thinking_delta_ignored(self):
        st = bot.LiveStatus(FakeBot(), -1, None, None)
        st.feed({"type": "stream_event", "event": {
            "type": "content_block_delta",
            "delta": {"type": "thinking_delta", "text": "-secret-"}}})
        self.assertEqual(st.tail, "")

    def test_tool_result_clears_tool_line(self):
        st = bot.LiveStatus(FakeBot(), -1, None, None)
        st.tool = "💻 ls"
        st.feed({"type": "user", "message": {"content": [
            {"type": "tool_result", "content": "ok"}]}})
        self.assertEqual(st.tool, "")

    def test_tool_use_starts_elapsed_timer(self):
        # tool_use -> bắt đầu đếm thời lượng lệnh đang chạy (hiện trong _compose)
        st = bot.LiveStatus(FakeBot(), -1, None, None)
        st.feed({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Bash",
             "input": {"command": "pytest -x"}}]}})
        self.assertEqual(st._active_tools, 1)
        self.assertIsNotNone(st._tool_started)

    def test_long_tool_shows_duration_and_spinner(self):
        # lệnh chạy ~1h: phải hiện "1h 1p" thay vì giây thô, kèm glyph spinner
        # để tin trạng thái lúc nào cũng thay đổi -> biết là "còn sống"
        st = bot.LiveStatus(FakeBot(), -1, None, None)
        st.feed({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Bash",
             "input": {"command": "make build"}}]}})
        st._tool_started = time.monotonic() - 3700
        text = st._compose()
        # spinner + thời lượng phải nằm trên DÒNG TOOL (không phải ở đâu đó
        # trong tin) — regression xoá spinner khỏi dòng tool vẫn còn bắt được
        tool_line = next(ln for ln in text.split("\n") if "make build" in ln)
        self.assertIn("1h 1p", tool_line)
        self.assertTrue(any(ch in tool_line for ch in bot._SPINNER))

    def test_spinner_advances_per_edit_window(self):
        # spinner đổi glyph theo cửa sổ EDIT_INTERVAL: trong cùng cửa sổ phải
        # ổn định (không nhấp nháy), khác cửa sổ phải là glyph kế tiếp
        st = bot.LiveStatus(FakeBot(), -1, None, None)
        st.feed({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Bash",
             "input": {"command": "make build"}}]}})

        def spin_of(text):
            return next((ch for ch in text if ch in bot._SPINNER), "")

        t1 = 5000.0
        st._t0 = t1
        st._tool_started = t1 - 100
        with mock.patch.object(bot.time, "monotonic", return_value=t1):
            a1 = st._compose()
            a2 = st._compose()
        with mock.patch.object(bot.time, "monotonic",
                               return_value=t1 + bot.EDIT_INTERVAL):
            b = st._compose()
        self.assertEqual(a1, a2)  # cùng cửa sổ -> văn bản đứng yên
        self.assertNotEqual(spin_of(a1), spin_of(b))  # qua cửa sổ -> glyph mới

    def test_tool_result_clears_elapsed_timer(self):
        st = bot.LiveStatus(FakeBot(), -1, None, None)
        st.feed({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Bash", "input": {"command": "x"}}]}})
        self.assertIsNotNone(st._tool_started)
        st.feed({"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]}})
        self.assertEqual(st._active_tools, 0)
        self.assertIsNone(st._tool_started)

    def test_parallel_tools_count(self):
        # 2 tool_use song song -> đếm đúng; result về dần, timer xoá khi hết
        st = bot.LiveStatus(FakeBot(), -1, None, None)
        st.feed({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Bash", "input": {"command": "a"}},
            {"type": "tool_use", "name": "Read",
             "input": {"file_path": "/x"}}]}})
        self.assertEqual(st._active_tools, 2)
        st.feed({"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "a", "content": "1"}]}})
        self.assertEqual(st._active_tools, 1)
        self.assertIsNotNone(st._tool_started)  # vẫn còn tool chạy
        st.feed({"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "b", "content": "2"}]}})
        self.assertEqual(st._active_tools, 0)
        self.assertIsNone(st._tool_started)

    def test_parallel_tool_keeps_line_while_one_runs(self):
        # 2 tool song song: result đầu về, tool thứ hai vẫn chạy -> dòng tool +
        # spinner KHÔNG được biến mất khỏi tin trạng thái, và phải hiện số lệnh
        st = bot.LiveStatus(FakeBot(), -1, None, None)
        st.feed({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Read",
             "input": {"file_path": "/x"}},
            {"type": "tool_use", "name": "Bash",
             "input": {"command": "make build"}}]}})
        both = st._compose()
        self.assertIn("2 lệnh", both)  # đang có 2 tool chạy song song
        st.feed({"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "a", "content": "1"}]}})
        self.assertEqual(st._active_tools, 1)
        one = st._compose()
        self.assertTrue(st.tool)  # dòng tool được giữ
        self.assertIn("make build", one)
        self.assertNotIn("lệnh)", one)  # còn 1 tool -> không hiện số
        self.assertTrue(any(ch in one for ch in bot._SPINNER))

    def test_user_event_without_tool_result_clears_stale_tool(self):
        # user event không kèm tool_result (tin chèn thêm...):
        # - không có tool đang chạy -> xoá dòng tool cũ (stale)
        # - có tool đang chạy -> giữ nguyên dòng tool + spinner
        st = bot.LiveStatus(FakeBot(), -1, None, None)
        st.tool = "💻 ls"
        st.feed({"type": "user", "message": {"content": "tin nhắn chèn thêm"}})
        self.assertEqual(st.tool, "")
        st.feed({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Bash", "input": {"command": "x"}}]}})
        st.feed({"type": "user", "message": {"content": "ghi chú"}})
        self.assertEqual(st._active_tools, 1)
        self.assertIn("x", st.tool)

    def test_task_started_sets_phase(self):
        # claude 2.1+ phát system/task_started khi lệnh thực sự chạy
        st = bot.LiveStatus(FakeBot(), -1, None, None)
        st.feed({"type": "system", "subtype": "task_started",
                 "description": "Chạy bộ test tích hợp"})
        self.assertIn("Chạy bộ test tích hợp", st.phase)

    def test_reset_clears_tool_state(self):
        st = bot.LiveStatus(FakeBot(), -1, None, None)
        st.feed({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Bash", "input": {"command": "x"}}]}})
        st.reset()  # retry với flag còn lại: phải xoá sạch vết tool cũ
        self.assertEqual(st._active_tools, 0)
        self.assertIsNone(st._tool_started)
        self.assertEqual(st.tool, "")

    def test_compose_has_elapsed_tool_and_tail(self):
        st = bot.LiveStatus(FakeBot(), -1, None, None)
        st.tool = "💻 ls"
        st.tail = "nội dung đang viết"
        text = st._compose()
        self.assertIn("Đang làm việc", text)
        self.assertIn("💻 ls", text)
        self.assertIn("nội dung đang viết", text)
        self.assertLessEqual(len(text), bot.LIVE_LIMIT)

    def test_compose_shows_silence_line_when_stream_idle(self):
        st = bot.LiveStatus(FakeBot(), -1, None, None)
        # stream vừa im lặng >=60s -> phải hiện dòng "im lặng" để biết đang chờ
        st._last_event = time.monotonic() - 120
        text = st._compose()
        self.assertIn("im lặng", text)
        # có event mới -> hết im lặng, dòng biến mất
        st.feed({"type": "system", "subtype": "status", "status": "thinking"})
        self.assertNotIn("im lặng", st._compose())

    async def test_start_send_edit_delete_lifecycle(self):
        fb = FakeBot()
        st = bot.LiveStatus(fb, -7, 3, 999, tick=0.05)
        with mock.patch.object(bot, "EDIT_INTERVAL", 0.05):
            await st.start()
            await asyncio.sleep(0.05)
            self.assertEqual(len(fb.sent_messages), 1)
            chat_id, text, tid, reply_to, silent = fb.sent_messages[0]
            self.assertEqual((chat_id, tid, reply_to), (-7, 3, 999))
            self.assertTrue(silent)  # tin trạng thái phải im lặng, không notify
            self.assertIn("Đang làm việc", text)
            st.tail = "đang stream"
            await asyncio.sleep(0.2)
            self.assertTrue(any("đang stream" in t for _, t in fb.edits))
            msg_id = st._msg_id
            await st.stop()
            await st.delete_quiet()
        self.assertEqual(fb.deleted, [msg_id])

    async def test_delete_quiet_without_message_is_noop(self):
        fb = FakeBot()
        st = bot.LiveStatus(fb, -7, None, None)
        await st.delete_quiet()
        self.assertEqual(fb.deleted, [])

    async def test_send_failure_closes_silently(self):
        class BadBot(FakeBot):
            async def send_message(self, *a, **kw):
                raise RuntimeError("not enough rights")

        st = bot.LiveStatus(BadBot(), -7, None, None, tick=0.05)
        await st.start()
        await asyncio.sleep(0.15)
        await st.stop()  # không được raise
        self.assertEqual(st._msg_id, None)


class RunHelperTest(unittest.IsolatedAsyncioTestCase):
    """Test hàm run() với process thật."""

    async def test_run_captures_output(self):
        rc, out, err = await bot.run("echo", "hi", timeout=10)
        self.assertEqual(rc, 0)
        self.assertEqual(out, "hi")

    async def test_run_timeout_kills_process(self):
        t0 = time.monotonic()
        with self.assertRaises(asyncio.TimeoutError):
            await bot.run("sleep", "30", timeout=0.3)
        self.assertLess(time.monotonic() - t0, 5)  # không chờ đủ 30s

    async def test_run_cwd(self):
        d = str(Path(tempfile.mkdtemp()).resolve())
        rc, out, err = await bot.run("pwd", timeout=10, cwd=d)
        self.assertEqual(rc, 0)
        self.assertEqual(out, d)


if __name__ == "__main__":
    unittest.main(verbosity=2)