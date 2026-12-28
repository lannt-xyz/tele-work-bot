# tele-work-bot: cầu nối Telegram Forum Topics <-> Claude Code.
# 1 image chứa cả bot (python-telegram-bot) lẫn claude CLI -> chạy chế độ "direct",
# không cần docker exec sang container khác.
#
# Build + chạy:  docker compose up -d --build   (xem docker-compose.yml, README.md)
FROM node:22-bookworm-slim

# python3 + venv cho bot (Debian bookworm: python 3.11 >= 3.10; pip hệ thống bị
# chặn theo PEP 668 nên dùng venv), git cho claude CLI.
# bash + coreutils (lệnh timeout) đã có sẵn trong image Debian.
RUN apt-get update \
 && apt-get install -y --no-install-recommends python3 python3-venv git \
 && rm -rf /var/lib/apt/lists/*

# gh CLI (GitHub CLI) — thiếu nó thì phiên claude trong này không kiểm được
# PR/CI, cứ gặp việc là phải hỏi tay người dùng (bẫy ghi sẵn trong
# vn-stock-analytics/CLAUDE.md). Image slim không có curl nên cài
# curl + ca-certificates trước; keyring của GitHub là file .gpg dạng binary
# nên không cần gnupg. Repo apt luôn cài gh bản stable mới nhất.
RUN apt-get update \
 && apt-get install -y --no-install-recommends curl ca-certificates \
 && install -d -m 0755 /etc/apt/keyrings \
 && curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg \
        -o /etc/apt/keyrings/githubcli-archive-keyring.gpg \
 && chmod go+r /etc/apt/keyrings/githubcli-archive-keyring.gpg \
 && echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" \
        > /etc/apt/sources.list.d/github-cli.list \
 && apt-get update \
 && apt-get install -y --no-install-recommends gh \
 && rm -rf /var/lib/apt/lists/*

# Claude CLI (npm đi kèm image node). Muốn ghim phiên bản:
#   npm install -g @anthropic-ai/claude-code@2.1.352
RUN npm install -g @anthropic-ai/claude-code

# venv riêng cho python-telegram-bot (cần >= 21 cho message_thread_id)
RUN python3 -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"
RUN pip install --no-cache-dir "python-telegram-bot>=21"

# user `node` (uid 1000) có sẵn trong image node -> khớp UID user host để
# đọc/ghi được .tg-uploads trên volume mount
WORKDIR /workspace
RUN chown node:node /workspace

COPY --chown=node:node bot.py test_bot.py /opt/tele-work-bot/

USER node
# claude CLI chạy trực tiếp trong container này; workspace được mount vào /workspace
ENV CLAUDE_EXEC_MODE=direct \
    HOST_WORKSPACE=/workspace \
    CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1 \
    PYTHONUNBUFFERED=1

# /home/node chứa ~/.claude (session --resume) + ~/.claude.json
# -> phải mount volume để không mất hội thoại khi recreate container (xem compose)
ENTRYPOINT ["/opt/venv/bin/python", "/opt/tele-work-bot/bot.py"]