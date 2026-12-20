"""Cầu nối Telegram Forum Topics -> Claude Code.

Mỗi Topic (chat_id:thread_id) = 1 session Claude Code riêng.

Hai chế độ chạy qua CLAUDE_EXEC_MODE:
- "docker" (mặc định): bot chạy trên host, gọi `docker exec` vào container
  claude (vd claude-cli-basalt).
- "direct": bot và claude CLI cùng một container (image tele-work-bot),
  gọi `claude` trực tiếp với cwd = HOST_WORKSPACE.
"""
import asyncio
import json
import logging
import os
import time
import uuid
from collections import defaultdict
from pathlib import Path

from telegram import Update
from telegram.constants import ChatAction
from telegram.error import RetryAfter
from telegram.ext import ApplicationBuilder, ContextTypes, MessageHandler, filters

BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
ALLOWED_USER_ID = int(os.environ["TELEGRAM_ALLOWED_USER_ID"])
_chat = os.environ.get("TELEGRAM_ALLOWED_CHAT_ID", "").strip()
ALLOWED_CHAT_ID = int(_chat) if _chat else None  # tuỳ chọn: khoá vào đúng 1 group
CONTAINER = os.environ.get("CLAUDE_CONTAINER", "claude-cli-basalt")
HOST_WORKSPACE = Path(os.environ["HOST_WORKSPACE"]).resolve()
BASALT_ADDR = os.environ.get("BASALT_ADDR", "").strip()  # vd "basalt-qwen4:8080"; trống = bỏ qua
# idle timeout: stream im lặng quá số giây này -> coi như kẹt, giết.
# Ngoại lệ: đang chờ tool_result (lệnh dài đang chạy) thì đồng hồ idle tạm
# dừng — claude không stream stdout của lệnh, im lặng lúc chạy là bình thường.
# Key cũ CLAUDE_TIMEOUT vẫn được đọc (thành idle) để tương thích .env hiện có.
_idle_env = os.environ.get("CLAUDE_IDLE_TIMEOUT", "").strip()
IDLE_TIMEOUT = int(_idle_env) if _idle_env else int(os.environ.get("CLAUDE_TIMEOUT", "600"))
# trần tuyệt đối mỗi lượt: phòng loop vô hạn vẫn nhả event đều đều
TOTAL_TIMEOUT = int(os.environ.get("CLAUDE_TOTAL_TIMEOUT", "3600"))
MAX_PARALLEL = int(os.environ.get("MAX_PARALLEL", "2"))
EXEC_MODE = os.environ.get("CLAUDE_EXEC_MODE", "docker").strip().lower()
if EXEC_MODE not in ("docker", "direct"):
    raise SystemExit(
        f"CLAUDE_EXEC_MODE phải là 'docker' hoặc 'direct' (nhận được: {EXEC_MODE!r})"
    )

UPLOAD_SUBDIR = ".tg-uploads"
LOG_SUBDIR = ".tg-logs"  # log task: <workspace>/.tg-logs/tasks.jsonl (JSONL)
IMG_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
MAP_FILE = Path(__file__).with_name("sessions.json")

# tin nhắn trạng thái "đang làm việc" (edit liên tục)
EDIT_INTERVAL = float(os.environ.get("TG_EDIT_INTERVAL", "1.5"))  # giây giữa 2 lần edit
LIVE_LIMIT = 3800  # trần độ dài tin trạng thái (Telegram: 4096)
TAIL_LIMIT = 2400  # phần text claude đang viết hiển thị trong tin trạng thái

_STATUS_LABEL = {
    "requesting": "Đang gọi model...",
    "thinking": "Đang suy nghĩ...",
}
_TOOL_ICON = {
    "Bash": "💻", "Read": "📖", "Write": "✍️", "Edit": "✏️",
    "Grep": "🔍", "Glob": "🔍", "Task": "🤖", "WebSearch": "🌐",
    "WebFetch": "🌐", "NotebookEdit": "📓",
}
# glyph xoay theo tick -> tin trạng thái lúc nào cũng "nhạy", khỏi nhìn như đơ
_SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"

