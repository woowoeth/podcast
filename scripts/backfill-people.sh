#!/usr/bin/env bash
# 人物频道连着补：两班日更之间一批接一批跑 pipeline/people.py，直到线索做完或到点。
#
# 2026-11-19 用户：「尽快把人物频道内容完善好」。日更里每轮只顺带 4 篇，700 多条线索要两个月；
# 这里在日更的空档里连着跑。规矩和 backfill-source.sh 一样：
#   · 同一套省 token 的模型（守护 BackfillUsesTheLeanModels 盯着三份脚本一致）；
#   · 每批之前先让出日更（日更在跑就等），people.py 自己拿跑批锁；
#   · 发布靠日更那一班的建站 + 推送——这里只产稿，不碰 git。
# 限流：一批里被 YouTube 限流提前停（people-runs.json 的 stopped）就歇久一点再来，
# 硬撞只会给更多好视频记上失败。
#
#   scripts/backfill-people.sh                  # 默认每批发 6 篇，跑到 21:00
#   UNTIL=09:45 BATCH=4 scripts/backfill-people.sh
set -u
if [ -z "${BACKFILL_COPY:-}" ]; then
  export BACKFILL_REPO="$(cd "$(dirname "$0")/.." && pwd)"
  _copy="$(mktemp "${TMPDIR:-/tmp}/backfill-people.XXXXXX")"
  cp "$0" "$_copy"
  BACKFILL_COPY=1 exec bash "$_copy" "$@"
fi
BATCH="${BATCH:-6}"
GAP="${GAP:-60}"
THROTTLE_REST="${THROTTLE_REST:-1800}"
# 连着限流就加倍歇（30 → 60 → 120 分钟封顶）：「要登录确认不是机器人」通常要几个小时才解开，
# 每 30 分钟去撞一次只会把解封往后推（见 lib/transcript.py 的限流熔断）。
REST_MAX="${REST_MAX:-7200}"
UNTIL="${UNTIL:-21:00}"
# 到点的检查也要进到批次里面（people.py 每开一条新线索前看一眼）：只在两批之间看钟的话，
# 一批能跑六个多小时，压住 21:30 那班日更（见 people.run_next）。
# macOS 是 date -j，CI（Linux）是 date -d；都不认就是 0＝不设（退回只在两批之间看钟）。
PEOPLE_STOP_AT="$(date -j -f '%H:%M:%S' "${UNTIL}:00" +%s 2>/dev/null || date -d "$UNTIL" +%s 2>/dev/null || echo 0)"
export PEOPLE_STOP_AT
cd "${BACKFILL_REPO:?}"
# 跑的时候别让 Mac 闲置睡过去（-w 跟着本进程，结束就退；合盖照样睡，那是用户的决定）。
# 11-30 19:50 白天补跑跑到一半 Mac 睡了，一觉到 12-01 10:25，整夜一条没跑、整点那一拉也没发生。
if [ -x /usr/bin/caffeinate ]; then
  /usr/bin/caffeinate -i -w $$ >/dev/null 2>&1 &
fi
set -a; . ~/.config/podcast/env 2>/dev/null; set +a
# 长效登录（claude setup-token）在钥匙串里就用它，和 local-daily.sh 同一段。
# 2026-11-28 04:46：通宵补跑没有这一段，借的是桌面 app 的登录，半夜过期续不上，
# 「OAuth session expired」连败 5 批停下，11-28 白天到 11-30 中午人物补跑一篇没出。日更有这段，同期照常。
CLI_TOKEN_SERVICE="${CLI_TOKEN_SERVICE:-ourword-podcast-claude-token}"
if [ -z "${CLAUDE_CODE_OAUTH_TOKEN:-}" ] && command -v security >/dev/null 2>&1; then
  _tok=$(security find-generic-password -s "$CLI_TOKEN_SERVICE" -w 2>/dev/null) || _tok=""
  [ -n "$_tok" ] && export CLAUDE_CODE_OAUTH_TOKEN="$_tok"
  unset _tok
