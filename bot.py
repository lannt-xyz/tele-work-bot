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
TIMEOUT = int(os.environ.get("CLAUDE_TIMEOUT", "600"))  # giây, tính trong container
MAX_PARALLEL = int(os.environ.get("MAX_PARALLEL", "2"))
EXEC_MODE = os.environ.get("CLAUDE_EXEC_MODE", "docker").strip().lower()
if EXEC_MODE not in ("docker", "direct"):
    raise SystemExit(
        f"CLAUDE_EXEC_MODE phải là 'docker' hoặc 'direct' (nhận được: {EXEC_MODE!r})"
    )

UPLOAD_SUBDIR = ".tg-uploads"
IMG_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
MAP_FILE = Path(__file__).with_name("sessions.json")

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

            async def claude_run(f: list[str]) -> tuple[int, str, str]:
                return await run(
                    *prefix,
                    "timeout", "-k", "10", str(TIMEOUT),
                    "claude", "-p", prompt, *f, "--dangerously-skip-permissions",
                    timeout=TIMEOUT + 30,
                    cwd=cwd,
                )

            typing = asyncio.create_task(keep_typing(context.bot, msg.chat_id, tid))
            try:
                rc, out, err = await claude_run(flag)
                # claude đã chạy nhưng lỗi (không phải lỗi docker/timeout): trạng
                # thái session có thể lệch với cờ đang dùng -> thử lại một lần
                # với flag còn lại (--resume <-> --session-id) để tự chữa.
                if rc not in (0, 124, 137, 125, 126, 127) and not out:
                    other = ["--session-id", sid] if sess["started"] else ["--resume", sid]
                    rc2, out2, err2 = await claude_run(other)
                    if rc2 in (0, 124, 137) or out2:
                        rc, out, err = rc2, out2, err2
                if rc in (0, 124, 137) or out:  # claude đã chạy -> session tồn tại
                    mark_started(key, sid)
                if rc in (124, 137):
                    reply = f"Hết thời gian chờ ({TIMEOUT}s), đã dừng tác vụ."
                elif rc != 0 and not out:
                    reply = f"Lỗi (exit {rc}):\n{err[-3500:]}"
                else:
                    reply = out or "(Không có output)"
            except asyncio.TimeoutError:
                mark_started(key, sid)
                reply = "Hết thời gian chờ."
            except Exception as exc:
                log.exception("run failed")
                reply = f"Lỗi thực thi: {exc}"
            finally:
                typing.cancel()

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
