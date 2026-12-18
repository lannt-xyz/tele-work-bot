# Kế hoạch: điều khiển Claude Code (basalt) từ điện thoại qua Telegram Forum Topics

Bản đầy đủ, đã sửa qua 2 vòng review. Chạy local trên máy host (cùng máy với GPU/basalt), không dùng Pi.
Từ bản này có thêm gói Docker: 1 image chứa cả bot lẫn claude CLI (mục 8), chạy chế độ cũ trên host vẫn hỗ trợ.

## 1. Kiến trúc

- **Giao diện:** 1 Group Telegram bật Topics. Mỗi Topic (`chat_id:thread_id`) map 1-1 với một `session_id` Claude Code trong `sessions.json`, nên các luồng việc không lẫn ngữ cảnh.
- **Cầu nối `bot.py`** (chạy trên host): nhận text và ảnh, kiểm tra `ALLOWED_USER_ID`, lưu ảnh vào thư mục workspace trên host (đã mount vào `/workspace`), rồi `docker exec` vào container `claude-cli-basalt`.
- **Agent `claude-cli-basalt`:** chạy non-root (1000:1000), cwd `/workspace`, dùng `--session-id` ở lượt đầu và `--resume` ở các lượt sau, kèm `--dangerously-skip-permissions`. Đọc ảnh trực tiếp bằng vision của basalt.
- **Vì sao không dùng Pi:** GPU phải bật mới chạy được basalt, nên tách CLI sang Pi không thêm lợi ích gì, chỉ thêm một điểm hỏng. Container đã cô lập sẵn.
- **Đóng gói Docker (khuyến nghị):** image `tele-work-bot` chứa cả bot lẫn claude CLI, chạy `CLAUDE_EXEC_MODE=direct` — gọi `claude` trực tiếp trong cùng container, không cần container claude riêng (mục 8 + `README.md`). Kiến trúc `docker exec` ở trên là chế độ cũ, vẫn chạy được với `CLAUDE_EXEC_MODE=docker`.

## 2. Các điểm đã sửa so với bản đầu

| Vấn đề | Cách xử lý |
|---|---|
| `/new` gán uuid chưa tồn tại rồi `--resume` bị lỗi | `/new` xoá key, tin sau tự tạo session mới bằng `--session-id` |
| Trong group Telegram gửi `/new@tenbot` | So khớp sau khi bỏ phần `@...` |
| `subprocess.run` chặn event loop tới 300s | Dùng `asyncio.create_subprocess_exec`, `concurrent_updates(True)`, lock theo topic, `Semaphore(2)` giới hạn số claude chạy cùng lúc |
| Timeout chỉ kill `docker exec`, claude trong container vẫn chạy | Bọc `timeout -k 10 N claude ...` ngay trong container |
| Lượt đầu lỗi/timeout thì mất session | Lưu session trước khi chạy, có cờ `started` để chọn `--session-id` hay `--resume` |
| basalt/GPU tắt thì treo rồi lỗi khó hiểu | `preflight()` kiểm tra container và (tuỳ chọn) kết nối tới basalt, báo ngay trong topic |
| Token nằm trong unit file ai cũng đọc được | Dùng `EnvironmentFile` với `chmod 600` |
| `pip install` bị chặn trên Ubuntu/Debian mới | Dùng venv |
| Chưa xử lý ảnh gửi dạng file | Nhận thêm `Document.IMAGE` |
| Ghi `sessions.json` không an toàn khi chạy song song | Đọc lại trước mỗi lần ghi, ghi qua file tạm rồi rename |
| Claude lỗi giữa chừng tạo session nhưng `started=false` → lần sau `--session-id` kẹt | Claude lỗi mà không phải lỗi docker → tự chạy lại một lần với flag còn lại |
| `/start` và lệnh lạ khác bị gửi thẳng cho Claude | `/start` → trợ giúp; lệnh `/...` khác → báo không hỗ trợ, không gọi claude |
| Nhiều chunk trả lời dài gửi liên tiếp dễ dính 429 | Ngủ 0.6s giữa các chunk; dính `RetryAfter` thì ngủ đúng `retry_after` rồi gửi lại |
| Triển khai thủ công: venv + systemd + container claude tự tạo | Gói 1 Docker image chứa bot + claude CLI (`CLAUDE_EXEC_MODE=direct`), chạy bằng docker compose (mục 8) |