fi
# launchd／launchctl submit 给的 PATH 很窄（/usr/bin:/bin…）：claude、yt-dlp、3.14 的 python3 都找不到。
# 2026-11-23 用 launchctl submit 起补跑，十分钟跑了十批：没有模型（选题放行、写稿报错）、
# 没有 yt-dlp（音频下不来，按「没文稿」记失败），54 条线索白记了失败。PATH 照抄日更那一行，
# 缺工具就当场退出 —— 不许在残缺的环境里一批接一批地跑。
export PATH="/Library/Frameworks/Python.framework/Versions/3.14/bin:/opt/homebrew/bin:/usr/local/bin:$HOME/bin/node/bin:$HOME/.local/bin:$PATH"
need=(yt-dlp python3)
[ -z "${LLM_API_KEY:-}" ] && need+=(claude)
for t in "${need[@]}"; do
  command -v "$t" >/dev/null || { echo "########## 找不到 ${t}，补跑不开始（PATH=${PATH}）##########"; exit 1; }
done

if [ -z "${LLM_API_KEY:-}" ]; then
  : "${LLM_MODEL:=sonnet}"
  : "${LLM_MODEL_DIGEST:=sonnet}"
  : "${LLM_MODEL_TRIAGE:=haiku}"
  : "${LLM_MODEL_MAP:=haiku}"
  : "${LLM_MODEL_REVIEW:=haiku}"
  export LLM_MODEL LLM_MODEL_DIGEST LLM_MODEL_TRIAGE LLM_MODEL_MAP LLM_MODEL_REVIEW
fi

past_until() {
  local now end
  now=$((10#$(date +%H%M))); end=$((10#${UNTIL/:/}))
  [ "$now" -ge "$end" ]
}
wait_turn() {
  local said=""
  while pgrep -f '^(/bin/)?bash .*scripts/local-daily\.sh( |$)' >/dev/null; do
    [ -z "$said" ] && echo "----- $(date +%H:%M) 日更在跑，先让出来 -----" && said=1
    sleep 120
  done
}
last() {  # people-runs.json 最后一行的某个字段
  python3 -c "import json,sys;r=json.load(open('data/people-runs.json'))[-1];v=r.get(sys.argv[1]);print('' if v is None else v)" "$1" 2>/dev/null
}

total=0; miss=0; rest=$THROTTLE_REST
while ! past_until; do
  wait_turn
  before=$(last at)
  echo "----- $(date +%H:%M) 批次开始（累计 $total 篇）-----"
  # 一开始就走音频＋本机转写：字幕一两条之后必被限流（2026-11-20，见 people.run_next）
  PEOPLE_AUDIO_FIRST="${PEOPLE_AUDIO_FIRST:-1}" python3 pipeline/people.py --next "$BATCH" 2>&1 | grep -avE "frames/s|^ *[0-9]+%|it/s"
  if [ "$(last at)" = "$before" ]; then
    miss=$((miss + 1))
    # 连着几批都没留痕 = people.py 在报错，不是锁被占（锁被占时 wait_turn 已经等过日更）
    if [ "$miss" -ge 5 ]; then
      echo "########## 连续 $miss 批没跑成，停下等人看 ##########"
      # 停下要让人知道（11-28 停了两天半没人发现）。下一个整点日更那一拉会再开一批（local-daily.sh 的 kick_people）
      command -v osascript >/dev/null && osascript -e 'display notification "连续 5 批没跑成，看 .cache/logs/backfill-people-*.log" with title "人物补跑停了"' >/dev/null 2>&1
      break
    fi
    echo "----- 这一批没跑成（锁被占或出错），歇 ${GAP}s -----"; sleep "$GAP"; continue
  fi
  miss=0
  n=$(last published); tried=$(last tried); left=$(last pending)
  total=$((total + ${n:-0}))
  echo "----- 本批试 ${tried} 发 ${n}，累计 $total 篇，剩 ${left} 条线索 -----"
  if [ "${tried:-0}" = "0" ]; then echo "########## 线索做完了 ##########"; break; fi
  if [ -n "$(last stopped)" ]; then
    echo "----- YouTube 限流，歇 $((rest / 60)) 分钟 -----"; sleep "$rest"
    rest=$((rest * 2)); [ "$rest" -gt "$REST_MAX" ] && rest=$REST_MAX
    continue
  fi
  rest=$THROTTLE_REST
  sleep "$GAP"
done
echo "########## $(date +%H:%M) 人物频道补跑结束：本次共 $total 篇 ##########"