log = logging.getLogger("tg-claude")
locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)  # 1 lock / topic
sem = asyncio.Semaphore(MAX_PARALLEL)  # giới hạn số claude chạy cùng lúc


# ---------- sessions.json: {"chat:thread": {"id": uuid, "started": bool}} ----------
def _load() -> dict:
    if MAP_FILE.exists():
        return json.loads(MAP_FILE.read_text(encoding="utf-8"))
    return {}


def _save(data: dict) -> None:
    tmp = MAP_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    tmp.replace(MAP_FILE)  # ghi nguyên tử


def get_session(key: str) -> dict:
    data = _load()
    if key not in data:
        data[key] = {"id": str(uuid.uuid4()), "started": False}
        _save(data)
    return dict(data[key])


def reset_session(key: str) -> None:
    data = _load()
    data.pop(key, None)  # tin kế tiếp sẽ tự tạo session mới bằng --session-id
    _save(data)


def mark_started(key: str, sid: str) -> None:
    data = _load()
    if data.get(key, {}).get("id") == sid:  # tránh ghi đè nếu giữa chừng đã /new
        data[key]["started"] = True
        _save(data)


# ---------- chạy lệnh ----------
async def run(*cmd: str, timeout: float, cwd: str | None = None) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=cwd,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise
    return (
        proc.returncode or 0,
        out.decode(errors="replace").strip(),
        err.decode(errors="replace").strip(),
    )


async def preflight() -> str | None:
    """Trả về thông báo lỗi nếu môi trường chưa sẵn sàng, ngược lại None."""
    if EXEC_MODE == "direct":
        # đã đang ở trong container có claude -> chỉ kiểm tra binary có mặt
        try:
            rc, _, _ = await run("bash", "-c", "command -v claude", timeout=5)
        except asyncio.TimeoutError:
            rc = 1
        if rc != 0:
            return "Claude CLI không tìm thấy trong container này."
    else:
        try:
            rc, out, _ = await run(
                "docker", "inspect", "-f", "{{.State.Running}}", CONTAINER, timeout=10
            )
        except asyncio.TimeoutError:
            return "Docker không phản hồi."
        if rc != 0 or out != "true":
            return f"Container {CONTAINER} không chạy."
    if BASALT_ADDR:
        host, _, port = BASALT_ADDR.partition(":")
        probe = ("timeout", "3", "bash", "-c", f"exec 3<>/dev/tcp/{host}/{port}")
        cmd = probe if EXEC_MODE == "direct" else ("docker", "exec", CONTAINER, *probe)
        try:
            rc, _, _ = await run(*cmd, timeout=8)
        except asyncio.TimeoutError:
            rc = 1
        if rc != 0:
            return f"basalt ({BASALT_ADDR}) không phản hồi - GPU có thể đang tắt."
    return None


async def keep_typing(bot, chat_id: int, thread_id: int | None) -> None:
    try:
        while True:
            await bot.send_chat_action(
                chat_id, ChatAction.TYPING, message_thread_id=thread_id
            )
            await asyncio.sleep(4)
    except Exception:  # kể cả CancelledError: dừng im lặng
        return


# ---------- tin nhắn trạng thái "đang làm việc" ----------
def _flat(s: str, n: int) -> str:
    """Gộp whitespace, cắt ngắn kèm dấu …"""
    s = " ".join(s.split())
    return s if len(s) <= n else s[: n - 1] + "…"


def _dur(sec: int) -> str:
    """Giây -> chuỗi ngắn gọn: 45s, 2p, 1p 5s, 1h 5p."""
    if sec < 60:
        return f"{sec}s"
    m, s = divmod(sec, 60)
    if m < 60:
        return f"{m}p {s}s" if s else f"{m}p"
    h, m = divmod(m, 60)
    return f"{h}h {m}p" if m else f"{h}h"


