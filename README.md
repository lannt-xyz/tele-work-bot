# tele-work-bot

Cầu nối **Telegram Forum Topics → Claude Code**: mỗi Topic trong group Telegram là một
luồng công việc riêng, map 1-1 với một session Claude Code. Nhắn tin/ảnh trong Topic,
bot chuyển cho claude CLI chạy trong Docker và trả kết quả về đúng Topic đó.

```
Điện thoại (group Telegram, bật Topics)
        │  long polling (python-telegram-bot >= 21)
        ▼
┌─────────────────────── container tele-work-bot ───────────────────────┐
│  bot.py (python 3.11 + PTB)          claude CLI (@anthropic-ai/...)   │
│    ├─ lock theo Topic, Semaphore(2)    cwd = /workspace               │
│    ├─ lưu ảnh -> /workspace/.tg-uploads/  --session-id / --resume     │
│    └─ preflight + timeout -k 10 N     │                               │
│                                       ▼                               │
│                        ANTHROPIC_BASE_URL (env)                       │
└───────────────────────────────────────┼───────────────────────────────┘
                                        ▼
                          basalt (GPU server, Anthropic-compatible API)
```

## Tính năng

- **Mỗi Topic = 1 session**: `sessions.json` map `chat_id:thread_id` → `session_id`
  (ghi nguyên tử, đọc lại trước mỗi lần ghi để an toàn khi chạy song song).
- **Text + ảnh**: ảnh (photo hoặc document dạng ảnh) lưu vào
  `<workspace>/.tg-uploads/<thread_id>/`, đường dẫn nhúng vào prompt cho claude đọc.
- **Chạy song song có kiểm soát**: lock theo Topic (2 tin cùng Topic xếp hàng),
  `Semaphore(2)` giới hạn số claude chạy đồng thời, hiện "typing" khi đang chạy.
- **Tin trạng thái "đang làm việc"**: claude chạy ở chế độ
  `--output-format stream-json --include-partial-messages`; bot gửi 1 tin nhắn
  edit liên tục (cách nhau `TG_EDIT_INTERVAL` giây) cho thấy: số giây đã chạy,
  bước hiện tại (gọi model / dùng công cụ nào — 💻 lệnh, 📖 file đang đọc...),
  và **phần text claude đang viết** (tail, không tràn 4096 ký tự). Xong việc tin
  trạng thái bị xoá, câu trả lời đầy đủ gửi thành tin riêng (chunk như cũ).
  Tin trạng thái gửi với `disable_notification` và các lần edit không đẩy
  notification — **chỉ tin trả lời cuối cùng mới ping bạn**.
- **Timeout idle-based, nhiều lớp**: stream còn nhả output (kể cả noise) thì đồng
  hồ idle được reset — task dài không bị cắt chừng nào claude còn tiến. Bot
  giết khi stream **im lặng** `CLAUDE_IDLE_TIMEOUT` giây (mặc định 600 → coi
  như kẹt), chạm trần tuyệt đối `CLAUDE_TOTAL_TIMEOUT` giây mỗi lượt (mặc
  định 3600 — bọc `timeout -k 10 N` trong container + backstop `N+30` trong bot),
  hoặc tool tức thời (Read/Grep/Glob/LS) **kẹt** không có tool_result quá
  `CLAUDE_STUCK_TOOL_TIMEOUT` giây (mặc định 300 — idle timeout bị tạm dừng
  khi có tool đang chờ nên không bắt được ca này). Tin trạng thái hiện
  **"📴 Stream im lặng Xm"** khi ≥60s không có event — thấy sớm thay vì đoán.
- **`/stop`**: dừng chủ động tác vụ đang chạy của Topic, không cần chờ
  timeout. Bot giết sạch **cây process** của claude trong container (quét
  `/proc`: root theo session-id, con theo ppid — kể cả lệnh con không có
  session-id trong cmdline và process đã mồ côi), không để tiến trình mồ côi
  giữ workspace.
- **Log task thành ledger**: mỗi lượt chạy ghi vào
  `<workspace>/.tg-logs/tasks.jsonl` cặp `event: started` → `event: finished`
  (kể cả lượt bị kill, không còn dòng `started` mồ côi). Lượt có tool thao tác
  (Edit/Write/Bash/Task...) hoặc bị timeout ghi `finished` đầy đủ (yêu cầu,
  `summary`, token, thời lượng, công cụ); hỏi đáp thuần chỉ đọc/tìm kiếm ghi
  `finished` tối giản (không summary/token).
- **Tự chữa session**: claude lỗi (không phải lỗi docker/timeout) → thử lại một lần
  với flag còn lại (`--session-id` ↔ `--resume`); `/new` giữa lúc đang chạy không
  làm hỏng session của tin khác.
