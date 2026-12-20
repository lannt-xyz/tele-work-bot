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
import signal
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
# stuck tool: tool tức thời (đọc file, grep...) kẹt quá số giây này => kẹt thật,
# giết + báo. Lệnh chạy dài thật (Bash...) nằm ngoài INSTANT_TOOLS nên không bị
# rule này đụng — đồng hồ idle của chúng vẫn tạm dừng như cũ.
_stuck_env = os.environ.get("CLAUDE_STUCK_TOOL_TIMEOUT", "").strip()
STUCK_TOOL_TIMEOUT = int(_stuck_env) if _stuck_env else 300
INSTANT_TOOLS = {"Read", "Grep", "Glob", "LS"}
# stream EOF (claude đóng stdout) nhưng process chưa chết: chờ tối đa bao nhiêu
# giây rồi mới kill — phòng claude kẹt bước dọn dẹp sau khi trả kết quả thì
# proc.wait() treo vĩnh viễn dù kết quả đã nằm trong tay.
EOF_GRACE = 5.0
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
# topic đang chạy: key -> {"cancel": Event}; `/stop` set Event để dừng lượt
running: dict[str, dict] = {}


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
        self._last_event = time.monotonic()  # event stream cuối -> dòng im lặng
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
        self._last_event = time.monotonic()  # có event => stream còn sống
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
        self._last_event = time.monotonic()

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
        # stream im lặng >=60s: báo thẳng để người theo dõi biết "đang chờ",
        # không phải bot chết. (Tool dài như Bash im lặng là bình thường —
        # dòng này chỉ nói sự thật, không kết luận lỗi.)
        silent = int(now - self._last_event)
        if silent >= 60:
            lines.append(f"📴 Stream im lặng {_dur(silent)}")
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
def _docker_kill_script(pats: list[str]) -> str | None:
    """Script POSIX sh chạy trong container để giết CÂY process theo pattern.

    pkill -f chỉ khớp process có pattern trong cmdline — con của claude
    (bash -c, npm, node...) không chứa session-id nên sống sót, mồ côi vào
    init và giữ workspace. Container không có pgrep/ps nên script quét thẳng
    /proc: (1) tìm root theo cmdline chứa pattern; (2) BFS tìm con qua ppid
    trong /proc/PID/stat; (3) TERM toàn bộ -> chờ 2s -> KILL toàn bộ từ danh
    sách pid đã thu thập (process con đã reparent sang init vẫn bị giết).

    Pattern được chèn kiểu tách đôi nháy ("--sess""ion-id <SID>") để chính
    cmdline của `sh -c <script>` không chứa pattern liên tục — nếu không script
    sẽ tự khớp root scan và tự giết mình giữa chừng.
    """
    terms = []
    for p in pats:
        if not p or any(ch in p for ch in "\"\\$`"):
            continue  # không an toàn để nhúng vào sh — bỏ qua pattern này
        _flag, _, sid = p.partition(" ")
        if not sid.strip():
            continue
        mid = len(p) // 2
        terms.append(f'"{p[:mid]}""{p[mid:]}"')
    if not terms:
        return None
    return (
        'ALL=""; SEEN=""\n'
        "for PAT in " + " ".join(terms) + "; do\n"
        '  for d in /proc/[0-9]*; do\n'
        '    c=${d#/proc/}\n'
        '    [ "$c" = "1" ] && continue\n'
        '    cmd=$(tr \'\\0\' \' \' < "$d/cmdline" 2>/dev/null) || continue\n'
        '    case "$cmd" in *"$PAT"*) ALL="$ALL $c"; SEEN="$SEEN $c" ;; esac\n'
        '  done\n'
        'done\n'
        'QUEUE="$ALL"; i=0\n'
        'while [ -n "$QUEUE" ] && [ "$i" -lt 16 ]; do\n'
        '  i=$((i+1))\n'
        '  KIDS=""\n'
        '  for d in /proc/[0-9]*; do\n'
        '    c=${d#/proc/}\n'
        '    r=$(cat "$d/stat" 2>/dev/null) || continue\n'
        '    r=${r##*)}\n'
        '    set -- $r\n'
        '    for p in $QUEUE; do\n'
        '      if [ "$2" = "$p" ]; then\n'
        '        case " $SEEN " in\n'
        '          *" $c "*) :\n'
        '            ;;\n'
        '          *) SEEN="$SEEN $c"; ALL="$ALL $c"; KIDS="$KIDS $c" ;;\n'
        '        esac\n'
        '      fi\n'
        '    done\n'
        '  done\n'
        '  QUEUE="$KIDS"\n'
        'done\n'
        'for p in $ALL; do kill -TERM "$p" 2>/dev/null; done\n'
        'sleep 2\n'
        'for p in $ALL; do kill -KILL "$p" 2>/dev/null; done\n'
    )