def _tool_line(name: str, inp) -> str:
    """Một dòng mô tả công cụ claude đang dùng, ví dụ '💻 npm test'."""
    icon = _TOOL_ICON.get(name, "🔧")
    detail = ""
    if isinstance(inp, dict):
        for k in ("command", "file_path", "notebook_path", "pattern", "path",
                  "url", "prompt", "description"):
            v = inp.get(k)
            if isinstance(v, str) and v.strip():
                detail = ": " + _flat(v, 110)
                break
    return f"{icon} {_flat(str(name), 30)}{detail}"


class LiveStatus:
    """Một tin nhắn edit liên tục cho biết bot đang làm gì.

    Nhận event từ claude (stream-json) qua feed() — đồng bộ, không await —
    còn việc gửi/edit Telegram do vòng lặp _tick() đảm nhiệm, bị giới hạn
    bởi EDIT_INTERVAL để không chạm rate limit.
    """

    def __init__(self, bot, chat_id: int, thread_id: int | None,
                 reply_to: int | None, tick: float = 0.5):
        self._bot = bot
        self._chat_id = chat_id
        self._thread_id = thread_id
        self._reply_to = reply_to
        self._tick_interval = tick
        self._t0 = time.monotonic()
        self._msg_id: int | None = None
        self._sent = ""
        self._last_edit = 0.0
        self._closed = False
        self._task: asyncio.Task | None = None
        # trạng thái hiển thị
        self.phase = "🚀 Đang khởi động Claude..."
        self.tool = ""
        self.tail = ""  # text của tin trả lời claude đang viết (hiện tại)
        self._active_tools = 0     # số tool_use chưa có tool_result
        self._tool_started = None  # monotonic: tool đang chạy bắt đầu lúc nào

    # --- cập nhật từ event stream (đồng bộ) ---
    def _begin_tool(self) -> None:
        self._active_tools += 1
        if self._tool_started is None:
            self._tool_started = time.monotonic()

    def _end_tool(self) -> None:
        self._active_tools = max(0, self._active_tools - 1)
        if self._active_tools == 0:
            self._tool_started = None

    def feed(self, ev: dict) -> None:
        t = ev.get("type")
        if t == "system":
            sub = ev.get("subtype")
            if sub == "status" and ev.get("status"):
                s = str(ev["status"])
                self.phase = f"📡 {_STATUS_LABEL.get(s, s)}"
            elif sub == "task_started":
                # lệnh Bash thực sự bắt đầu chạy (claude 2.1+ phát event này)
                desc = str(ev.get("description") or "").strip()
                if desc:
                    self.phase = f"⚙️ {_flat(desc, 80)}"
            elif sub == "task_notification" and ev.get("status") == "completed":
                self.phase = "🤔 Đang xử lý kết quả..."
        elif t == "stream_event":
            e = ev.get("event") or {}
            et = e.get("type")
            if et == "message_start":
                self.tail = ""  # bắt đầu một tin trả lời mới
            elif et == "content_block_start":
                cb = e.get("content_block") or {}
                if cb.get("type") == "tool_use":
                    self.tool = _tool_line(cb.get("name", "?"), {})
                    self.phase = "🔧 Đang dùng công cụ..."
                    if self._tool_started is None:
                        # đếm thời lượng sớm ngay khi bắt đầu stream tool_use
                        # (không đợi assistant event đầy đủ) để spinner hiện
                        # luôn; việc tăng _active_tools chỉ làm ở assistant
                        # event -> không đếm trùng
                        self._tool_started = time.monotonic()
            elif et == "content_block_delta":
                d = e.get("delta") or {}
                if d.get("type") == "text_delta":
                    self.tail += d.get("text", "")
                    self.phase = "✍️ Đang viết trả lời..."
        elif t == "assistant":
            # event đầy đủ: tool_use có input hoàn chỉnh -> mô tả chi tiết hơn
            for cb in (ev.get("message") or {}).get("content") or []:
                if not isinstance(cb, dict):
                    continue
                if cb.get("type") == "tool_use":
                    self.tool = _tool_line(cb.get("name", "?"), cb.get("input"))
                    self._begin_tool()
        elif t == "user":  # tool_result: công cụ đã chạy xong
            blocks = (ev.get("message") or {}).get("content") or []
            n = sum(1 for cb in blocks
                    if isinstance(cb, dict) and cb.get("type") == "tool_result")
            for _ in range(n):
                self._end_tool()
            if self._active_tools == 0:
                # hết tool đang chạy: xoá dòng tool. Tool song song (Read+Bash
                # cùng một message): result đầu về mà tool thứ hai vẫn chạy ->
                # KHÔNG được xoá dòng tool/spinner.
                self.tool = ""
                if n:
                    self.phase = "🤔 Đang xử lý kết quả..."

    def reset(self) -> None:
        """Xoá vết của lần chạy trước (dùng khi retry với flag còn lại)."""
        self.phase = "🔁 Thử lại..."
        self.tool = ""
        self.tail = ""
        self._active_tools = 0
        self._tool_started = None

    # --- gửi / edit tin nhắn ---
    def _compose(self) -> str:
        now = time.monotonic()
        lines = [f"⏳ Đang làm việc · {_dur(int(now - self._t0))}", self.phase]
        if self.tool:
            line = self.tool
            if self._tool_started is not None:
                # lệnh đang chạy: thêm spinner + thời lượng để biết "còn sống".
                # Spinner đổi một glyph mỗi cửa sổ EDIT_INTERVAL -> mỗi lần edit
                # tin trạng thái hiện glyph kế tiếp (mượt), không nhảy lung tung
                # như đồng hồ wall-clock 4Hz (edit chỉ 1.5s/lần).
                spin = _SPINNER[int(now / EDIT_INTERVAL) % len(_SPINNER)]
                line += f" · {spin} {_dur(int(now - self._tool_started))}"
                if self._active_tools > 1:
                    line += f" ({self._active_tools} lệnh)"
            lines.append(line)
        if self.tail:
            lines.append("┄" * 12)
            lines.append(self.tail[-TAIL_LIMIT:])
        return "\n".join(lines)[:LIVE_LIMIT]

    async def _tick(self) -> None:
        while not self._closed:
            text = self._compose()
            try:
                if self._msg_id is None:
                    m = await self._bot.send_message(
                        self._chat_id, text,
                        message_thread_id=self._thread_id,
                        reply_to_message_id=self._reply_to,
                        # im lặng: tin trạng thái không đẩy notification,
                        # edit cũng không notify — chỉ tin trả lời cuối mới ping
                        disable_notification=True,
                    )
                    self._msg_id = m.message_id
                    self._sent = text
                    self._last_edit = time.monotonic()
                elif (text != self._sent
                        and time.monotonic() - self._last_edit >= EDIT_INTERVAL):
                    await self._bot.edit_message_text(
                        text, self._chat_id, self._msg_id
                    )
                    self._sent = text
                    self._last_edit = time.monotonic()
            except RetryAfter as exc:  # flood limit: ngủ rồi thử lại ở nhịp sau
                await asyncio.sleep(exc.retry_after + 0.5)
            except Exception as exc:
                log.warning("không gửi được tin trạng thái: %s", exc)
                self._closed = True  # thiếu quyền gì đó -> im lặng mà chạy tiếp
            await asyncio.sleep(self._tick_interval)

    async def start(self) -> None:
        self._task = asyncio.create_task(self._tick())

    async def stop(self) -> None:
        self._closed = True
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass

    async def delete_quiet(self) -> None:
        if self._msg_id is not None:
            try:
                await self._bot.delete_message(self._chat_id, self._msg_id)
            except Exception:
                pass