- **Preflight**: kiểm tra môi trường trước khi chạy, báo ngay trong Topic nếu
  container/claude/basalt chưa sẵn sàng.
- **Reply bền**: cắt chunk 3900 ký tự, ngủ 0.6s giữa các chunk, tự ngủ lại đúng
  số giây khi dính `RetryAfter` (flood limit 429).
- **Kiểm soát truy cập**: chỉ trả lời user `TELEGRAM_ALLOWED_USER_ID`, có thể khoá
  thêm theo group (`TELEGRAM_ALLOWED_CHAT_ID`).

## Hai chế độ chạy (`CLAUDE_EXEC_MODE`)

| Chế độ | Bot chạy ở đâu | Claude CLI ở đâu | Khi nào dùng |
|---|---|---|---|
| `direct` (mặc định của image) | trong container `tele-work-bot` | cùng container, gọi trực tiếp | **Khuyến nghị** — đóng gói 1 image, `docker compose up` là chạy |
| `docker` (mặc định của bot.py) | trên host (systemd) | `docker exec` vào container khác (vd `claude-cli-basalt`) | Giữ nguyên triển khai cũ: bot trên host, claude đã có container riêng |

Tài liệu này mô tả chế độ `direct` (Docker). Muốn chạy chế độ `docker` trên host,
xem mục "Chạy không cần Docker" và plan chi tiết ở [`plans/ke-hoach-claude-telegram.md`](plans/ke-hoach-claude-telegram.md).

## Cấu trúc repo

| File | Vai trò |
|---|---|
| `bot.py` | cầu nối Telegram → claude CLI (một file, không phụ thuộc project khác) |
| `test_bot.py` | 62 unit test, không cần Docker/PTB thật để chạy |
| `Dockerfile` | image `node:22-bookworm-slim` + claude CLI + gh CLI + python venv + PTB |
| `docker-compose.yml` | chạy 1 service, mount workspace + volume `~/.claude` |
| `.env.example` | mẫu biến môi trường → copy thành `.env` |
| `plans/ke-hoach-claude-telegram.md` | plan đầy đủ (kiến trúc, các vòng review, checklist nghiệm thu, systemd) |
| `sessions.json` | **runtime** — map Topic → session (đã gitignore) |

## Chạy nhanh với Docker

Yêu cầu: Docker + compose v2, GPU/basalt đang bật và địa chỉ basalt reachable từ
container (xem "Kết nối basalt" bên dưới).

```bash
git clone https://github.com/lannt-xyz/tele-work-bot.git && cd tele-work-bot
cp .env.example .env        # điền TELEGRAM_BOT_TOKEN, TELEGRAM_ALLOWED_USER_ID, ANTHROPIC_*
chmod 600 .env
mkdir -p "$WORKSPACE_DIR"   # hoặc sửa WORKSPACE_DIR trong .env
docker compose up -d --build
docker compose logs -f      # thấy bot chạy polling là ổn
```

Lệnh vận hành:

```bash
docker compose restart tele-work-bot          # khởi động lại bot
docker compose down                           # dừng (volume claude-home vẫn giữ session)
docker compose up -d --build                  # cập nhật claude CLI / code mới
docker compose exec tele-work-bot claude --version
docker compose exec tele-work-bot /opt/venv/bin/python -m unittest test_bot -v   # chạy unit test trong container
```

## Biến môi trường

