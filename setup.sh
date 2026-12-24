#!/usr/bin/env sh
# One-step setup on the VPS: asks for Telegram MTProto credentials (TG_BOT_TOKEN, TG_API_ID,
# and TG_API_HASH are all required), starts everything, and prints the pairing code.
set -eu
cd "$(dirname "$0")"

if ! docker compose version >/dev/null 2>&1; then
  echo "需要 Docker 和 Docker Compose 插件（docker compose version 能输出版本号）。" >&2
  exit 1
fi

ask() {  # ask VAR "prompt"
  value=""
  while [ -z "$value" ]; do
    printf '%s' "$2"
    read -r value
  done
  eval "$1=\$value"
}

ask_uint() {  # ask_uint VAR "prompt"
  value=""
  while :; do
    printf '%s' "$2"
    read -r value
    case "$value" in
      ''|*[!0-9]*|0)
        echo "请输入正整数 TG_API_ID（从 https://my.telegram.org 获取）。"
        ;;
      *)
        break
        ;;
    esac
  done
  eval "$1=\$value"
}

if [ ! -f .env ]; then
  echo "== 填写 Telegram MTProto 凭证（只需一次，保存在 .env）=="
  echo "1) bot_token：找 @BotFather 发 /newbot 创建机器人得到"
  ask TG_BOT_TOKEN "TG_BOT_TOKEN: "
  echo "2) api_id / api_hash：登录 https://my.telegram.org → API development tools 创建应用得到"
  ask_uint TG_API_ID "TG_API_ID: "
  ask TG_API_HASH "TG_API_HASH: "
  printf 'TG_PROXY（海外 VPS 直接回车跳过）: '
  read -r TG_PROXY || TG_PROXY=""
  (
    umask 077
    {
      echo "TG_API_ID=$TG_API_ID"
      echo "TG_API_HASH=$TG_API_HASH"
      echo "TG_BOT_TOKEN=$TG_BOT_TOKEN"
      echo "TG_PROXY=$TG_PROXY"
    } > .env
  )
  echo "已写入 .env"
fi

mkdir -p config data/wechat-data data/wechat-config data/wechat-scratch data/wechat-token data/bridge-data
if docker compose pull; then
  docker compose up -d
else
  echo "拉取 telegram-bridge 镜像失败（私有镜像需要先 docker login ghcr.io，见 README）。改为在本机构建…"
  docker compose -f compose.yaml -f compose.build.yaml pull --ignore-buildable
  docker compose -f compose.yaml -f compose.build.yaml up -d --build
fi

echo "等待桥接程序启动…"
i=0
while [ $i -lt 90 ]; do
  logs=$(docker compose logs --no-log-prefix telegram-bridge 2>/dev/null || true)
  code=$(printf '%s\n' "$logs" | sed -n 's/.*PAIRING CODE: \([0-9a-f]*\).*/\1/p' | tail -n 1)
  if [ -n "$code" ]; then
    echo
    echo "在 Telegram 里打开你的机器人，发送："
    echo
    echo "    /login $code"
    echo
    echo "然后按机器人的提示登录 Telegram 个人号与微信（公众号可在话题群发 /oaforum 绑定，原生通话可发 /voip 绑定话务小号）。"
    exit 0
  fi
  if printf '%s\n' "$logs" | grep -q "Telegram user:"; then
    echo "Telegram 已经登录过了。如果微信还没登录，机器人会把二维码发给你（也可以私聊机器人发 /wxlogin）。"
    exit 0
  fi
  i=$((i + 1))
  sleep 2
done
echo "没等到桥接程序的输出，看看日志：docker compose logs telegram-bridge" >&2
exit 1