# ---------- chạy claude dạng stream ----------
async def run_claude_stream(cmd: list[str], cwd: str | None, idle_timeout: float,
                            on_event, max_total: float | None = None) -> dict:
    """Chạy lệnh trả về NDJSON (claude --output-format stream-json).

    Đọc từng dòng; với mỗi event JSON hợp lệ gọi on_event(ev) (để cập nhật
    tin trạng thái). Không huỷ giữa chừng khi readline đang chờ — dùng
    asyncio.wait với task giữ nguyên để không mất dữ liệu partial.

    Hai giới hạn thời gian:
    - idle_timeout: stream im lặng quá số giây này -> coi như kẹt, giết
      (timed_out=True, kind "idle"). Mọi dòng output (kể cả noise không phải
      JSON) đều reset đồng hồ — claude còn nhả chữ thì không bị cắt.
      Ngoại lệ: khi pending_tools > 0 (tool_use đang chờ tool_result — lệnh
      Bash dài đang chạy) đồng hồ idle TẠM DỪNG, vì stream-json không output
      stdout của lệnh đang chạy nên im lặng lúc đó là bình thường; giết theo
      idle sẽ chết oan lệnh dài. Cái giá: claude kẹt giữa chừng một tool thì
      chỉ dừng được bởi max_total — từ stream không phân biệt được "lệnh thật
      sự đang chạy lâu" với "kẹt".
    - max_total: trần tuyệt đối mỗi lượt -> kind "total" (phòng loop vô hạn
      vẫn đều đặn nhả event). Đồng thời là backstop khi idle bị tạm dừng.
      max_total=None + có tool đang chạy -> không giới hạn thời gian (trách
      nhiệm của caller).

    Trả về: {rc, result, text, err, timed_out, timed_out_kind, is_error,
             tools, usage, num_turns, cost_usd, elapsed}
    - result:  trường `result` của event cuối (câu trả lời hoàn chỉnh)
    - text:    tổng text các tin assistant (phòng khi không có event result)
    - tools:   tên các tool claude đã dùng (thứ tự xuất hiện, khử trùng)
    - usage:   trường `usage` của event result (số token)
    - elapsed: giây wall-clock đo phía bot
    """
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=cwd,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    err_task = asyncio.create_task(proc.stderr.read())
    result: str | None = None
    is_error = False
    text_parts: list[str] = []
    tools_used: list[str] = []
    usage: dict | None = None
    num_turns: int | None = None
    cost_usd: float | None = None
    timed_out = False
    timed_out_kind: str | None = None  # "idle" | "total"
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    last_event = t0
    pending_tools = 0  # số tool_use chưa có tool_result (lệnh đang chạy)
    pending: asyncio.Task | None = None
    try:
        while True:
            now = loop.time()
            elapsed_total = now - t0
            idle_elapsed = now - last_event
            # Đang chờ tool_result (lệnh Bash/Task... đang chạy): stream im lặng
            # là BÌNH THƯỜNG, đồng hồ idle tạm dừng — chỉ còn trần tuyệt đối
            # ràng buộc. Không thì lệnh dài (> IDLE_TIMEOUT) bị giết nhầm.
            if pending_tools > 0:
                remaining = (max_total - elapsed_total
                             if max_total is not None else float("inf"))
            elif max_total is None:
                remaining = idle_timeout - idle_elapsed
            else:
                remaining = min(idle_timeout - idle_elapsed,
                                max_total - elapsed_total)
            if remaining <= 0:
                timed_out = True
                timed_out_kind = ("total"
                                  if max_total is not None
                                  and elapsed_total >= max_total
                                  else "idle")
                break
            if pending is None:
                pending = asyncio.ensure_future(proc.stdout.readline())
            done, _ = await asyncio.wait({pending}, timeout=remaining)
            if not done:
                continue  # hết thời gian chờ -> vòng sau thoát
            line = pending.result()
            pending = None
            if not line:
                break  # EOF: process đã exits
            last_event = loop.time()  # có dòng output (kể cả noise) -> còn sống
            s = line.decode(errors="replace").strip()
            if not s.startswith("{"):
                continue  # rác trên stdout (log wrapper...), bỏ qua
            try:
                ev = json.loads(s)
            except json.JSONDecodeError:
                continue
            if not isinstance(ev, dict):
                continue
            if ev.get("type") == "assistant":
                for cb in (ev.get("message") or {}).get("content") or []:
                    if not isinstance(cb, dict):
                        continue
                    if cb.get("type") == "text" and cb.get("text"):
                        text_parts.append(cb["text"])
                    elif cb.get("type") == "tool_use":
                        # đếm MỌI tool_use (kể cả không có name) để đối xứng
                        # với cách đếm tool_result bên dưới — lệch một cái là
                        # pending_tools về 0 sớm, đồng hồ idle quay lại giết
                        # nhầm lệnh đang chạy thật
                        if cb.get("name"):
                            tools_used.append(cb["name"])
                        pending_tools += 1
            elif ev.get("type") == "user":  # tool_result -> decrements pending
                blocks = (ev.get("message") or {}).get("content") or []
                n = sum(1 for cb in blocks
                        if isinstance(cb, dict)
                        and cb.get("type") == "tool_result")
                pending_tools = max(0, pending_tools - n)
            elif ev.get("type") == "result":
                r = ev.get("result")
                result = r if isinstance(r, str) else None
                is_error = bool(ev.get("is_error"))
                u = ev.get("usage")
                usage = u if isinstance(u, dict) else None
                num_turns = ev.get("num_turns")
                cost_usd = ev.get("total_cost_usd")
            on_event(ev)
    finally:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        rc = await proc.wait()
        if pending is not None:
            pending.cancel()
            try:
                await pending
            except (asyncio.CancelledError, Exception):
                pass
        err = (await err_task).decode(errors="replace").strip()
    return {
        "rc": rc,
        "result": result,
        "text": "\n".join(text_parts),
        "err": err,
        "timed_out": timed_out,
        "timed_out_kind": timed_out_kind,
        "is_error": is_error,
        "tools": list(dict.fromkeys(tools_used)),  # khử trùng, giữ thứ tự dùng
        "usage": usage,
        "num_turns": num_turns,
        "cost_usd": cost_usd,
        "elapsed": round(loop.time() - t0, 1),
    }