| Biến | Bắt buộc | Mặc định | Ý nghĩa |
|---|---|---|---|
| `TELEGRAM_BOT_TOKEN` | ✅ | — | token lấy từ @BotFather |
| `TELEGRAM_ALLOWED_USER_ID` | ✅ | — | id Telegram duy nhất được điều khiển (@userinfobot) |
| `TELEGRAM_ALLOWED_CHAT_ID` | ❌ | trống | khoá bot vào đúng 1 group (số âm `-100...`) |
| `CLAUDE_EXEC_MODE` | ❌ | `docker` (bot.py) / `direct` (image) | xem bảng 2 chế độ ở trên |
| `CLAUDE_CONTAINER` | ❌ | `claude-cli-basalt` | tên container cần `docker exec` (chỉ chế độ `docker`) |
| `HOST_WORKSPACE` | ✅ | `/workspace` (image) | thư mục chứa code; image mặc định `/workspace` |
| `BASALT_ADDR` | ❌ | trống | `host:port` để preflight kiểm tra TCP tới basalt |
| `ANTHROPIC_BASE_URL` | tuỳ cấu hình | — | địa chỉ API claude CLI dùng (trỏ tới basalt) |
| `ANTHROPIC_AUTH_TOKEN` | tuỳ cấu hình | — | token/API key cho `ANTHROPIC_BASE_URL` |
| `ANTHROPIC_MODEL` | tuỳ cấu hình | — | model mặc định; có thể ghim thêm `ANTHROPIC_DEFAULT_{HAIKU,SONNET,OPUS}_MODEL` |
| `CLAUDE_IDLE_TIMEOUT` | ❌ | `600` | giây stream được phép im lặng trước khi bị coi là kẹt → giết (key cũ `CLAUDE_TIMEOUT` vẫn được đọc thành giá trị này nếu chưa đặt biến mới) |
| `CLAUDE_TOTAL_TIMEOUT` | ❌ | `3600` | trần tuyệt đối mỗi lượt claude (bọc `timeout -k 10 N` trong container + backstop `N+30` trong bot) |
| `CLAUDE_STUCK_TOOL_TIMEOUT` | ❌ | `300` | giây tool tức thời (Read/Grep/Glob/LS) được phép chờ tool_result trước khi bị coi là kẹt → giết lượt chạy (idle timeout bị tạm dừng khi có tool đang chờ nên không bắt được ca này) |
| `MAX_PARALLEL` | ❌ | `2` | số lượt claude chạy đồng thời |
| `TG_EDIT_INTERVAL` | ❌ | `1.5` | giây giữa 2 lần edit tin trạng thái (tránh rate limit Telegram) |
| `WORKSPACE_DIR` | ❌ | `./workspace` | (chỉ compose) thư mục **trên host** mount vào `/workspace` |

## Volume và dữ liệu

| Mount trong container | Nguồn | Ghi chú |
|---|---|---|
| `/workspace` | bind mount từ `WORKSPACE_DIR` trên host | code + `.tg-uploads/` (ảnh Telegram) + `.tg-logs/tasks.jsonl` (log task). UID user host nên là 1000 để claude (chạy uid 1000) ghi được |
| `/home/node` | volume `claude-home` | `~/.claude` (session `--resume`, projects) + `~/.claude.json`. **Mất volume = mất hội thoại**, đừng xoá volume khi không muốn reset |
| `sessions.json` | nằm trong repo trên host | map Topic → session_id; xoá file hoặc nhắn `/new` trong Topic để reset |

Dọn ảnh cũ (cron hằng ngày, tuỳ chọn):

```bash
find "$WORKSPACE_DIR/.tg-uploads" -type f -mtime +7 -delete
```

## Kết nối basalt (GPU)

- Claude CLI trong image **không tự chứa model** — nó gọi API qua `ANTHROPIC_BASE_URL`
  (giống hệt cấu hình của container `claude-cli-basalt` cũ). Copy 3 biến
  `ANTHROPIC_BASE_URL` / `ANTHROPIC_AUTH_TOKEN` / `ANTHROPIC_MODEL` (và các
  `ANTHROPIC_DEFAULT_*_MODEL` nếu có) từ container cũ sang `.env`.
- Nếu basalt chạy trong docker network khác (vd stack riêng `basalt-net`), mở 2 dòng
  `networks:` trong `docker-compose.yml` và đảm bảo `ANTHROPIC_BASE_URL` dùng đúng
  tên/alias reachable từ network đó.
- GPU tắt → basalt không phản hồi → `preflight` báo ngay trong Topic
  (bật `BASALT_ADDR=host:port` để có check TCP này).

## Dùng trên Telegram

1. Tạo group, bật **Topics**, thêm bot làm Admin (tắt Group Privacy trong @BotFather
   để bot đọc được tin trong group — hướng dẫn chi tiết ở plan, Bước 1).
2. Mỗi Topic là một luồng việc: nhắn tin/ảnh bình thường → gửi thẳng cho claude,
   ngữ cảnh giữ theo Topic.
3. Lệnh:
   - `/new` — xoá session của Topic hiện tại, tin kế tiếp bắt đầu hội thoại mới.
   - `/stop` — dừng ngay tác vụ đang chạy của Topic này.
   - `/start` — trợ giúp.
   - Lệnh `/...` khác → bot báo không hỗ trợ (không gửi cho claude).
4. Bot chỉ trả lời `TELEGRAM_ALLOWED_USER_ID`; người khác nhắn là bot im lặng.

## Unit tests

```bash
python3 -m unittest test_bot -v     # cần Python >= 3.10, không cần cài PTB/Docker
```

- Thiếu `python-telegram-bot` thì `test_bot.py` tự stub package `telegram`;
  `bot.run` được thay bằng `ClaudeRunner` script-able nên không cần Docker thật.
