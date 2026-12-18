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

# env bắt buộc để import bot.py (đọc lúc import)
_TMP_ENV = tempfile.mkdtemp(prefix="tg-claude-test-env-")
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "test-token")
os.environ.setdefault("TELEGRAM_ALLOWED_USER_ID", "42")
os.environ.setdefault("HOST_WORKSPACE", _TMP_ENV)
os.environ.setdefault("CLAUDE_CONTAINER", "test-container")
os.environ.setdefault("BASALT_ADDR", "")
os.environ.setdefault("CLAUDE_TIMEOUT", "600")
os.environ.setdefault("MAX_PARALLEL", "2")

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

    async def send_chat_action(self, chat_id, action, message_thread_id=None):
        self.chat_actions.append((chat_id, action, message_thread_id))


class FakeContext:
    def __init__(self):
        self.bot = FakeBot()


class ClaudeRunner:
    """Thay bot.run: trả lời `docker inspect`/check basalt, ghi nhận lệnh claude.

    `results`: danh sách (rc, out, err) trả theo thứ tự cho mỗi lần gọi claude;
    hết danh sách thì mặc định (0, "ok", "").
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

    async def __call__(self, *cmd, timeout, cwd=None):
        if "inspect" in cmd:
            return (self.inspect_rc, self.inspect_out, "")
        if any("/dev/tcp/" in a for a in cmd):  # check basalt trong preflight
            return (self.basalt_rc, "", "")
        if any("command -v claude" in a for a in cmd):  # preflight direct mode
            return (self.claude_bin_rc, "", "")
        if "claude" in cmd:
            self.claude_calls.append(list(cmd))
            self.claude_cwds.append(cwd)
            if self.delay:
                await asyncio.sleep(self.delay)  # chỉ làm chậm phần claude
            return self.results.pop(0) if self.results else (0, "ok", "")
        return (0, "", "")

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

    def key_of(self, msg):
        return f"{msg.chat_id}:{msg.message_thread_id or 0}"

    async def run_handle(self, update, runner):
        with mock.patch.object(bot, "run", runner):
            await bot.handle(update, FakeContext())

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
            self.assertIn("Hết thời gian chờ", msg.replies[0])
            self.assertTrue(bot.get_session(self.key_of(msg))["started"])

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
        with mock.patch.object(bot, "run", runner):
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
        with mock.patch.object(bot, "run", runner):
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