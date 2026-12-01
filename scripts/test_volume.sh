#!/usr/bin/env bash
# 测试期间的**总音量**闸门 —— 把板载混音器锚定在 **1%**。
#
# ⚠️ **为什么必须有这个脚本**（2026-12-01 用户定案）：
#
#   「测试的时候统一把音量调到总音量 1%」。
#
#   代码里的 `volume` 参数（软件层振幅缩放）**不是**总音量 —— 板载 `amixer`
#   还挂在 **100%（0.00 dB）** ⇒ 软件 1% 只是「1% 的满量程」，**总电平仍
#   由硬件混音器决定**。
#
#   ⇒ 2026-12-01 实测踩坑：探针用 `play_to=device` + `volume=0.6` 打
#   `/api/tts/start` ⇒ **真的从板载喇叭出声** ⇒ 用户重启了板子。
#   ⇒ 根因：**软件 volume 不是总音量**，且**没有任何闸门**拦它。
#
# ⇒ 所以「总音量 1%」的正确落点是**硬件混音器**：
#   **硬件 1% ⇒ 无论上层传什么 volume、走哪条播放路径，输出都 ≤ 1%。**
#
# 用法：
#   bash scripts/test_volume.sh quiet     # ⇒ 压到 1%（测试**前**跑这个）
#   bash scripts/test_volume.sh restore   # ⇒ 恢复原值（测试**后**跑这个）
#   bash scripts/test_volume.sh show      # ⇒ 只看当前值
#
# ⚠️ **需要 root**（改混音器）⇒ 用 `sudo bash scripts/test_volume.sh ...`。
set -uo pipefail   # 不用 -e：退出码由本脚本显式控制

#: 板载 ES8388 codec 的 ALSA 卡号（TTS 卡的 ``plughw:1,0`` 就是它）。
CARD="${WDNWEBUI_ALSA_CARD:-1}"
#: 混音器里的音量控件名（codec 的 PCM 播放增益）。
CTRL="${WDNWEBUI_ALSA_CTRL:-PCM}"
#: 测试期间的目标百分比。
QUIET_PCT="${WDNWEBUI_TEST_VOLUME_PCT:-1}"
#: 「原值」记在这儿 ⇒ restore 能精确还原（不写死 100%）。
STATE_FILE="${WDNWEBUI_VOLUME_STATE:-/tmp/wdnwebui-test-volume.state}"

log()  { echo "[test_volume] $*"; }
fail() { echo "[test_volume] ERROR: $*" >&2; exit 1; }

# 当前硬件值（raw 0..192）⇒ 打印 "<raw> (<pct>%)"。
_current() {
    local out raw
    out="$(amixer -c "$CARD" sget "$CTRL" 2>/dev/null)" || return 1
    raw="$(printf '%s\n' "$out" \
        | sed -n 's/.*Front Left: \([0-9]\+\).*/\1/p' \
        | head -1)"
    [ -n "$raw" ] || return 1
    printf '%s %s\n' "$raw" "$(( raw * 100 / 192 ))"
}

case "${1:-show}" in
  quiet)
      cur="$(_current)" || fail "读不到 amixer -c $CARD $CTRL"
      raw="${cur%% *}"; pct="${cur##* }"
      if [ -f "$STATE_FILE" ]; then
          log "已有记录（$(cat "$STATE_FILE")）⇒ 不覆盖"
      else
          printf '%s\n' "$raw" > "$STATE_FILE"
          log "已记下原值：$raw (${pct}%) → $STATE_FILE"
      fi
      amixer -c "$CARD" sset "$CTRL" "${QUIET_PCT}%" >/dev/null 2>&1 \
          || fail "设 $QUIET_PCT% 失败"
      cur="$(_current)" || fail "设完读不回来"
      log "硬件混音器 = ${cur##* }%（总音量锚定）"
      log "⇒ 现在**任何**播放路径的输出都 ≤ ${QUIET_PCT}%"
      log "⚠️ 测试完记得：sudo bash scripts/test_volume.sh restore"
      ;;

  restore)
      if [ ! -f "$STATE_FILE" ]; then
          log "没有原值记录 ⇒ 按 100% 恢复"
          amixer -c "$CARD" sset "$CTRL" 100% >/dev/null 2>&1 \
              || fail "恢复失败"
      else
          raw="$(cat "$STATE_FILE")"
          amixer -c "$CARD" sset "$CTRL" "$raw" >/dev/null 2>&1 \
              || fail "恢复失败"
          rm -f "$STATE_FILE"
          log "硬件混音器已恢复到原值 $raw"
      fi
      cur="$(_current)" || fail "恢复后读不回来"
      log "当前 = ${cur##* }%"
      ;;

  show)
      cur="$(_current)" || fail "读不到 amixer -c $CARD $CTRL"
      log "硬件混音器 = ${cur##* }%（raw ${cur%% *}）"
      if [ -f "$STATE_FILE" ]; then
          log "原值记录 = $(cat "$STATE_FILE")（restore 会还原成它）"
      else
          log "（无原值记录 ⇒ restore 会还原成 100%）"
      fi
      ;;

  *)
      echo "用法: $0 {quiet|restore|show}" >&2
      exit 2
      ;;
esac