- Độ phủ: session (`/new`, `mark_started` không hồi sinh key đã xoá), luồng
  `--session-id` → `--resume`, tự chữa flag, preflight cả 2 chế độ, ảnh, kiểm soát
  truy cập, chunk 3900 + `RetryAfter`, lock/xếp hàng, race `/new` giữa chừng,
  `/stop` (topic rảnh + huỷ task đang chạy), huỷ bằng `asyncio.Event` và bắt
  tool tức thời kẹt (subprocess thật), dòng "stream im lặng", ledger
  `started`/`finished` (task vs hỏi đáp tối giản), `run()` với process thật
  (echo, timeout kill, cwd).

## Chạy không cần Docker (bot trên host, systemd)

Dùng khi đã có container claude riêng (vd `claude-cli-basalt`) và muốn bot chạy
trên host:

```bash
python3 -m venv .venv && .venv/bin/pip install "python-telegram-bot>=21"
export TELEGRAM_BOT_TOKEN=... TELEGRAM_ALLOWED_USER_ID=...
export HOST_WORKSPACE=<thư mục workspace trên host>   # đang mount vào /workspace của container claude
export CLAUDE_EXEC_MODE=docker CLAUDE_CONTAINER=claude-cli-basalt
.venv/bin/python bot.py
```

Hướng dẫn systemd đầy đủ (env file `chmod 600`, unit file, group docker) nằm ở
[`plans/ke-hoach-claude-telegram.md`](plans/ke-hoach-claude-telegram.md), Bước 3–5.

## Troubleshooting

| Hiện tượng | Nguyên nhân & cách xử lý |
|---|---|
| Container exited, log `KeyError: 'TELEGRAM_BOT_TOKEN'` | thiếu biến bắt buộc trong `.env` |
| `Container claude-cli-basalt không chạy` / `Docker không phản hồi` | chỉ chế độ `docker`: container chết hoặc user chạy bot không thuộc group `docker` |
| `basalt (...) không phản hồi - GPU có thể đang tắt` | bật GPU/mạng basalt; kiểm tra `ANTHROPIC_BASE_URL` reachable từ container: `docker compose exec tele-work-bot bash -c 'exec 3<>/dev/tcp/<host>/<port>'` |
| `Claude CLI không tìm thấy trong container` | image build lỗi (npm install không chạy) — build lại `docker compose up -d --build` |
| Bot trả lời lạ/lệch ngữ cảnh trong Topic | session hỏng → nhắn `/new` trong Topic |
| `Không có tiến trình Ns (có vẻ kẹt)` | stream im lặng quá `CLAUDE_IDLE_TIMEOUT` → task treo thật hoặc chờ thứ gì quá lâu; gửi lại/chia nhỏ yêu cầu, nếu thấy khung chờ hợp lý thì tăng biến này trong `.env` rồi restart |
| `Tool Read kẹt quá Ns, đã dừng tác vụ` | tool tức thời (Read/Grep/Glob/LS) không có tool_result quá `CLAUDE_STUCK_TOOL_TIMEOUT` giây → stream kẹt thật; thấy "📴 Stream im lặng" kéo dài thì nên chủ động `/stop` |
| `Tác vụ chạy quá trần tuyệt đối Ns` | task dài thật sự vượt `CLAUDE_TOTAL_TIMEOUT` → tăng biến này trong `.env` rồi restart |
| Tin thứ 2 cùng Topic báo "xếp hàng chờ" | đúng thiết kế: lock theo Topic, tối đa `MAX_PARALLEL` lượt chạy đồng thời |
| Ảnh không được gửi đi | bot báo `Không lưu được ảnh: ...` khi tải từ Telegram lỗi; kiểm tra volume `/workspace` writable (uid 1000) |
| Mất hết hội thoại sau khi sửa compose | volume `claude-home` bị xoá (`docker compose down -v`) — đừng dùng `-v` nếu muốn giữ session |

## Lưu ý bảo mật

- `TELEGRAM_ALLOWED_USER_ID` là **chốt an toàn duy nhất**: ai chiếm được tài khoản
  Telegram tương ứng điều khiển được container (claude chạy với
  `--dangerously-skip-permissions` trong `/workspace`). Bật xác thực 2 bước cho tài khoản.
- `.env` chứa token → `chmod 600`, không commit (đã nằm trong `.gitignore`).
- Prompt xuất hiện trong argv của process claude (nhìn thấy qua `ps` trong
  container) — hạn chế gửi secrets trực tiếp trong tin nhắn.
- Container chỉ mount `/workspace` + `/home/node`, chạy non-root uid 1000.

## Xem thêm

- Plan chi tiết + các vòng review + checklist nghiệm thu: [`plans/ke-hoach-claude-telegram.md`](plans/ke-hoach-claude-telegram.md)
- Claude Code CLI: https://docs.anthropic.com/en/docs/claude-code
- python-telegram-bot v21+: https://python-telegram-bot.readthedocs.io