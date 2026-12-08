#!/usr/bin/env bash
# 服务器端部署脚本：从本机推送过来的 git 仓库更新源码并重启
#
# 用法（在服务器上执行）：
#   ./update.sh            # 拉取当前分支最新代码并重启
#
# 流程：备份当前分支状态 → 拉取 → 重启容器 → 健康检查 → 失败自动回滚

set -uo pipefail

SRC_DIR="/opt/astrbot/src"
COMPOSE_FILE="$SRC_DIR/deploy-server/docker-compose.yaml"
HEALTH_URL="http://127.0.0.1:6185/"
HEALTH_TIMEOUT=180

log() { printf '\n[\033[36m%s\033[0m] %s\n' "$(date +%H:%M:%S)" "$*"; }
fail() { printf '\n[\033[31m失败\033[0m] %s\n' "$*" >&2; }

cd "$SRC_DIR" || { fail "源码目录不存在: $SRC_DIR"; exit 1; }

log "当前版本: $(git log -1 --format='%h %s')"
PREV_COMMIT=$(git rev-parse HEAD)

log "拉取最新代码"
if ! git pull --ff-only 2>&1 | tail -5; then
    fail "git pull 失败（可能有本地改动或冲突）。已中止，未重启服务。"
    exit 1
fi

if [ "$(git rev-parse HEAD)" = "$PREV_COMMIT" ]; then
    log "代码无变化（$PREV_COMMIT），仍然重启以确保生效"
fi

log "重启 AstrBot"
docker compose -f "$COMPOSE_FILE" up -d astrbot 2>&1 | tail -5

log "健康检查（最多 ${HEALTH_TIMEOUT}s）"
for i in $(seq 1 $((HEALTH_TIMEOUT / 5))); do
    code=$(curl -s -o /dev/null -m 3 -w '%{http_code}' "$HEALTH_URL" 2>/dev/null || echo 000)
    if [ "$code" = "200" ]; then
        log "健康检查通过（第 $((i * 5))s），当前版本 $(git log -1 --format='%h')"
        exit 0
    fi
    sleep 5
done

fail "健康检查失败，开始回滚到 $PREV_COMMIT"
git reset --hard "$PREV_COMMIT"
docker compose -f "$COMPOSE_FILE" up -d --force-recreate astrbot 2>&1 | tail -5
sleep 20
if [ "$(curl -s -o /dev/null -m 3 -w '%{http_code}' "$HEALTH_URL")" = "200" ]; then
    log "已回滚到 $PREV_COMMIT，服务恢复正常"
else
    fail "回滚后仍不健康，请手动检查: docker logs astrbot --tail 100"
fi
exit 1