## 3. Triển khai

### Bước 1: Bot Telegram và group

1. Chat với @BotFather, `/newbot` để lấy `TELEGRAM_BOT_TOKEN`.
2. Tắt Group Privacy: @BotFather → `/mybots` → chọn bot → Bot Settings → Group Privacy → Turn off.
3. Chat với @userinfobot để lấy `TELEGRAM_ALLOWED_USER_ID`.
4. Tạo 1 group riêng, thêm bot và cấp quyền Admin. Vào Edit Group → Topics → bật ON.
5. (Tuỳ chọn) Lấy chat id của group (số âm, dạng `-100...`) để điền `TELEGRAM_ALLOWED_CHAT_ID`, khoá bot vào đúng group này.
6. Bật xác thực 2 bước cho tài khoản Telegram. Ai chiếm được tài khoản này là điều khiển được container.

### Bước 2: Kiểm tra container và workspace

```bash
docker ps --filter name=claude-cli-basalt
docker exec claude-cli-basalt which claude
docker inspect -f '{{range .Mounts}}{{.Source}} -> {{.Destination}}{{"\n"}}{{end}}' claude-cli-basalt
```

- Ghi lại đường dẫn host đang mount vào `/workspace`, đó là `HOST_WORKSPACE`.
- Nếu claude nằm ở `/home/node/.npm-global/bin`, đảm bảo PATH trong container có thư mục đó (lệnh `which claude` ở trên chạy được là ổn).
- `~/.claude` trong container phải nằm trên volume. Nếu không, recreate container là mất hết session `--resume`.
- UID của user host chạy bot nên là 1000 để container (1000:1000) đọc ghi được `.tg-uploads`.
- Container cần có lệnh `timeout` (image Debian/Ubuntu có sẵn). Nếu dùng Alpine/busybox thì cú pháp khác, cần chỉnh.
- Muốn dùng `preflight` kiểm tra basalt thì container cần có `bash`. Nếu không có, bỏ trống `BASALT_ADDR`.

### Bước 3: Cài đặt bot

```bash
python3 --version  # cần >= 3.10: code dùng kiểu hợp `int | None`, 3.8/3.9 không chạy được
mkdir -p ~/claude-tg-bot && cd ~/claude-tg-bot
python3 -m venv .venv
.venv/bin/pip install "python-telegram-bot>=21"
```

Lưu file `bot.py` bên dưới vào `~/claude-tg-bot/bot.py`.

### Bước 4: Chạy thử

```bash
export TELEGRAM_BOT_TOKEN="<bot_token>"
export TELEGRAM_ALLOWED_USER_ID="<user_id>"
export HOST_WORKSPACE="<duong_dan_workspace_tren_host>"
export BASALT_ADDR="basalt-qwen4:8080"   # tuỳ chọn
.venv/bin/python bot.py
```

Nhắn thử trong một Topic, thấy trả lời là ổn. Dừng bằng Ctrl+C.

### Bước 5: Chạy nền bằng systemd

Tạo file env (chỉ root đọc được):

```bash
sudo tee /etc/claude-tg-bot.env >/dev/null <<'EOF'
TELEGRAM_BOT_TOKEN=<bot_token>
TELEGRAM_ALLOWED_USER_ID=<user_id>
TELEGRAM_ALLOWED_CHAT_ID=
CLAUDE_CONTAINER=claude-cli-basalt
HOST_WORKSPACE=<duong_dan_workspace_tren_host>
BASALT_ADDR=basalt-qwen4:8080
CLAUDE_TIMEOUT=600
MAX_PARALLEL=2
EOF
sudo chmod 600 /etc/claude-tg-bot.env
```

Tạo `/etc/systemd/system/claude-tg-bot.service`:

```ini
[Unit]
Description=Telegram Forum Thread Bridge for Claude CLI
After=docker.service network-online.target
Requires=docker.service
Wants=network-online.target

[Service]
Type=simple
User=lanntxyz
WorkingDirectory=/home/lanntxyz/claude-tg-bot
EnvironmentFile=/etc/claude-tg-bot.env
ExecStart=/home/lanntxyz/claude-tg-bot/.venv/bin/python /home/lanntxyz/claude-tg-bot/bot.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
```

User `lanntxyz` phải thuộc group `docker`. Kích hoạt:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now claude-tg-bot
journalctl -u claude-tg-bot -f
```

## 4. `bot.py`

```python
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
```

Biến môi trường:

| Biến | Bắt buộc | Ý nghĩa |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | có | Token từ BotFather |
| `TELEGRAM_ALLOWED_USER_ID` | có | ID Telegram của bạn |
| `HOST_WORKSPACE` | có | Thư mục host mount vào `/workspace` |
| `TELEGRAM_ALLOWED_CHAT_ID` | không | Khoá vào đúng 1 group |
| `CLAUDE_CONTAINER` | không | Mặc định `claude-cli-basalt` |
| `BASALT_ADDR` | không | `host:port` để kiểm tra basalt trước khi chạy |
| `CLAUDE_TIMEOUT` | không | Giây, mặc định 600 |
| `MAX_PARALLEL` | không | Số claude chạy cùng lúc, mặc định 2 |

## 5. Checklist nghiệm thu

1. **Cô lập theo topic:** tạo 2 Topic, nói 2 ngữ cảnh khác nhau, nhắn tiếp ở từng topic. `sessions.json` phải có 2 id riêng và không lẫn.
2. **`/new`:** gõ `/new` ở một topic, rồi nhắn tiếp. Topic đó phải bắt đầu ngữ cảnh mới, các topic khác giữ nguyên. Thử cả `/new@tenbot`.
3. **Ảnh:** gửi ảnh chụp màn hình kèm caption. File phải nằm ở `workspace/.tg-uploads/<thread_id>/...` và Claude trả lời đúng topic. Thử thêm ảnh gửi dạng file.
4. **Song song:** gửi việc dài ở 2 topic cùng lúc, cả hai chạy; gửi 2 tin liên tiếp trong 1 topic thì tin sau xếp hàng.
5. **Timeout:** đặt `CLAUDE_TIMEOUT=20` tạm thời, giao việc dài. Bot báo hết thời gian và tiến trình claude biến mất (`docker top claude-cli-basalt` chạy từ host — không cần `ps` trong container).
6. **GPU tắt:** tắt basalt, nhắn thử. Bot phải báo ngay là basalt không phản hồi, không treo.
7. **Khởi động lại:** `sudo systemctl restart claude-tg-bot`, nhắn tiếp trong topic cũ vẫn giữ ngữ cảnh (kiểm tra `--resume` còn hoạt động).
8. **Người lạ:** tài khoản khác nhắn vào group thì bot im lặng.
9. **Lệnh lạ:** `/start` hiện trợ giúp; `/help` hoặc lệnh bất kỳ báo không hỗ trợ và không gọi claude.

## 6. Lưu ý vận hành

- **An toàn:** container chạy `--dangerously-skip-permissions`, nên lớp bảo vệ duy nhất là kiểm tra user id (và chat id nếu bật). Giữ token trong file `chmod 600`, bật 2FA Telegram, chỉ mount những thư mục cần thiết vào container.
- **Memory của agent:** mọi topic dùng chung `CLAUDE.md` ở `/workspace`. Thông tin muốn nhớ lâu thì ghi ở đó. `/new` chỉ xoá hội thoại, không xoá `CLAUDE.md`. Session dài nạp lại cả transcript nên chậm dần, gặp thì `/new`.
- **Session kẹt:** claude lỗi giữa chừng thường được tự chữa (bot tự chạy lại flag còn lại); nếu vẫn kẹt — lỗi "session đã tồn tại" / "không tìm thấy" — gõ `/new` để reset.
- **Prompt trong `ps`:** prompt đi qua argv nên thấy được trong `ps` trên host lúc đang chạy — chấp nhận được với máy đơn người dùng.
- **Crash giữa chừng:** tin chưa ack sẽ được Telegram gửi lại khi bot khởi động → cùng một prompt có thể chạy 2 lần (hiếm, cùng session nên thường vô hại).
- **Git:** nếu `/workspace` là git repo thì thêm `.tg-uploads/` vào `.gitignore` cho khỏi commit ảnh Telegram.
- **Dọn ảnh cũ:** thêm cron, ví dụ chạy hằng ngày:
  `find <HOST_WORKSPACE>/.tg-uploads -type f -mtime +7 -delete`
- **Chưa xử lý:** album nhiều ảnh (mỗi ảnh thành một lần chạy riêng, caption chỉ ở ảnh đầu). Nếu hay dùng thì thêm gom nhóm theo `media_group_id`.
- **Phụ thuộc:** `python-telegram-bot` từ bản 21 trở lên (cần cho tham số `message_thread_id`).

## 7. Unit tests

`test_bot.py` — 33 test, chạy từ thư mục này:

```bash
python3 -m unittest test_bot -v   # cần Python >= 3.10
```

- Không cần cài `python-telegram-bot` để chạy test: nếu thiếu, package `telegram` được stub ngay trong `test_bot.py` (test chỉ kiểm tra logic bot, không kiểm thử thư viện). Khi chạy bot thật thì vẫn cần cài PTB >= 21.
- `bot.run` được thay bằng `ClaudeRunner` (script kết quả theo thứ tự, ghi lại argv của `claude`) nên không cần Docker/container thật.
- Độ phủ: vòng đời session (`sessions.json`, `/new`, `mark_started` không hồi sinh key đã xoá), luồng `--session-id` → `--resume`, tự chữa flag khi claude lỗi (thử lại flag còn lại, không retry với rc 124/125/126/127/137), preflight cả 2 chế độ (container/basalt/claude-binary), lưu ảnh (photo lớn nhất, document image, lỗi tải ảnh, đường dẫn direct mode), kiểm soát truy cập (user/group), chunk 3900 ký tự + `RetryAfter`, xếp hàng theo lock topic, race `/new` giữa lúc tin đang chạy, và `run()` với process thật (echo + timeout kill + cwd).

## 8. Đóng gói Docker

Image `tele-work-bot` (`Dockerfile`) chứa trọn bộ, không cần container claude riêng:

- **bot.py**: python 3.11 (Debian bookworm) chạy trong venv `/opt/venv` + `python-telegram-bot>=21`.
- **claude CLI**: `npm install -g @anthropic-ai/claude-code` trên node 22 (ghim phiên bản nếu muốn build lặp lại y hệt).
- Bot chạy `CLAUDE_EXEC_MODE=direct`: gọi `timeout -k 10 N claude ...` trực tiếp, cwd `/workspace`, user non-root `node` (uid 1000) — khớp UID user host để ghi được `.tg-uploads`.

Chạy:

```bash
cp .env.example .env && chmod 600 .env   # điền TELEGRAM_*, ANTHROPIC_* (cấu hình basalt copy từ claude-cli-basalt cũ), WORKSPACE_DIR
docker compose up -d --build
docker compose logs -f
```

- **Volumes:** `WORKSPACE_DIR` (host) → `/workspace` (code + `.tg-uploads`); volume `claude-home` → `/home/node` chứa `~/.claude` (session `--resume`) + `~/.claude.json` — đừng `down -v` nếu muốn giữ hội thoại.
- **Network basalt:** nếu basalt ở stack/network khác, mở 2 dòng `networks:` trong `docker-compose.yml` và trỏ `ANTHROPIC_BASE_URL` + `BASALT_ADDR` theo network đó.
- **Preflight direct mode:** kiểm tra `command -v claude` + TCP tới `BASALT_ADDR` (nếu đặt), báo ngay trong Topic.
- **Update:** `docker compose up -d --build` (claude CLI mới nhất mỗi lần build trừ khi ghim version).

Tài liệu người dùng đầy đủ (bảng biến môi trường, troubleshooting, bảo mật, chạy không cần Docker): `README.md`.