# ---------- log task ----------
# Mỗi lượt "làm task" ghi 1 dòng JSONL vào <workspace>/.tg-logs/tasks.jsonl.
# Lượt chỉ đọc/tìm (READ_ONLY_TOOLS) hoặc trả lời text không dùng tool nào
# -> hỏi đáp thuần, không ghi. Tool lạ mặc định coi như "làm task" (thừa
# còn hơn thiếu).
READ_ONLY_TOOLS = {"Read", "Grep", "Glob", "LS", "WebSearch", "WebFetch"}


def task_log_path() -> Path:
    return HOST_WORKSPACE / LOG_SUBDIR / "tasks.jsonl"


def _one_line(s: str, limit: int) -> str:
    s = " ".join((s or "").split())
    return s[: limit - 1] + "…" if len(s) > limit else s


def _should_log_task(res: dict) -> bool:
    """True nếu lượt này là "làm task": bị timeout/trần tuyệt đối, hoặc có
    tool thao tác (không nằm trong READ_ONLY_TOOLS)."""
    if res.get("timed_out") or res.get("rc") in (124, 137):
        return True
    return any(t not in READ_ONLY_TOOLS for t in res.get("tools") or [])


def append_task_log(entry: dict) -> None:
    path = task_log_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


# ---------- ảnh ----------
async def save_image(msg, thread_id: int) -> str | None:
    if msg.photo:
        item, ext = msg.photo[-1], ".jpg"
    elif msg.document and (msg.document.mime_type or "").startswith("image/"):
        item = msg.document
        ext = Path(item.file_name or "").suffix.lower()
        if ext not in IMG_EXTS:
            ext = ".jpg"
    else:
        return None

    tg_file = await item.get_file()
    target_dir = HOST_WORKSPACE / UPLOAD_SUBDIR / str(thread_id)
    target_dir.mkdir(parents=True, exist_ok=True)
    name = f"{item.file_unique_id}{ext}"
    await tg_file.download_to_drive(custom_path=target_dir / name)
    if EXEC_MODE == "direct":
        return str(target_dir / name)  # cùng filesystem: đường dẫn tuyệt đối thật
    return f"/workspace/{UPLOAD_SUBDIR}/{thread_id}/{name}"  # đường dẫn trong container claude