async def _docker_kill_tree(script: str) -> None:
    """Chạy script giết cây process trong container (best-effort: killpg phía
    host + `timeout -k` trong container vẫn là lớp bảo hiểm khi lỗi)."""
    try:
        await run("docker", "exec", CONTAINER, "sh", "-c", script, timeout=30)
    except Exception:
        log.warning("kill cây process trong container lỗi", exc_info=True)


async def _force_kill(proc: asyncio.subprocess.Process,
                      inner_pats: list[str]) -> None:
    """Dừng một lượt chạy: SIGTERM -> grace -> SIGKILL cho process group trong
    namespace này; docker mode còn giết CÂY process claude bên trong container.

    `proc.kill()` cũ chỉ giết đúng wrapper (`docker exec` client) rồi để claude
    trong container mồ côi giữ workspace. start_new_session=True lúc spawn cho
    phép killpg sạch; docker mode phải giết riêng bên trong container vì killpg
    không với tới process bên kia.

    Bên trong container, pkill -f theo session-id là không đủ: con của claude
    (bash -c, npm, node...) không có session-id trong cmdline nên sống sót.
    Thay vào đó chạy script POSIX sh (_docker_kill_script) quét /proc: tìm root
    theo cmdline, BFS theo ppid, TERM toàn bộ cây rồi mới KILL từ danh sách pid
    đã thu thập — process con đã mồ côi (reparent sang init) cũng bị giết.
    Script chạy song song với grace 2s phía host nên không kéo dài tổng thời
    gian dừng.
    """
    def _pg(sig: int) -> None:
        try:
            os.killpg(os.getpgid(proc.pid), sig)
        except (ProcessLookupError, PermissionError, OSError):
            pass

    _pg(signal.SIGTERM)
    tree_task = None
    if EXEC_MODE == "docker":
        script = _docker_kill_script(inner_pats)
        if script:
            tree_task = asyncio.ensure_future(_docker_kill_tree(script))
    await asyncio.sleep(2)  # grace: để nó chết đàng hoàng trước khi SIGKILL
    _pg(signal.SIGKILL)
    if tree_task is not None:
        await tree_task