# ---------- handler ----------
async def handle(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user, msg = update.effective_user, update.effective_message
    if not user or not msg or user.id != ALLOWED_USER_ID:
        return
    if ALLOWED_CHAT_ID is not None and msg.chat_id != ALLOWED_CHAT_ID:
        return

    tid = msg.message_thread_id  # None nếu không phải topic
    thread_id = tid or 0
    key = f"{msg.chat_id}:{thread_id}"

    async def say(text: str) -> None:
        chunks = [text[i : i + 3900] for i in range(0, len(text), 3900)]
        for i, chunk in enumerate(chunks):
            if i:
                await asyncio.sleep(0.6)  # gửi tản ra, tránh giới hạn tốc độ
            try:
                await msg.reply_text(chunk, message_thread_id=tid)
            except RetryAfter as exc:  # flood limit: ngủ đúng số giây rồi gửi lại
                await asyncio.sleep(exc.retry_after + 0.5)
                await msg.reply_text(chunk, message_thread_id=tid)

    text = (msg.text or msg.caption or "").strip()
    cmd = text.split()[0].split("@")[0].lower() if text else ""
    if cmd == "/new":  # chấp nhận cả "/new@tenbot"
        reset_session(key)
        await say("Đã tạo session mới cho thread này.")
        return
    if cmd == "/start":
        await say(
            "Cầu nối Claude Code qua Telegram.\n"
            "• Nhắn tin/ảnh: gửi thẳng cho Claude, ngữ cảnh giữ theo từng Topic.\n"
            "• /new: xoá hội thoại Topic này, bắt đầu session mới."
        )
        return
    if cmd.startswith("/"):
        await say(
            "Lệnh này bot không hỗ trợ. Dùng /new để bắt đầu session mới; "
            "tin nhắn thường (không bắt đầu bằng /) gửi thẳng cho Claude."
        )
        return

    try:
        img_path = await save_image(msg, thread_id)
    except Exception as exc:
        await say(f"Không lưu được ảnh: {exc}")
        return

    if not text and not img_path:
        return

    parts = []
    if text:
        parts.append(text)
    if img_path:
        parts.append(f"Hãy đọc và phân tích ảnh tại đường dẫn:\n- {img_path}")
    prompt = "\n\n".join(parts)
    if prompt.startswith("-"):
        prompt = " " + prompt  # tránh bị hiểu là cờ CLI

    lock = locks[key]
    if lock.locked():
        await say("Topic này đang chạy tác vụ khác, tin này xếp hàng chờ.")

    async with lock:
        problem = await preflight()
        if problem:
            await say(problem)
            return

        async with sem:
            sess = get_session(key)
            sid = sess["id"]
            flag = ["--resume", sid] if sess["started"] else ["--session-id", sid]

            if EXEC_MODE == "direct":
                prefix: list[str] = []  # claude CLI nằm sẵn trong container này
                cwd = str(HOST_WORKSPACE)
            else:
                prefix = ["docker", "exec", "-w", "/workspace", CONTAINER]
                cwd = None

            status = LiveStatus(context.bot, msg.chat_id, tid, msg.message_id)

            async def claude_run(f: list[str]) -> dict:
                return await run_claude_stream(
                    # timeout trong container = trần tuyệt đối (SIGTERM, quá 10s
                    # thì SIGKILL); max_total=N+30 của bot là backstop nếu lệnh
                    # timeout trong container hỏng
                    [*prefix,
                     "timeout", "-k", "10", str(TOTAL_TIMEOUT),
                     "claude", "-p", prompt, *f,
                     "--output-format", "stream-json", "--verbose",
                     "--include-partial-messages",
                     "--dangerously-skip-permissions"],
                    cwd=cwd, idle_timeout=IDLE_TIMEOUT,
                    max_total=TOTAL_TIMEOUT + 30, on_event=status.feed,
                )

            typing = asyncio.create_task(keep_typing(context.bot, msg.chat_id, tid))
            await status.start()
            try:
                res = await claude_run(flag)
                out = res["result"] or res["text"] or status.tail.strip()
                # claude đã chạy nhưng lỗi (không phải lỗi docker/timeout): trạng
                # thái session có thể lệch với cờ đang dùng -> thử lại một lần
                # với flag còn lại (--resume <-> --session-id) để tự chữa.
                # Hết deadline nội bộ (timed_out) thì không retry.
                if (res["rc"] not in (0, 124, 137, 125, 126, 127)
                        and not res["timed_out"] and not out):
                    status.reset()
                    other = ["--session-id", sid] if sess["started"] else ["--resume", sid]
                    res2 = await claude_run(other)
                    out2 = res2["result"] or res2["text"] or status.tail.strip()
                    if res2["rc"] in (0, 124, 137) or out2:
                        res, out = res2, out2
                rc = res["rc"]
                # claude đã chạy (kể cả bị deadline giết) -> session tồn tại
                if rc in (0, 124, 137) or res["timed_out"] or out:
                    mark_started(key, sid)
                if res["timed_out"] or rc in (124, 137):
                    # rc 124/137: timeout trong container nổ (= trần tuyệt đối);
                    # kind "idle": stream im lặng quá lâu (= kẹt)
                    if res.get("timed_out_kind") == "idle":
                        reply = (f"Không có tiến trình {IDLE_TIMEOUT}s (có vẻ kẹt), "
                                 f"đã dừng tác vụ. Thử gửi lại hoặc chia nhỏ yêu cầu.")
                    else:
                        reply = (f"Tác vụ chạy quá trần tuyệt đối {TOTAL_TIMEOUT}s, "
                                 f"đã dừng tác vụ. Task dài thật sự thì tăng "
                                 f"CLAUDE_TOTAL_TIMEOUT trong .env.")
                elif rc != 0 and not out:
                    reply = f"Lỗi (exit {rc}):\n{res['err'][-3500:]}"
                else:
                    reply = out or "(Không có output)"

                # log JSONL nếu là lượt "làm task" (hỏi đáp thuần không ghi);
                # lỗi ghi log không được làm hỏng phản hồi
                try:
                    if _should_log_task(res):
                        u = res.get("usage") or {}
                        append_task_log({
                            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                                time.gmtime()),
                            "chat_id": msg.chat_id,
                            "topic_id": thread_id,
                            "session_id": sid,
                            "task": _one_line(text or f"(kèm ảnh) {img_path}",
                                              200),
                            "summary": _one_line(out, 300),
                            "tokens_in": u.get("input_tokens"),
                            "tokens_out": u.get("output_tokens"),
                            "cache_read": u.get("cache_read_input_tokens"),
                            "cache_write": u.get("cache_creation_input_tokens"),
                            "cost_usd": res.get("cost_usd"),
                            "duration_s": res.get("elapsed"),
                            "turns": res.get("num_turns"),
                            "tools": res.get("tools") or [],
                            "rc": res.get("rc"),
                            "timed_out": bool(res.get("timed_out"))
                            or res.get("rc") in (124, 137),
                        })
                except Exception:
                    log.warning("không ghi được task log", exc_info=True)
            except asyncio.TimeoutError:
                mark_started(key, sid)
                reply = "Hết thời gian chờ."
            except Exception as exc:
                log.exception("run failed")
                reply = f"Lỗi thực thi: {exc}"
            finally:
                typing.cancel()
                await status.stop()
                await status.delete_quiet()  # tin trạng thái chỉ để báo tiến độ

        await say(reply)


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    app = (
        ApplicationBuilder()
        .token(BOT_TOKEN)
        .concurrent_updates(True)  # các topic chạy song song, lock theo topic
        .build()
    )
    app.add_handler(
        MessageHandler(filters.TEXT | filters.PHOTO | filters.Document.IMAGE, handle)
    )
    app.run_polling()


if __name__ == "__main__":
    main()