async def run_claude_stream(cmd: list[str], cwd: str | None, idle_timeout: float,
                            on_event, max_total: float | None = None,
                            cancel: asyncio.Event | None = None) -> dict:
    """Chạy lệnh trả về NDJSON (claude --output-format stream-json).

    Đọc từng dòng; với mỗi event JSON hợp lệ gọi on_event(ev) (để cập nhật
    tin trạng thái). Không huỷ giữa chừng khi readline đang chờ — dùng
    asyncio.wait với task giữ nguyên để không mất dữ liệu partial.

    Hai giới hạn thời gian:
    - idle_timeout: stream im lặng quá số giây này -> coi như kẹt, giết
      (timed_out=True, kind "idle"). Mọi dòng output (kể cả noise không phải
      JSON) đều reset đồng hồ — claude còn nhả chữ thì không bị cắt.
      Ngoại lệ: khi pending_meta > 0 (tool_use đang chờ tool_result — lệnh
      Bash dài đang chạy) đồng hồ idle TẠM DỪNG, vì stream-json không output
      stdout của lệnh đang chạy nên im lặng lúc đó là bình thường; giết theo
      idle sẽ chết oan lệnh dài. Cái giá: claude kẹt giữa chừng một tool thì
      chỉ dừng được bởi max_total — từ stream không phân biệt được "lệnh thật
      sự đang chạy lâu" với "kẹt".
    - max_total: trần tuyệt đối mỗi lượt -> kind "total" (phòng loop vô hạn
      vẫn đều đặn nhả event). Đồng thời là backstop khi idle bị tạm dừng.
      max_total=None + có tool đang chạy -> không giới hạn thời gian (trách
      nhiệm của caller).
    - stuck: tool tức thời (INSTANT_TOOLS: Read/Grep/Glob/LS) kẹt quá
      STUCK_TOOL_TIMEOUT giây -> kind "stuck", giết + báo tool bị kẹt. Đây là
      lỗ hổng của "idle tạm dừng khi pending_meta>0": Read/Grep không bao giờ
      chạy lâu, stream kẹt quanh chúng = kẹt thật, khác Bash/Task (long-running)
      phải chờ.
    - cancel: Event từ `/stop`. Set -> kind "cancel", dừng sạch (kill group +
      kill cây process trong container) và trả về ngay, không chờ idle/total.

    Trả về: {rc, result, text, err, timed_out, timed_out_kind, cancelled,
             stuck_tool, is_error, tools, usage, num_turns, cost_usd, elapsed}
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
        # group riêng: killpg lúc dừng chạy sạch timeout/claude/lệnh con cùng
        # lượt (docker mode: client chết, claude trong container cần pkill)
        start_new_session=True,
    )
    # pattern để docker pkill claude bên trong container khi dừng giữa chừng
    inner_pats: list[str] = []
    for _flag in ("--session-id", "--resume"):
        if _flag in cmd:
            _i = cmd.index(_flag)
            if _i + 1 < len(cmd):
                inner_pats.append(f"{_flag} {cmd[_i + 1]}")
    err_task = asyncio.create_task(proc.stderr.read())
    result: str | None = None
    is_error = False
    text_parts: list[str] = []
    tools_used: list[str] = []
    usage: dict | None = None
    num_turns: int | None = None
    cost_usd: float | None = None
    timed_out = False
    timed_out_kind: str | None = None  # "idle" | "total" | "stuck" | "cancel"
    stuck_tool: str | None = None
    cancelled = False
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    last_event = t0
    # tool_use chưa có tool_result: id -> (name, giờ bắt đầu). Vừa là nguồn
    # "đồng hồ idle tạm dừng", vừa là căn cứ phát hiện kẹt tool tức thời.
    pending_meta: dict[str, tuple[str, float]] = {}
    cancel_fut = (asyncio.ensure_future(cancel.wait())
                  if cancel is not None else None)
    normal_exit = False  # True khi stream EOF (claude tự xong) -> không cần kill
    pending: asyncio.Task | None = None
    try:
        while True:
            now = loop.time()
            # Tool tức thời (Read/Grep/Glob/LS) kẹt quá trần => kẹt thật, giết.
            # Lệnh chạy dài thật (Bash/Task...) nằm ngoài INSTANT_TOOLS nên
            # không bị rule này đụng; đồng hồ idle của chúng vẫn tạm dừng bên dưới.
            for _tid, (_name, _started) in pending_meta.items():
                if _name in INSTANT_TOOLS and now - _started >= STUCK_TOOL_TIMEOUT:
                    timed_out = True
                    timed_out_kind = "stuck"
                    stuck_tool = _name
                    break
            if timed_out:
                break
            if cancel_fut is not None and cancel_fut.done():
                cancelled = True
                timed_out = True
                timed_out_kind = "cancel"
                break
            elapsed_total = now - t0
            idle_elapsed = now - last_event
            # Đang chờ tool_result (lệnh Bash/Task... đang chạy): stream im lặng
            # là BÌNH THƯỜNG, đồng hồ idle tạm dừng — chỉ còn trần tuyệt đối
            # ràng buộc. Không thì lệnh dài (> IDLE_TIMEOUT) bị giết nhầm.
            if pending_meta:
                remaining = (max_total - elapsed_total
                             if max_total is not None else float("inf"))
            elif max_total is None:
                remaining = idle_timeout - idle_elapsed
            else:
                remaining = min(idle_timeout - idle_elapsed,
                                max_total - elapsed_total)
            # Chặn trần chờ đúng hạn stuck-deadline để vòng sau bắt được kẹt ngay
            # lúc tới hạn (khi pending > 0 remaining có thể rất xa, stuck không
            # được kiểm tra).
            _stuck_in = [s + STUCK_TOOL_TIMEOUT - now
                         for (n, s) in pending_meta.values()
                         if n in INSTANT_TOOLS]
            if _stuck_in:
                remaining = min(remaining, min(_stuck_in))
            if remaining <= 0:
                timed_out = True
                timed_out_kind = ("total"
                                  if max_total is not None
                                  and elapsed_total >= max_total
                                  else "idle")
                break
            if pending is None:
                pending = asyncio.ensure_future(proc.stdout.readline())
            wait_set = {pending}
            if cancel_fut is not None:
                wait_set.add(cancel_fut)
            done, _ = await asyncio.wait(wait_set, timeout=remaining)
            if cancel_fut is not None and cancel_fut in done:
                cancelled = True
                timed_out = True
                timed_out_kind = "cancel"
                break
            if pending not in done:
                continue  # hết thời gian chờ -> vòng sau thoát
            line = pending.result()
            pending = None
            if not line:
                normal_exit = True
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
                        # pending về 0 sớm, đồng hồ idle quay lại giết nhầm
                        # lệnh đang chạy thật
                        if cb.get("name"):
                            tools_used.append(cb["name"])
                        _tid = cb.get("id") or f"anon-{len(pending_meta)}"
                        # mốc = lúc ĐỌC được dòng này (last_event), không phải
                        # `now` đầu vòng: sau một quãng im lặng dài, `now` cũ
                        # khiến tool tức thời bị tính là kẹt ngay khi vừa xuất
                        # hiện (stuck oan).
                        pending_meta[_tid] = (cb.get("name") or "?", last_event)
            elif ev.get("type") == "user":  # tool_result -> xoá pending tương ứng
                blocks = (ev.get("message") or {}).get("content") or []
                for cb in blocks:
                    if not (isinstance(cb, dict)
                            and cb.get("type") == "tool_result"):
                        continue
                    _rid = cb.get("tool_use_id")
                    if _rid in pending_meta:
                        del pending_meta[_rid]
                    elif pending_meta:
                        # không khớp id (lệch stream): gỡ cái cũ nhất để đếm
                        # không lệch, đồng hồ idle không quay lại giết oan
                        pending_meta.pop(next(iter(pending_meta)))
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
        if cancel_fut is not None:
            cancel_fut.cancel()
            try:
                await cancel_fut
            except (asyncio.CancelledError, Exception):
                pass
        if not normal_exit and proc.returncode is None:
            # dừng giữa chừng (idle/total/stuck/cancel): kill sạch cả group lẫn
            # claude trong container (proc.kill() cũ chỉ giết wrapper/docker-exec
            # client, để lại claude mồ côi giữ workspace). Stream EOF thì claude
            # tự xong, không kill.
            await _force_kill(proc, inner_pats)
            rc = await proc.wait()
        elif normal_exit and proc.returncode is None:
            # stream EOF nhưng process chưa chết: claude đóng stdout xong kẹt
            # bước dọn (hoặc process con giữ nó sống) — chờ tối đa EOF_GRACE
            # rồi kill, không để proc.wait() treo vĩnh viễn sau khi đã có
            # kết quả trong tay.
            try:
                rc = await asyncio.wait_for(proc.wait(), timeout=EOF_GRACE)
            except asyncio.TimeoutError:
                await _force_kill(proc, inner_pats)
                rc = await proc.wait()
        else:
            rc = await proc.wait()
        if pending is not None:
            pending.cancel()
            try:
                await pending
            except (asyncio.CancelledError, Exception):
                pass
        # stderr: chờ EOF có hạn. Process con còn sót giữ pipe stderr (process
        # nền detached, con mồ côi của tool) khiến stderr không bao giờ EOF sau
        # khi claude đã chết — chờ mãi là freeze vĩnh viễn ngay sau khi claude
        # xong việc: không finished, không reply, tin trạng thái tick mãi, topic
        # kẹt lock. Mọi đồng hồ an toàn (idle/total/stuck) đều nằm trong vòng
        # đọc đã thoát nên không phủ điểm này. Hết EOF_GRACE thì bỏ đọc.
        try:
            raw_err = await asyncio.wait_for(err_task, timeout=EOF_GRACE)
            err = raw_err.decode(errors="replace").strip()
        except asyncio.TimeoutError:
            err = ""
    return {
        "rc": rc,
        "result": result,
        "text": "\n".join(text_parts),
        "err": err,
        "timed_out": timed_out,
        "timed_out_kind": timed_out_kind,
        "cancelled": cancelled,
        "stuck_tool": stuck_tool,
        "is_error": is_error,
        "tools": list(dict.fromkeys(tools_used)),  # khử trùng, giữ thứ tự dùng
        "usage": usage,
        "num_turns": num_turns,
        "cost_usd": cost_usd,
        "elapsed": round(loop.time() - t0, 1),
    }


# ---------- log task ----------
# Mỗi lượt chạy ghi 1 dòng JSONL vào <workspace>/.tg-logs/tasks.jsonl.
# Lượt "làm task" (có tool thao tác, hoặc bị timeout/trần) ghi finished ĐẦY ĐỦ:
# summary, token, cost, tools. Lượt chỉ đọc/tìm (READ_ONLY_TOOLS) hoặc trả lời
# text không dùng tool nào — hỏi đáp thuần — vẫn ghi finished TỐI THIỂU
# (rc/tools/duration) để cặp started/finished không bao giờ lệch; chỉ thiếu
# summary/token. Tool lạ mặc định coi như "làm task" (thừa còn hơn thiếu).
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


def _log_finished_minimal(chat_id: int, thread_id: int, sid: str,
                          task_text: str, res: dict | None = None) -> None:
    """Ghi "finished" tối thiểu khi lượt chạy kết thúc bất thường (exception
    phía bot) — cặp started/finished không bao giờ lệch, kể cả khi handler
    hỏng trước khi kịp ghi log."""
    append_task_log({
        "event": "finished",
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "chat_id": chat_id,
        "topic_id": thread_id,
        "session_id": sid,
        "task": task_text,
        "rc": (res or {}).get("rc"),
        "tools": (res or {}).get("tools") or [],
        "duration_s": (res or {}).get("elapsed"),
    })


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
    if cmd == "/stop":  # dừng lượt đang chạy của Topic này
        entry = running.get(key)
        if entry is None:
            await say("Topic này không có tác vụ nào đang chạy.")
        else:
            entry["cancel"].set()
            await say("Đã gửi lệnh dừng tác vụ topic này.")
        return
    if cmd == "/start":
        await say(
            "Cầu nối Claude Code qua Telegram.\n"
            "• Nhắn tin/ảnh: gửi thẳng cho Claude, ngữ cảnh giữ theo từng Topic.\n"
            "• /new: xoá hội thoại Topic này, bắt đầu session mới.\n"
            "• /stop: dừng tác vụ đang chạy của Topic này."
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
            # nội dung lượt chạy: dùng chung cho started/finished (kể cả nhánh lỗi)
            task_text = _one_line(text or f"(kèm ảnh) {img_path}", 200)
            # đăng ký để /stop dừng được lượt này
            entry = {"cancel": asyncio.Event()}
            running[key] = entry
            # log "started" ngay đầu lượt: giữa chừng bị kill/restart vẫn còn
            # vết (trước đây chỉ ghi sau khi run return -> kill giữa chừng là
            # mất tích, không biết có lượt nào đang chạy).
            try:
                append_task_log({
                    "event": "started",
                    "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "chat_id": msg.chat_id,
                    "topic_id": thread_id,
                    "session_id": sid,
                    "task": task_text,
                })
            except Exception:
                log.warning("không ghi được task log started", exc_info=True)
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
                    cancel=entry["cancel"],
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
                    # nhận retry kể cả khi bị /stop giữa chừng (cancelled: rc
                    # âm, không output) — nếu không, tin báo lại là "Lỗi (exit
                    # N)" dù người dùng vừa chủ động dừng.
                    if (res2["rc"] in (0, 124, 137) or out2
                            or res2.get("cancelled")):
                        res, out = res2, out2
                rc = res["rc"]
                # claude đã chạy (kể cả bị deadline giết) -> session tồn tại
                if rc in (0, 124, 137) or res["timed_out"] or out:
                    mark_started(key, sid)
                if res.get("cancelled"):
                    reply = "Đã dừng tác vụ theo lệnh /stop."
                elif res["timed_out"] or rc in (124, 137):
                    # rc 124/137: timeout trong container nổ (= trần tuyệt đối);
                    # kind "idle": stream im lặng quá lâu; kind "stuck": tool
                    # tức thời kẹt
                    kind = res.get("timed_out_kind")
                    if kind == "idle":
                        reply = (f"Không có tiến trình {IDLE_TIMEOUT}s (có vẻ kẹt), "
                                 f"đã dừng tác vụ. Thử gửi lại hoặc chia nhỏ yêu cầu.")
                    elif kind == "stuck":
                        reply = (f"Tool {res.get('stuck_tool') or '?'} kẹt quá "
                                 f"{STUCK_TOOL_TIMEOUT}s, đã dừng tác vụ. "
                                 f"Thử gửi lại hoặc chia nhỏ yêu cầu.")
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
                            "event": "finished",
                            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                                time.gmtime()),
                            "chat_id": msg.chat_id,
                            "topic_id": thread_id,
                            "session_id": sid,
                            "task": task_text,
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
                    else:
                        # lượt hỏi đáp thuần: cũng ghi "finished" tối thiểu để
                        # cặp started/finished không lệch (tránh hiểu nhầm là
                        # bị kill giữa chừng)
                        _log_finished_minimal(msg.chat_id, thread_id, sid,
                                              task_text, res)
                except Exception:
                    log.warning("không ghi được task log", exc_info=True)
            except asyncio.TimeoutError:
                # best-effort: lượt này chết bất thường -> vẫn phải có finished
                # để ledger không còn dòng started mồ côi (bệnh của sự cố
                # 19/12). Lỗi ghi log không được che lỗi gốc.
                try:
                    _log_finished_minimal(msg.chat_id, thread_id, sid,
                                          task_text)
                except Exception:
                    log.warning("không ghi được task log finished (timeout)",
                                exc_info=True)
                mark_started(key, sid)
                reply = "Hết thời gian chờ."
            except Exception as exc:
                log.exception("run failed")
                try:
                    _log_finished_minimal(msg.chat_id, thread_id, sid,
                                          task_text)
                except Exception:
                    log.warning("không ghi được task log finished (lỗi)",
                                exc_info=True)
                reply = f"Lỗi thực thi: {exc}"
            finally:
                running.pop(key, None)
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
