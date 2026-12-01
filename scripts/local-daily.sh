#!/bin/bash
# 本机每日跑批 —— 负责云端做不到的那部分。
#
# 为什么需要本机：GitHub Actions 的机房 IP 会被 YouTube 判成机器人并索要
# cookie，所以只在 YouTube 上有文稿的信源（硅谷101、科技早知道等中文播客）
# 在云端永远抓不到。住宅 IP 没这个问题。
#
# 模型凭证按这个顺序找：
#   1) ~/.config/podcast/env 里的 LLM_API_KEY（Claude 的 key）—— 走 API 账单，
#      不碰 Claude 订阅额度。用 scripts/set-local-key.sh 写，别手抄进对话。
#   2) 没有 key 时用本机已登录的 claude CLI —— 不需要 key，花订阅额度，
#      所以刻意压小：每天 2 篇、跳过超长集。
#   2026-09-25 起只用 Claude，不再用 DeepSeek。
#
# 装成每日任务：
#   cp scripts/com.ourword.podcast.plist ~/Library/LaunchAgents/
#   launchctl load ~/Library/LaunchAgents/com.ourword.podcast.plist
# 卸掉：
#   launchctl unload ~/Library/LaunchAgents/com.ourword.podcast.plist
set -uo pipefail
# 启动时的原始环境（launchd 给的那几个变量），在导出任何东西之前记下来。
# 下面「拉下了新版就用新版跑」要用它：exec 会把这一轮已经导出的变量原样带进新脚本，
# 而新脚本用 `: "${X:=默认}"` 设默认值 —— 看到「已经有值」就不改了。2026-09-26 10:30 那轮：
# 旧脚本导出了 LLM_MODEL_TRIAGE=sonnet / LLM_MODEL_REVIEW=opus / LLM_MODEL=opus，新脚本的
# haiku 一个都没生效，横幅上写着「选题 sonnet / 评审 opus」。
ORIG_ENV=$(export -p)

# BASH_SOURCE 可能为空（被 source 进来、或从 stdin 执行），那样会算出 /
REPO="${PODCAST_REPO:-}"
if [ -z "$REPO" ]; then
  SELF="${BASH_SOURCE[0]:-$0}"
  case "$SELF" in
    */*) REPO="$(cd "$(dirname "$SELF")/.." && pwd)" ;;
    *)   REPO="$(pwd)" ;;
  esac
fi
if [ ! -f "$REPO/pipeline/run.py" ]; then
  echo "找不到仓库：REPO=$REPO 里没有 pipeline/run.py。用 PODCAST_REPO=/path 指定。" >&2
  exit 1
fi
cd "$REPO" || exit 1

LOG_DIR="$REPO/.cache/logs"
mkdir -p "$LOG_DIR"
LOG="$LOG_DIR/$(date +%Y-%m-%d).log"

# launchd 给的 PATH 很窄：claude、python3、yt-dlp、git 都得自己找回来。
export PATH="/Library/Frameworks/Python.framework/Versions/3.14/bin:/opt/homebrew/bin:/usr/local/bin:$HOME/bin/node/bin:$HOME/.local/bin:$PATH"

# **Xcode 装上或升级之后、许可还没同意之前，/usr/bin/git 这类 xcrun 垫片一律报错退出。**
# 2026-11-10 13:59 装上 Xcode 实测：git 当场不能用，直到 14:01 有人打开 Xcode 点了同意。
# App Store 夜里自动升级 Xcode 也是这样，那一班就会挂在同步那一步。
# 这时这一轮改用命令行工具那一套（它有自己的许可，装的时候就同意过）——
# 只是选用哪套工具，不替任何人同意 Xcode 的许可。
CLT_DIR="${CLT_DIR:-/Library/Developer/CommandLineTools}"
if ! git --version >/dev/null 2>&1 && [ -x "$CLT_DIR/usr/bin/git" ]; then
  export DEVELOPER_DIR="$CLT_DIR"
  echo "git 用不了（多半是 Xcode 许可还没同意），这一轮改用 $CLT_DIR"
fi

# **长效登录（claude setup-token，一年）在钥匙串里就用它。** 不用它时，CLI 的登录要靠续期，
# 而定时任务自己续不上：11-05 → 11-09 Claude app 关着的四天，八班全是 403；11-09 app 一打开，
# 75 秒后钥匙串里的登录被续上，一切恢复 —— 没有人做任何事。长效 token 不续期，app 开不开都行。
# 存法见 scripts/set-cli-token.sh（不回显、不经过对话、不落盘）。没有就照旧走钥匙串里的登录。
CLI_TOKEN_SERVICE="${CLI_TOKEN_SERVICE:-ourword-podcast-claude-token}"
if [ -z "${CLAUDE_CODE_OAUTH_TOKEN:-}" ] && command -v security >/dev/null 2>&1; then
  _tok=$(security find-generic-password -s "$CLI_TOKEN_SERVICE" -w 2>/dev/null) || _tok=""
  [ -n "$_tok" ] && export CLAUDE_CODE_OAUTH_TOKEN="$_tok"
  unset _tok
fi

# 本地凭证（若存在）。600 权限，不进 git。
ENV_FILE="$HOME/.config/podcast/env"
if [ -f "$ENV_FILE" ]; then
  set -a; . "$ENV_FILE"; set +a
  echo "已加载 ${ENV_FILE}（走 API 账单，不动订阅额度）"
fi

: "${ONLY:=}"
: "${ONLY_RESIDENTIAL:=}"
# **本机线的并发要比云端低。** 转写被 _ASR_LOCK 串成一条，多开的那几个
# worker 只能做 LLM 那几段 —— 有用（转写一集的时候另外几集在做深读／评审），
# 但再多就只是排队。4 够用。
: "${JOBS:=4}"
export JOBS
: "${LIMIT:=2}"
: "${DAYS:=21}"
# 中文的"字数"按字统计，天然比英文词数高（一集中文播客常 2-3 万字，
# 对应的英文集是 1 万词上下），所以上限放到 3 万，否则中文集全被挡掉。
# 30000 装不下两三小时的长访谈：AXRP 一集 31,755 词，每集都这样 ——
# 上限卡在 30000 等于这档源永远发不出来，而它的文稿是免费的 YouTube 字幕。
# 长集的成本走 map 分段（便宜模型），不是线性烧推理预算。
: "${MAX_WORDS:=45000}"
# 没有 API key 时走订阅额度，**按最省 token 配**（2026-09-26 用户：「用最节省 token 的方式运行」）：
#   初筛、分段抽取、成稿评分 haiku —— 短平快的活，调用次数占大头（初筛一周 800 多次）；
#   深读 sonnet；LLM_MODEL 也是 sonnet = 评分不过不再换贵模型重写一遍，直接拦下。
#   评分（haiku）和深读（sonnet）仍不是同一个模型 —— 自己给自己打分会偏袒。
if [ -z "${LLM_API_KEY:-}" ]; then
  : "${LLM_MODEL:=sonnet}"
  : "${LLM_MODEL_DIGEST:=sonnet}"
  : "${LLM_MODEL_TRIAGE:=haiku}"
  : "${LLM_MODEL_MAP:=haiku}"
  : "${LLM_MODEL_REVIEW:=haiku}"
  # 写稿用 medium：同一批 8 集对照过，成稿评分和忠实度在照旧的波动之内，写稿输出少 58%。
  # 省下的额度换成每班多发（下面 TAKEOVER_LIMIT 8 → 10）。low 试过，忠实度掉了，没用。见 POSTMORTEM §43。
  : "${LLM_EFFORT_DIGEST:=medium}"
  export LLM_MODEL_DIGEST LLM_MODEL_TRIAGE LLM_MODEL_MAP LLM_MODEL_REVIEW LLM_EFFORT_DIGEST
  echo "没有 LLM_API_KEY，回退到本机 claude CLI（会花订阅额度）"
  EXTRA="--spend-subscription"
else
  EXTRA=""
fi
export LLM_MODEL

# **人物补跑停了就自己再开。** 11-28 04:46 通宵补跑因登录过期停下，之后两天半没人再开它，
# 470 条线索一条没动（补跑原来全靠手动 launchctl submit 排班）。现在每小时这一拉，班次跑过了
# 就顺手看一眼：补跑没在跑、又在它的时段里（00–09 点跑到 09:45，11–19 点跑到 21:00，
# 避开两班日更），就开一批。线索做完了它自己会马上退出。只认真正的 launchd 拉起，测试和手动跑不开。
kick_people() {
  [ "${XPC_SERVICE_NAME:-}" = "com.ourword.podcast" ] || return 0
  [ "${PEOPLE_AUTOKICK:-1}" = 1 ] || return 0
  # 只在装好的那份副本上开（install-agent.sh 的默认位置）：测试会把整份日更放进沙盒、还冒充 launchd，
  # 那里没有替身 launchctl——不拦就会往本机真的排一个补跑任务，指向一个马上被删的目录。
  [ "$REPO" = "${PODCAST_AGENT_DIR:-$HOME/Library/Application Support/ourword-podcast/podcast}" ] || return 0
  local h until d
  h=$((10#$(date +%H)))
  if [ "$h" -lt 9 ]; then until=09:45
  elif [ "$h" -ge 11 ] && [ "$h" -lt 20 ]; then until=21:00
  else return 0; fi
  launchctl list ai.ourword.backfill-people >/dev/null 2>&1 && return 0
  launchctl list ai.ourword.backfill-people-night >/dev/null 2>&1 && return 0
  d=$(date +%F)
  launchctl submit -l ai.ourword.backfill-people -- /bin/bash -c \
    "cd '$REPO' && UNTIL=$until ./scripts/backfill-people.sh >> '$LOG_DIR/backfill-people-$d.log' 2>&1; launchctl remove ai.ourword.backfill-people" \
    && echo "$(date '+%F %T')  kick  人物补跑没在跑，开一批（到 ${until}）" >> "$LOG_DIR/slot.log"
  return 0
}

# **班次**（pipeline/slot.py）：launchd 每小时 :30 拉一次，最近一班（10:30 / 21:30）跑成了就什么都不做
# —— 不进日志块、不碰 git，只在 .cache/logs/slot.log 记一行。没跑成就补：原来到点那一下没跑成
# （睡着、关机、重启打断、登录过期、额度用完）要干等 11 个小时（2026-10-29 用户 10:45 重新登录，下一班 21:30）。
# 判断脚本自己坏了（退出码不是 0 / 3）：退回老规矩，只在班次那个钟头里跑 —— 不能变成每小时跑一整轮烧额度。
# 手动跑的不判断班次，只占锁：已经有一轮在跑就不跑（同一个仓库同一时间只能有一个写入者）。
# 「拉下了新版就用新版跑」重新执行的那一份（PODCAST_REEXEC）已经判断过、锁也是父进程占着。
SLOT_WHY=""
if [ -z "${PODCAST_REEXEC:-}" ]; then
  if [ -n "${PODCAST_SCHEDULED:-}" ] || [ "${XPC_SERVICE_NAME:-}" = "com.ourword.podcast" ]; then
    slot_out=$(python3 pipeline/slot.py decide --pid $$)
    slot_rc=$?
    case "$slot_rc" in
      0) SLOT_WHY="${slot_out#*	}" ;;
      3) kick_people; exit 0 ;;
      *) case "$(date +%H)" in
           10|21) SLOT_WHY="判断班次的 slot.py 坏了（退出码 ${slot_rc}），退回老规矩：只在 10 点、21 点这一档跑" ;;
           *) echo "$(date '+%F %T')  skip  slot.py 坏了（退出码 ${slot_rc}），不在 10 点 / 21 点这一档，不跑" >> "$LOG_DIR/slot.log"
              exit 0 ;;
         esac ;;
    esac
  else
    python3 pipeline/slot.py claim --pid $$
    [ $? -eq 3 ] && exit 1
  fi
  # 跑的这一两个小时别让 Mac 闲置睡过去（-w：跟着这个脚本的进程走，脚本结束它就退）。
  # 合盖照样会睡 —— 那是用户的决定；醒来后下一个整点会补。输出必须接走：它活得比日志管道久。
  if [ -x /usr/bin/caffeinate ]; then
    /usr/bin/caffeinate -i -w $$ >/dev/null 2>&1 &
  fi
fi

{
  echo "===== $(date '+%F %T') ====="
  [ -n "$SLOT_WHY" ] && echo "班次：${SLOT_WHY}"

  # **失败要让人看得见。** 2026-10-22～27 停更 5 天，体检的报警全写进了用户不看的 GitHub issue。
  # launchd 拉起的这一轮（XPC_SERVICE_NAME 是任务名）以失败收场时，弹一条 Mac 通知：
  # 退出码 + 心跳里写的原因（只认 6 小时内写的，早于这一轮的不拿来冒充）。手动跑、测试沙盒里不弹。
  notify_failure() {
    local rc=$?
    [ "$rc" -eq 0 ] && return 0
    # 每小时重试撞上同一个「模型用不了」：第一次已经弹过，不再每小时弹一条（见 slot.py quiet）
    [ -n "${QUIET_FAIL:-}" ] && return 0
    [ "${XPC_SERVICE_NAME:-}" = "com.ourword.podcast" ] || [ -n "${PODCAST_NOTIFY:-}" ] || return 0
    command -v osascript >/dev/null || return 0
    # 文案在 Python 里拼：按字符截断、转义引号。bash 里 `$rc）` 会把全角括号的字节算进变量名
    # （launchd 下没有 UTF-8 locale），`${x:0:180}` 也会从一个汉字中间切开。
    local script
    script=$(RC="${rc}" python3 - <<'PYEOF' 2>/dev/null
import json, os, datetime as dt
why = ""
try:
    d = json.load(open("data/heartbeat-local.json"))
    at = dt.datetime.fromisoformat(d["at"].replace("Z", "+00:00"))
    if dt.datetime.now(dt.timezone.utc) - at < dt.timedelta(hours=6):
        why = d.get("why") or ""
except Exception:
    pass
why = (why or "看日志 .cache/logs/%s.log" % dt.date.today().isoformat())[:180]
q = lambda t: t.replace("\\", "\\\\").replace('"', '\\"')
print('display notification "%s" with title "%s"' % (q(why), q("原声日更失败（退出码 %s）" % os.environ["RC"])))
PYEOF
)
    [ -n "$script" ] && osascript -e "$script" >/dev/null 2>&1 || true
  }
  trap notify_failure EXIT

  # 体检结果另写一份进仓库（data/health-local.json），跟着这一轮提交。云端的每日手机提醒只能
  # 克隆仓库读文件 —— 跑不了这里的代码（权限分类器拦「执行外部代码」）、也读不到 issue 和
  # raw 文件（沙盒代理 403）。日更停了，这份文件就旧了，提醒按「多久没更新」报（2026-10-27）。
  health_snapshot() {
    # --cloud-watch：云端巡检红了只进 GitHub issue，带上它才进得了这份文件、到得了手机。
    python3 pipeline/healthcheck.py --cloud-watch --json data/health-local.json >/dev/null 2>&1 \
      || [ -s data/health-local.json ] || echo "体检快照没写成（不致命）"
  }
  command -v claude >/dev/null || { echo "找不到 claude CLI，PATH=$PATH"; exit 1; }
  command -v python3 >/dev/null || { echo "找不到 python3"; exit 1; }

  # **补存量的一批还在跑，就先等它跑完，再动 git 和 data/。** 它占着 data/.run.lock 写 state.json
  # 和集文件；这时候 pull／commit 会把账本写乱，run.py 拿不到锁又会「这一轮跳过」、什么都不提交。
  # 补存量那边看到日更在跑就不开下一批（backfill-source.sh 的 wait_turn），所以这里等到的空档归日更。
  # 原来是补存量在日更前后各让出两个多钟头 —— 一天 4.5 小时 GPU 闲着（2026-10-10 补罗永浩全集时改）。
  # 只等不拿锁（pipeline/runlock.py）；不走 run.py，免得「run.py 被调用过」被守护算成一次深读。
  python3 pipeline/runlock.py "${WAIT_FOR_BACKFILL_MIN:-180}" \
    || echo "补存量等了 ${WAIT_FOR_BACKFILL_MIN:-180} 分钟还没让出来，照常往下走（run.py 拿不到锁会跳过这一轮）"

  # state.json 是两条线唯一会真冲突的数据文件。没有这个驱动，冲突会在工作区
  # 留下标记，之后每次 git pull --rebase 都报 "unmerged files"，重试循环
  # 从此全撞在同一面墙上（真出过一次，那轮产出全废）。
  git config merge.podcast-state.driver 'python3 pipeline/mergestate.py %O %A %B'
  # usage.json 同理（逐日逐角色累加）。这份检出从不跑 preflight.sh，只能在这里登记。
  git config merge.usage.driver 'python3 pipeline/merge_usage.py %O %A %B'

  # 每轮开头先确认工作区没卡在未合并状态。今天真卡了一整天：heartbeat-cloud.json
  # 留了冲突标记，于是本机线照跑、心跳照写，但**提交和推送全被挡住**，日志里只有
  # 一行 "unmerged files"。原来的脱身逻辑只在推送重试循环里，而卡住的是前面的
  # 提交步骤——所以这一道必须放在最前面，覆盖后面所有路径。
  if [ -n "$(git ls-files -u)" ]; then
    echo "工作区卡在未合并状态，先脱身：$(git ls-files -u | awk '{print $4}' | sort -u | tr '\n' ' ')"
    git rebase --abort 2>/dev/null || git merge --abort 2>/dev/null || true
    if [ -n "$(git ls-files -u)" ]; then
      # abort 也救不回来（冲突是 stash pop 留下的）：丢掉工作区的冲突态，回到**本机的 HEAD**。
      # 那份改动 stash 里还有一份。**本机没推送的提交一个都不许丢。**
      # 原来这里是 `reset --hard origin/main`，注释写着「已推送的不会丢」—— 没推送的就丢了：
      # 2026-10-12 上午那轮发了 4 篇、本地提交了，补课时 Mac 重启，没来得及推；
      # 10-13 晚上这一步把整个提交扔掉，4 篇只剩 reflog 里一份（10-14 手工找回）。
      git reset -q --hard HEAD
    fi
  fi

  # 上一轮被打断（Mac 重启 / 关机）留下的建站产物：改回 HEAD，收尾时从数据重建。
  # 不改回的话，下面的 autostash 把它们收走，云端这期间也建过站，恢复必然冲突，
  # 这一轮就拒绝深读（2026-10-13 上午）。只动建站产物，data/ 一个字不碰。
  python3 pipeline/gitsync.py reset-site HEAD \
    || echo "建站产物改不回 HEAD（不致命：autostash 照常兜着）" >&2
  # data/ 和建站产物之外的过期文件（推送重试留下的旧文档之类）同样改回 HEAD，否则 autostash 恢复会冲突。
  python3 pipeline/gitsync.py reset-code HEAD \
    || echo "源码和文档改不回 HEAD（不致命：autostash 照常兜着）" >&2

  # 本机没推送的提交 rebase 不上去时用：不 rebase，把它们改过的**数据**折到远端之上、
  # 留在工作区等这一轮提交；建站产物取远端的，收尾时从数据重建。和推送重试是同一套
  # （reset --mixed + adopt）。原提交先挂在 refs/rescue/ 下，折坏了也找得回来。
  fold_onto_origin() {
    local OURS; OURS=$(git rev-parse HEAD)
    git update-ref "refs/rescue/$(date +%Y%m%d-%H%M%S)" "$OURS" || return 1
    git reset -q --mixed origin/main || return 1
    git checkout -q origin/main -- pipeline scripts tests .github assets 2>/dev/null || true
    python3 pipeline/gitsync.py reset-code origin/main || return 1
    python3 pipeline/gitsync.py reset-site origin/main || return 1
    python3 pipeline/gitsync.py adopt "$OURS" origin/main data || return 1
    python3 pipeline/gitsync.py restore-deleted data >/dev/null || return 1
  }

  # 主轮先推被拒时的第二条路。远端这期间只动了本机这个提交没碰的文件（云端每小时只改它自己的心跳），
  # 就做一个「远端 + 本机提交」的合并提交推上去 —— **不动工作区、不动本地分支**。两边碰了同一个文件
  # 就不并、照旧交给收尾：生成的页面不许按文本合（见收尾那趟）。合并提交的第二个父提交就是本机这个
  # 提交本身，收尾推送被拒时 adopt 的三方基线（merge-base）正好是它；换成 rebase 出来的副本，基线退回
  # 分叉点，用量账本会把主轮算两次。（2026-10-30：主轮 15 篇做了两个小时，这期间远端多了两个改测试的
  # 提交，先推被拒，15 篇只能等补课跑完。）
  merge_push_disjoint() {
    local ours theirs base both tree m
    git fetch -q origin main || return 1
    ours=$(git rev-parse HEAD) && theirs=$(git rev-parse origin/main) || return 1
    base=$(git merge-base "$ours" "$theirs") || return 1
    both=$(comm -12 <(git diff --name-only "$base" "$theirs" | sort) \
                    <(git diff --name-only "$base" "$ours" | sort))
    [ -z "$both" ] || { echo "  远端和本机改了同一批文件（$(echo $both | cut -c1-120)），不并"; return 1; }
    tree=$(git merge-tree --write-tree "$theirs" "$ours") || return 1
    m=$(git -c user.name="podcast-bot" -c user.email="podcast-bot@users.noreply.github.com" \
        commit-tree "$tree" -p "$theirs" -p "$ours" \
        -m "$(git log -1 --format=%s "$ours")（并上远端的新提交）") || return 1
    git push -q origin "$m:refs/heads/main" 2>/dev/null
  }

  START_REV=$(git rev-parse HEAD 2>/dev/null)
  # **autostash 恢复失败时 git pull 的退出码仍是 0**：只打一句 "Applying autostash resulted in
  # conflicts"，stash 留着，工作区里是冲突标记。这份副本就这样一声不响堆到 26 个 stash
  # （POSTMORTEM §33）。判据不看退出码，看 stash 有没有多出来。
  n_autostash() { git stash list 2>/dev/null | grep -c 'autostash$' || true; }
  STASH_BEFORE=$(n_autostash)
  # 先同步：state.json 在 git 里，云端刚发过的不能重复发。
  #
  # **这一步失败就不许深读。** 原来是 `|| true`：拉不下来照跑，而 state.json
  # 是旧的 —— 于是把远端已经发过的集又深读一遍，标题还不一样（模型不确定），
  # slug 因此不同，没有任何东西认得出来。真烧掉过好几篇的钱：这份副本
  # 落后 29 个提交时，本机重复深读了 thisweekinmicr、brainsandmachi、
  # cn27f438、cn2aa250 —— 每一篇都在远端已经有了。
  #
  # 拉不下来的正确反应是**停手**，不是带着旧账本继续花钱。
  if ! git pull --rebase --autostash -q origin main; then
    # **先修，修不好再停。** 只写「停」的代价实测过：一个未跟踪的
    # data/en/*.json 和远端新增的同名文件撞上（autostash 不管未跟踪文件，
    # merge 直接中止），于是每天两次、连着 4 天撞同一块石头，
    # 本机线一篇没发 —— 而本机线是 ASR 和 YouTube 的唯一通路。
    # 失败要分类：这一类是**可修补**，不是**直接停**。
    git rebase --abort 2>/dev/null || git merge --abort 2>/dev/null || true
    # 挡路的未跟踪产物挪走（不是删）。只挪远端确实有的那些 ——
    # 本机独有的稿子一个字都不能碰。
    moved=0
    keep="$REPO/.cache/collided/$(date +%Y%m%d-%H%M%S)"
    while IFS= read -r f; do
      [ -z "$f" ] && continue
      git cat-file -e "origin/main:$f" 2>/dev/null || continue
      mkdir -p "$keep/$(dirname "$f")" && mv "$f" "$keep/$f" && moved=$((moved+1))
    done < <(git -c core.quotepath=false status --porcelain -uall |
             awk '/^\?\? /{sub(/^\?\? /,""); print}')
    [ "$moved" -gt 0 ] && echo "挪开 $moved 个挡路的未跟踪产物 → ${keep}，重试同步"
    ahead=$(git rev-list --count origin/main..HEAD 2>/dev/null || echo 0)
    if [ "$moved" -gt 0 ] && git pull --rebase --autostash -q origin main; then
      echo "同步成功（第二次）"
    elif [ "${ahead:-0}" -gt 0 ] && fold_onto_origin && git pull --rebase --autostash -q origin main; then
      # 没推送的提交里带着建站产物（推送重试五次都失败的那种），rebase 必然撞上云端的建站。
      # 原来这里直接「同步失败、本轮不深读」，而下一轮还是同一个提交、同一面墙。
      echo "同步成功：本机 $ahead 个没推送的提交 rebase 不上去，数据已折到远端之上（原提交在 refs/rescue/）"
    else
    echo "同步失败：拉不下 origin/main，本轮不深读（账本是旧的，会重复发）" >&2
    behind=$(git rev-list --count HEAD..origin/main 2>/dev/null || echo "?")
    echo "  本机落后远端 $behind 个提交。先看 git status，" >&2
    echo "  确认本机未推送的稿子都安全之后再手工同步。" >&2
    # 心跳仍然要写，否则体检看到的是"这条线没跑"，而真相是"跑了但拒绝深读"
    # 心跳要写成体检读得懂的样子：文件名 heartbeat-local.json，
    # 时间键是 at，退出码键是 exit —— check_heartbeats 看到 exit 非零就报硬伤。
    # 不写的话体检看到的是"这条线没跑"，而真相是"跑了，但拒绝深读"。
    python3 - "$behind" <<'PYEOF' || true
import json, pathlib, sys, datetime
p = pathlib.Path("data/heartbeat-local.json")
try:
    d = json.loads(p.read_text())
except Exception:
    d = {}
d["at"] = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
d["exit"] = 1
d["published"] = 0
d["why"] = f"同步失败，落后 origin/main {sys.argv[1]} 个提交；本轮拒绝深读"
d.pop("scope", None)   # 这一轮什么源都没管：上一轮的范围不能留着冒充
p.write_text(json.dumps(d, ensure_ascii=False, indent=1) + "\n")
PYEOF
    exit 1
    fi
  fi

  STASH_AFTER=$(n_autostash)
  if [ "${STASH_AFTER:-0}" -gt "${STASH_BEFORE:-0}" ]; then
    # 上一轮没提交的改动收在 stash@{0} 里恢复不回来 —— 那可能是它唯一的一份。
    # 不在冲突标记上照跑（下面 checkdata 会拿远端版本把 JSON「修好」，本机那份就只剩 stash 里了），
    # 停下来、写进心跳。下一轮开头的脱身逻辑会把工作区对齐远端，stash 留给人看。
    echo "同步时 autostash 恢复冲突：上一轮没提交的改动收在 stash@{0}，恢复不回来，本轮不深读" >&2
    echo "  冲突的文件：$(git diff --name-only --diff-filter=U 2>/dev/null | tr '\n' ' ')" >&2
    python3 pipeline/heartbeat.py local 1 --published 0 \
      --why "同步时 autostash 恢复冲突（stash 多了一个），本轮拒绝深读；看过 stash@{0} 再 drop" || true
    exit 1
  fi

  # **同步「成功」不等于工作区是好的。**
  # autostash 恢复时冲突，git pull 的退出码仍是 0：只警告一句，把冲突标记
  # 留在工作区，stash 也留着（实测那台机器堆了 5 个）。于是那一轮照跑，
  # 深读发了 6 篇，最后在建站读 data/en/_sources.json 时撞上
  # `<<<<<<< Updated upstream` 崩掉 —— 6 篇稿子既没提交也没推，
  # 只躺在工作区里，而体检看到的是「这条线没跑」。
  # 坏账本要在**花钱之前**发现。判据不看 git 的退出码，直接读 data 下的 JSON。
  if ! python3 pipeline/checkdata.py; then
    echo "同步之后 data 下仍有坏掉的 JSON，本轮不深读" >&2
    python3 pipeline/heartbeat.py local 1 --published 0 \
      --why "同步后 data 下有坏掉的 JSON（多半是 autostash 冲突留下的标记），本轮拒绝深读" || true
    exit 1
  fi
  if [ "${STASH_AFTER:-0}" -gt 0 ]; then
    # 心跳会记下这个数（heartbeat.py 的 autostash 字段），体检见到非零就报硬伤
    echo "注意：git stash 里留着 $STASH_AFTER 个 autostash，是历次同步恢复失败留下的，看过再 drop" >&2
  fi

  # **开跑时看见的远端是哪一版，同步完当场记下。** 心跳原来写的时候才去读 origin/main，默认
  # 中间没有别的 fetch —— 可同一个仓库的 worktree 共用远端引用：跑批期间在 worktree 里 fetch／push
  # 一次，origin/main 就往前走，体检据此报「这条线的 git pull 没起作用」（11-09 第 3 轮：16:40 开跑，
  # 16:56 从 worktree 推了个修复，收尾体检报硬伤）。heartbeat.py 优先用这个值。
  PODCAST_SYNCED=$(git rev-parse --short origin/main 2>/dev/null || true)
  export PODCAST_SYNCED

  # **拉下了新版就用新版跑。** bash 边读边执行：这一轮开头读进来的是同步前的旧脚本，git pull
  # 换掉文件后它照样执行旧的那份。2026-09-25 晚上那轮就是这样：新的 build.py 生成了 hot.json，
  # 旧脚本的提交清单里却还没有它，热门名单就没推上去（心跳里的 rev 是新的，跑的脚本是旧的）。
  # 输出接到 /dev/null：新脚本自己会 tee 进同一个日志，这里再接一次就每行写两遍。
  if [ -z "${PODCAST_REEXEC:-}" ] && [ -n "$START_REV" ] \
     && ! git diff --quiet "$START_REV" HEAD -- scripts/local-daily.sh 2>/dev/null; then
    echo "这次同步更新了 local-daily.sh（$START_REV → $(git rev-parse --short HEAD)），用新版重新执行"
    # env -i + 原始环境：新脚本从 launchd 给的那一份环境起步，不继承旧脚本导出的任何东西
    exec env -i /bin/bash -c 'eval "$1"; export PODCAST_REEXEC=1; exec bash "$2"' _ \
         "$ORIG_ENV" "$REPO/scripts/local-daily.sh" >/dev/null 2>&1
  fi

  # **云端停了，本机接班。** 云端深读关着（心跳 llm=off）、最后一轮失败，或 10 小时没有心跳，
  # 这一轮就多出几篇、**全站信源都管**。不然云端一停，它那 49 档源就跟着停 —— 2026-09-25 停用
  # DeepSeek 之后云端没有 Claude 的 key，站上只剩本机那一批。云端恢复了就自动退回。
  #
  # 「全站都管」这四个字在注释里写了一天，代码里没有：接班只调大了篇数，--only-residential 还在，
  # Odd Lots / Dwarkesh / Acquired 这些只归云端的源一篇都轮不到。守护也只查了篇数那一行。
  # 现在：接班清掉 ONLY_RESIDENTIAL、补课也放开范围，心跳记下这一轮管的是 all 还是 residential，
  # 体检在「云端深读关着、本机又只管住宅那批」时报硬伤（check_every_source_has_a_producer）。
  # 不用 heredoc：这段在管道块里，heredoc 在这里出过「单独跑正常、真跑批一声不响」的事故。
  # 判据在 pipeline/heartbeat.py 的 cloud_down()：体检判「住宅之外那批有没有人管」用的是同一个函数。
  CLOUD_DOWN=$(python3 -c 'import sys; sys.path.insert(0, "pipeline"); from heartbeat import cloud_down; print(cloud_down())' 2>/dev/null)
  SCOPE=residential
  CATCHUP_ONLY="--only-residential"
  [ -z "$ONLY_RESIDENTIAL" ] && SCOPE=all && CATCHUP_ONLY=""
  if [ -n "$CLOUD_DOWN" ]; then
    # 8 → 10（2026-11-12）：写稿改 medium 省下的额度换成多发，一班的总额度和原来大致持平。
    : "${TAKEOVER_LIMIT:=10}"
    # 接班只许放大、不许缩小：手动给了 LIMIT=20 追积压，接班却按 8 篇跑（2026-10-30 11:15）。
    usual=$LIMIT
    [ "$LIMIT" -lt "$TAKEOVER_LIMIT" ] 2>/dev/null && LIMIT=$TAKEOVER_LIMIT
    echo "$CLOUD_DOWN —— 本机接班：这一轮全站信源都管、最多 $LIMIT 篇（平时只管住宅 IP 那批、$usual 篇）"
    ONLY_RESIDENTIAL=""
    SCOPE=all
    CATCHUP_ONLY=""
  fi
  # 手动 ONLY=… 只跑那几档：别记成「全站都管了」（体检会把它当成住宅之外那批有人管）
  [ -n "$ONLY" ] && SCOPE=only

  ONLY_ARG=""
  [ -n "$ONLY" ] && ONLY_ARG="--only $ONLY"
  # 默认只跑云端抓不到的那批，避免和云端重复劳动
  [ -n "$ONLY_RESIDENTIAL" ] && ONLY_ARG="$ONLY_ARG --only-residential"

  # **开跑前先探一下模型能不能用。** 2026-10-22 订阅周额度用完，10-27 发现 claude CLI 登录掉了 ——
  # 原来要先扫完两百档 feed、转写一圈，最后以「error=7，部署有问题」收场，心跳也不推，云端体检
  # 30 小时后才看见「没心跳」，而那时它淹没在一个已经红了五天的 issue 里，用户先发现「几天没更新了」。
  # 探针只花一次 haiku 调用。探出来的原因写进心跳、**推上去**，体检下一班就报出具体原因。
  if [ -z "${LLM_API_KEY:-}" ] && [ -z "${SKIP_LLM_PROBE:-}" ]; then
    probe=$(perl -e 'alarm 120; exec @ARGV' claude -p --model haiku "reply with the single word ok" 2>&1 \
            | tail -3 | tr '\n' ' ')
    why=""
    case "$probe" in
      # **403 Request not allowed 不当成「没登录」。** 11-05 21:30 → 11-09 10:30 连着 8 班都是
      # 「Failed to authenticate. API Error: 403 Request not allowed」，原来落进下面「没登录」那一支，
      # 报警叫人去 /login —— 而那四天根本没人 /login，11-09 Claude app 一打开登录就自己续上了。
      # 403 有两个来源，按网络出口分开说：出口在 Anthropic 不服务的地区 → 看 VPN；
      # 出口正常 → 定时任务自己续不上登录（app 关着），换长效 token 就一劳永逸。
      *"Request not allowed"*)
        loc=$(curl -s --max-time 10 https://www.cloudflare.com/cdn-cgi/trace 2>/dev/null | sed -n 's/^loc=//p')
        case "${loc:-}" in
          CN|HK|MO|RU|BY|IR|KP|SY|CU)
            why="网络出口在 ${loc}，Anthropic 不服务这个地区 —— 看 VPN（快连）连上没有、节点对不对（${probe}）" ;;
          *)
            if [ -n "${CLAUDE_CODE_OAUTH_TOKEN:-}" ]; then
              why="长效 token 被拒 —— 重新跑 claude setup-token，再 bash scripts/set-cli-token.sh（出口 ${loc:-查不到}；${probe}）"
            else
              why="定时任务续不上 Claude 登录（Claude app 关着时就会这样）—— 打开 Claude app 会自己续上；一劳永逸：claude setup-token，再 bash scripts/set-cli-token.sh（出口 ${loc:-查不到}；${probe}）"
            fi ;;
        esac ;;
      *"Not logged in"*|*"/login"*|*"ailed to authenticate"*)
        if [ -n "${CLAUDE_CODE_OAUTH_TOKEN:-}" ]; then
          why="钥匙串里的长效 token 失效了 —— 重新跑 claude setup-token，再 bash scripts/set-cli-token.sh（${probe}）"
        else
          why="claude CLI 没登录 —— 在终端里跑 claude，再输入 /login（${probe}）"
        fi ;;
      *"hit your"*"limit"*|*"limit"*"resets"*|*"usage limit"*)
        why="Claude 订阅额度用完（${probe}）" ;;
    esac
    if [ -n "$why" ]; then
      echo "模型用不了，本轮不深读：$why" >&2
      # 这一班已经为同一个原因推过心跳、弹过通知：每小时的重试只记日志，不再提交、推送、弹窗
      if python3 pipeline/slot.py quiet "$why"; then
        echo "（同一个原因这一班已经报过了；下一个整点再探）" >&2
        QUIET_FAIL=1
        exit 6
      fi
      python3 pipeline/heartbeat.py local 6 --published 0 --why "$why" || true
      git add data/heartbeat-local.json 2>/dev/null || true
      git -c user.name="podcast-bot" -c user.email="podcast-bot@users.noreply.github.com" \
          commit -q -m "heartbeat: local（模型用不了）" 2>/dev/null || true
      git push -q origin main || echo "心跳推送失败（体检 30 小时后会从「没心跳」看出来）"
      exit 6
    fi
  fi

  # --followup：记跟随账本（该跟的源最新一集有没有被落下），体检读它。只有这一处记 —— 补课不记。
  python3 pipeline/run.py $ONLY_ARG --followup \
      --limit "$LIMIT" --days "$DAYS" --max-words "$MAX_WORDS" $EXTRA
  rc=$?
  echo "run.py exit=$rc"

  # 心跳：这条线跑过没有、跑成什么样，必须留下痕迹。装好 ≠ 在跑——
  # launchd 那次装上之后 runs = 0，一次没触发，而没有任何东西会告诉你。
  # 体检脚本读的就是这个文件（见 pipeline/healthcheck.py）。
  # 心跳换成正式脚本，不再用 heredoc：第一版嵌在被管道接走的花括号块里，
  # 单独执行正常、真跑批却一声不响地没写出文件。心跳自己静默失效等于白做。
  python3 pipeline/heartbeat.py local "$rc" --scope "$SCOPE" || echo "心跳没写成（不致命，但要查）"

  # residential 源的体检只能在这里做：它们在机房 IP 上必然 403，云端那边的每周
  # 体检对它们没有意义（而且曾经把四档主力源刷到 2/3 次连续失败，差一次就被
  # 自动移除）。每周日跑一次就够，别每天都去敲人家的 feed。
  if [ "$(date +%u)" = "7" ]; then
    python3 pipeline/resolve_sources.py --check --only-residential 2>&1 | tail -20 || true
  fi

  [ "$rc" -ne 0 ] && exit "$rc"

  if [ -z "$(git status --porcelain data/episodes)" ]; then
    # 没有新内容也要把心跳推上去：否则"跑了但闸门全拦下"和"根本没跑"分不开，
    # 而这两件事需要完全不同的处理。
    echo "本轮没有新内容，只推心跳和状态"
    health_snapshot
    # **写了什么就提交什么，整个 data/。** 原来只 add 心跳和 state.json：run.py 写的
    # usage.json 就一直躺在工作区里，下一轮开头被 autostash 收走、恢复时一冲突就留一个 stash。
    git add -A data 2>/dev/null || true
    git diff --cached --quiet && exit 0
    git -c user.name="podcast-bot" -c user.email="podcast-bot@users.noreply.github.com" \
        commit -q -m "heartbeat: local"
    git pull -q --rebase --autostash origin main || true
    git push -q origin main || echo "心跳推送失败（不致命）"
    exit 0
  fi

  # 新集要译成英文才会进 /en/。**每条发布线都要接**——原来只有云端日更接了，
  # 本机线（住宅 IP 那条，中文播客主要靠它）发的内容在英文站上一直缺。
  # 失败不阻塞：没译的不渲染，宁可少几篇也不要中英混排。
  # **主轮的稿先译好、建好再先推。** 原来只在补课之后译：2026-11-03 10:58 主轮 5 篇先推上去，
  # 11:04 重启打断补课，英文版一直没出，4 个小时后体检报「6 篇只有中文」硬伤、CI 红。
  # 收尾那一趟照样再译一遍（补课发的集）。
  python3 pipeline/transsources.py || true
  python3 pipeline/transspeakers.py || true
  tr_main=0
  for i in 1 2 3; do
    n=$(python3 pipeline/translate.py --pending | tail -1)
    [ "$n" = "0" ] && break
    echo "主轮待译 $n 篇（第 $i 轮）"
    tr_main=1
    python3 pipeline/translate.py --limit 20 --workers 4 || break
  done
  # 译了才重建：run.py 发稿时已经建过站，那时这几篇还没有译文。封面先缓存再建，同收尾那趟。
  if [ "$tr_main" = 1 ]; then
    python3 pipeline/cache_covers.py || true
    python3 pipeline/build.py || echo "主轮重建没过闸门（页面照常写出，体检会报）"
  fi

  # 只加数据。原来这里是 git add -A，会把工作区里未提交的源码改动一起扫进
  # bot 的提交，历史就变成误导性的（"build: regenerate site" 里躺着 run.py 的改动）。
  # **提交前核一遍：树里有没有少掉 origin 已经有的集。**
  #
  # 实测事故（2026-09-21）：上面那一整套同步恢复逻辑跑完，工作区仍然落后
  # origin 56 篇 —— 这份副本堆了 20 个 stash（autostash 反复失败留下的），
  # 树早就和远端漂开了。而这里照样 add、照样 commit，于是**把 50 篇已发布的集
  # 删除推了上去**。查的时候发现它们不在 data/retired/，不是下站，是丢了。
  #
  # 少了就停手。少几篇不发是小事；把别人发过的删掉、还带着一句
  # "digest: N new (local)" 推上去，外面看不出任何异样，那才是大事。
  missing=$(python3 - <<'PYEOF'
import subprocess, pathlib
def names(ref):
    o = subprocess.run(["git","ls-tree","-r","-z","--name-only",ref,"data/episodes"],
                       capture_output=True).stdout.decode()
    return {f.split("/")[-1] for f in o.split("\0") if f}
try:
    disk = {p.name for p in pathlib.Path("data/episodes").glob("*.json")}
    print(len(names("origin/main") - disk))
except Exception:
    print(0)
PYEOF
)
  if [ "${missing:-0}" -gt 0 ]; then
    echo "同步没真正完成：树里缺 $missing 篇 origin 已有的集，本轮不提交" >&2
    echo "（提交等于把这些集删掉推上去 —— 见 check_vanished_episodes）" >&2
    python3 pipeline/heartbeat.py local 1 --why "落后 origin $missing 篇，未提交" || true
    exit 1
  fi

  # 体检快照跟主轮一起先推：原来只在收尾时写，补课一被打断（2026-10-29 12:53 重启）仓库里那份就停在
  # 两天前，第二天 9:00 的手机提醒拿着「claude CLI 没登录」这种早就好了的硬伤去推。
  health_snapshot
  # 数据一律 `git add -A data`，不再手写清单（理由见下面建站那一趟）。
  # **主轮建好的页面也一起加。** run.py 发了稿就建站（run.py 的 build.main()），原来这一趟只推数据、
  # 页面等收尾或云端定时重建：2026-10-29 主轮 17:18 推上 5 篇，页面到 18 点以后才有，中间一个多小时
  # 点进去全是 404，CI 也因为「数据 1304 篇、站上 1295 篇」红着。清单同样取 gitsync.py site-paths。
  # 带上 assets：run.py 建站前先缓存了新集的封面（assets/cover），不带的话页面先推上去、封面文件
  # 还在本地，点开是破图。
  MAIN_SITE=$(python3 pipeline/gitsync.py site-paths assets) || MAIN_SITE=""
  git add -A data $MAIN_SITE 2>/dev/null || true
  n=$(git diff --cached --name-only | grep -c 'data/episodes/' || true)
  git -c user.name="podcast-bot" -c user.email="podcast-bot@users.noreply.github.com" \
      commit -q -m "digest: $n new (local)"
  # **主轮的稿先推上去，不等补课。** 原来整轮只在最后推一次，补课一跑一两个小时，
  # 中间 Mac 重启 / 关机，主轮发的稿就只躺在本地提交里（2026-10-12 上午 4 篇，
  # 下一轮又被脱身逻辑扔掉）。只推不拉：拉就要和云端的建站合并（10-13 那次冲突）。
  # 被拒（远端有新提交）：两边没碰同一个文件就并成一个合并提交推（merge_push_disjoint）；碰了就
  # 留给收尾那趟：那里 reset --mixed 到远端、数据三方对齐、页面从数据重建，
  # 这个带着页面的本地提交不会被 rebase；没跑到收尾就被打断，下一轮开头 fold_onto_origin 同样处理。
  if git push -q origin main 2>/dev/null; then
    echo "主轮 $n 篇的数据和页面已先推上去"
  elif merge_push_disjoint; then
    echo "主轮 $n 篇的数据和页面已先推上去（远端有新提交、没碰同一个文件：并成合并提交推的）"
  else
    echo "主轮先推被拒（远端有新提交），收尾时一起推"
  fi
  # ---- 新源建档 ----
  # 加了源就该有内容，不该等人来问。residential 的那批（YouTube 字幕 / 转写）
  # 只有这条线做得了：云端定时跑批不含 asr 且 --skip-residential。
  # --catchup 只跑「已发布不足 6 篇的新源」，建起来就自动退出这个集合。
  #
  # **预算按机器的实际空闲来定，不按习惯来。** 量过三件事：
  #   · 抓 165 档 feed + 筛候选 只要 15 秒，手上常年有 400 条候选 —— 发现不是瓶颈；
  #   · 本地转写 12.2× 实时（56 分钟音频 274 秒），一集约 5 分钟，是瓶颈；
  #   · 并行转写没用：同一段音频 1 路 20.7 秒、2 路 21.3、3 路 33.7 —— GPU 已经吃满，
  #     _ASR_LOCK 拦得对，多开只会互相拖慢。
  # 而这台机器一天只跑两轮、每轮占 25 分钟，**GPU 一天闲 23 小时**。
  # 瓶颈拆不动的时候，能拿的只有那些没在用的时间。
  # limit 8 → 24：每轮约两小时转写，仍然只用掉空闲的一小部分。
  # per-source 3 → 2：同样的预算铺到更多档源上 —— 建档要的是「每档都被碰到」，
  # 不是「某一档一次发三篇」。
  # $EXTRA：没有 key 时走 claude CLI，--limit 24 > 3 必须显式确认花订阅额度。停用 DeepSeek 后
  # 这一步漏了它，每轮都被 run.py 拒掉（2026-09-25 晚上那轮日志：「拒绝执行：--limit 24 超过 3」）。
  # 补课（给新源补存量）是 token 大头：有 API key 时一轮 24；走订阅额度时按「最省 token」只放 4，
  # 额度先给新集（2026-09-26 用户要求）。新集排在补课之前，补课撞上上限也挤不掉新集。
  if [ -n "${LLM_API_KEY:-}" ]; then : "${CATCHUP_LIMIT:=24}"; else : "${CATCHUP_LIMIT:=4}"; fi
  # 回溯 180 天，不是 30：更新慢的新源（小天章约两个月一集、摊牌一个多月）最新一集常常
  # 已经在 30 天外，30 天的窗口里一集都没有 —— 加进来的源永远建不起档，用户点名的必读
  # 也进不了「热门」（2026-10-09）。每轮篇数仍由 CATCHUP_LIMIT 卡着，窗口宽不多花 token。
  python3 pipeline/run.py --catchup 180 $CATCHUP_ONLY --no-build \
      --per-source 2 --limit "$CATCHUP_LIMIT" --triage-min 7 --review-min 7 $EXTRA || true

  # ---- 人物频道：每轮顺带补几条线索（data/people.json，见 pipeline/people.py）----
  # 2026-11-18 用户定：每轮 4 条，不挤日更——排在主轮和补课之后，额度先给新集。
  # 只在本机线跑：线索全是 YouTube，字幕只有住宅 IP 取得到。
  # 手动 ONLY=… 跑单个源时不碰它（那是在救某一档，不该顺手花别的额度）。
  : "${PEOPLE_LIMIT:=4}"
  if [ -z "$ONLY" ] && [ "$PEOPLE_LIMIT" -gt 0 ]; then
    echo "===== 人物频道（每轮 $PEOPLE_LIMIT 条）====="
    python3 pipeline/people.py --next "$PEOPLE_LIMIT" || echo "人物频道这轮没跑成（不致命）"
  fi

  # ---- 每周一趟：YouTube 观察名单 ----
  # 只有这条线取得到 YouTube 字幕（住宅 IP；云端机房 IP 会被判成机器人）。
  # 而字幕是走 YouTube 的**全部理由**：全站 158 篇文稿走 ASR，每集都要花钱
  # 转写，走字幕的一分钱不花。
  # **每周一趟，不是每天。** 云端 IP 吃不到字幕，验字幕+入库只能在本机这条线；
  # 但观察名单变动很慢，而每天跑的代价是实打实的：
  #   · 名单里近百个频道，每个要逐支视频取字幕直到命中（yt-dlp，慢且招限流）；
  #   · 被评过分又没收的频道，**每天会被重新评一次**——curate 只对已在册的
  #     去重，评过但没收的不记账，那是重复的模型钱。
  # 用 ISO 周数当戳（date +%G%V），一周只落一次；周一跑，跑过就跳过。
  if [ "$(date +%u)" = "1" ] && [ ! -f "$REPO/.cache/yt-week-$(date +%G%V)" ]; then
    echo "===== YouTube 观察名单（每周一趟）====="
    mkdir -p "$REPO/.cache"
    if python3 pipeline/ytsource.py --json data/yt-watchlist.json \
         --out "$REPO/.cache/yt-cand.json"; then
      if grep -q '"feed"' "$REPO/.cache/yt-cand.json" 2>/dev/null; then
        python3 pipeline/curate.py --discover 7 \
          --from-feeds "$REPO/.cache/yt-cand.json" || true
      else
        echo "没有验到字幕的新频道，本轮不入库"
      fi
    fi
    touch "$REPO/.cache/yt-week-$(date +%G%V)"
  fi

  python3 pipeline/transsources.py || true
  python3 pipeline/transspeakers.py || true
  # 译到没有待译为止：三棵树要同一次推送一起上线，
  # 译固定篇数的话，发得比译得多的那一轮就会只推中文。
  for i in 1 2 3; do
    n=$(python3 pipeline/translate.py --pending | tail -1)
    [ "$n" = "0" ] && break
    echo "待译 $n 篇（第 $i 轮）"
    python3 pipeline/translate.py --limit 20 --workers 4 || break
  done
  # 封面先缓存到本站再构建 —— 不缓存的话每张封面都直连第三方域名，
  # 首页曾经因此要跟 12 个域名各握一次手，最慢的单张 1607ms。
  # 这一步原来不在任何发布线里，只在手动跑的时候才生效。
  python3 pipeline/cache_covers.py || true
  python3 pipeline/build.py
  # 繁体站歧义字：没审过的三字上下文交给模型（pipeline/twreview.py）。对的登记、错的改掉并重建繁体树，
  # 结果记在 data/tw-review.json，下面 `git add -A data` 一起提交。跑不成不阻塞：2 天没跑成体检报硬伤。
  python3 pipeline/twreview.py || echo "繁体审阅没跑成（不致命；2 天没跑成体检会报）"
  # **建站产物的清单只有一份：pipeline/gitsync.py 的 SITE。** 云端 curate / backfill 也用它。
  # 这里原来手写一张，每加一种产物都得跟着改，漏了就是"本机线永远不提交它"——
  # e（分享短链）、log（更新日志）漏过；c（分类页）、api.json、zt（专题）从没进过，
  # 靠云端的 git add -A 兜着。curate.yml 抄的那张更短，2026-09-28 推出去半套站（POSTMORTEM 34）。
  # 守护从 build.py / tw.py 实际写出的路径推导产物集合，和 SITE 对不上就红。
  # site-paths 只列此刻真实存在（磁盘或索引里有）的路径：git add 碰到一个不匹配的
  # pathspec 会整条作废，而下面的 `2>/dev/null || true` 会把它吞掉，数据也跟着不提交。
  # 分页文件（cards-1.json … cards-N.json）按磁盘和索引两边展开，页数变少时删掉的那几页也提交。
  # assets 是本机线自己加的：cache_covers 把封面缓存进 assets/cover。
  SITE_FILES=$(python3 pipeline/gitsync.py site-paths assets) \
    || { echo "取不到建站产物清单（gitsync.py site-paths），本轮不提交"; exit 1; }
  # **数据也要一起加。**
  # 上面那趟 `git add data/episodes` 发生在日更之后，而**建档（--catchup）
  # 和 YouTube 观察名单是在它之后才发集的** —— 那些集的数据文件永远赶不上
  # 那一趟，只有页面进了仓库。
  # 实测：本机线推上去 418 个正文页、却只有 414 个数据文件
  # （instituteforad ×2、youdead、tal 四篇建档出的集）。
  # 后果不是少了四个文件：下一次谁跑 build.py 都是**从数据重建**，
  # 这四页会被当成孤儿删掉，钱白花、内容消失，而账本里查不到它们发过。
  # data/covers.json：cache_covers 每轮都会改它，原来没在清单里 —— 云端 `git add -A` 顺手带着，
  # 云端一停，本机缓存下的封面就永远不进仓库，首页封面一直直连第三方。
  #
  # **数据不再手写清单，整个 data/ 都加（`git add -A data`，和云端一样）。** 手写清单是
  # 同一个坑的第三次：先漏 data/episodes 之外的集，再漏 covers.json，这次漏的是
  # data/catchup.json —— 建档（--catchup）每轮都写它，本机线从没提交过，云端停用之后
  # 仓库里那份停在 09-25，体检连着三天报「新源建档没跑过」，而建档其实每天两轮都在跑
  # （POSTMORTEM §33）。usage.json、translate-failed.json 也一样从没进过仓库。
  # 体检读的是仓库，**不提交 = 体检量到的是提交清单，不是这条线干了什么。**
  # 守护 LocalLineLeavesNothingTheHealthcheckReadsUncommitted 真跑一遍这个脚本来核。
  #
  # 搜索引擎通知挪到提交**之前**：indexnow.py 把结果写进 data/indexnow.json（体检读它），
  # 放在推送之后的话这份留痕永远落在下一轮之外 —— 本机线晚一轮才提交，
  # 云端 runner 一销毁就没了。提交前通知只比推送早几十秒，而 Pages 部署本来就在推送之后。
  python3 pipeline/indexnow.py || echo "indexnow 通知失败（不致命）"
  health_snapshot
  git add -A data $SITE_FILES 2>/dev/null || true
  git -c user.name="podcast-bot" -c user.email="podcast-bot@users.noreply.github.com" \
      commit -q -m "build: regenerate site" || true

  # 冲突时不做三方合并：生成产物永远从合并后的数据重建。原来这里用
  # `git pull --rebase` + `commit --amend`，两轮跑批同时重建站点必然在
  # index.html / feed.xml 上冲突，rebase 反复失败——云端就是这么丢掉 11 篇的。
  for i in 1 2 3 4 5; do
    if git push -q origin main; then
      # **每条发布线都要通知搜索引擎**（上面提交之前已经通知过，留痕跟着这次推送上去了）。
      # 原来只有云端日更接了，而这条线是中文播客的主力（住宅 IP）——它发的内容只能等
      # 爬虫自己回来，那是几天到几周。三棵树的 URL 都提交（见 indexnow.py）。
      echo "已推送"
      exit 0
    fi
    # 留下未合并文件就先脱身，否则之后每次 pull 都报 unmerged
    if [ -n "$(git ls-files -u)" ]; then
      git rebase --abort 2>/dev/null || git merge --abort 2>/dev/null || true
      git checkout -q -- data/state.json 2>/dev/null || true
    fi
    echo "push 重试 $i"
    git fetch -q origin main
    OURS=$(git rev-parse HEAD)
    # 冲突时不做三方合并。三步都必需：
    #   --mixed  索引对齐远端。用 --soft 的话索引还是旧基线的整棵树，下一个提交会把
    #            这期间别人推上来的源码全部回退——真出过事（见 POSTMORTEM 七）。
    #   取回删除 远端有而本机磁盘没有的数据文件，此刻在 git 眼里是"被删除"，
    #            直接 git add 会把别人刚发的内容删掉。只取回缺失的，不覆盖我们改过的。
    #   reconcile state.json 是索引不是真相，从磁盘重建，不参与合并。
    git reset -q --mixed origin/main
    # **源码也要对齐。** --mixed 只挪索引，磁盘上的 pipeline/ scripts/ 还是旧版本，
    # 于是 HEAD 看着是最新的、跑的却是旧程序（2026-09-24 体检：本机线跑的是几轮前的代码）。
    # bot 不该改源码，所以这里直接让它们等于远端。
    git checkout -q origin/main -- pipeline scripts tests .github assets 2>/dev/null || true
    # 上面那张目录清单之外的（根目录的 POSTMORTEM.md、README.md……）同样取远端的，不然留成旧版
    #（2026-11-02 磁盘上的 POSTMORTEM.md 少了远端刚加的 §37），下一轮开头 autostash 恢复冲突。
    python3 pipeline/gitsync.py reset-code origin/main || {
      echo "重试时对齐源码和文档失败，本轮不提交（产出还在本地，下次跑批会带上）" >&2; exit 1; }
    # **数据也要三方对齐，不能拿磁盘整份盖上去。** reset 之后，本机这轮没碰、而另一条线
    # 刚改过的文件（对方的心跳、建档留痕、用量账本……）在磁盘上还是旧的，下面 `git add -A data`
    # 会把它们倒回去。adopt：本机没动过的取远端，两边都动过的走合并驱动（见 gitsync.py）。
    python3 pipeline/gitsync.py adopt "$OURS" origin/main data || {
      echo "重试时对齐远端数据失败，本轮不提交（产出还在本地，下次跑批会带上）" >&2; exit 1; }
    # 取回必须走 -z：非 ASCII 路径会被 git 转义，checkout 找不到文件又被 || true 吞掉，
    # 2026-09-23 就这样把 19 篇中文名的已发布集当成删除推了上去（见 pipeline/gitsync.py）。
    python3 pipeline/gitsync.py restore-deleted data
    python3 pipeline/run.py --reconcile >/dev/null 2>&1 || true
    python3 pipeline/build.py >/dev/null
    # 重建之后再取一次：分页数可能变了，pipeline/ 也刚换成远端的版本。
    SITE_FILES=$(python3 pipeline/gitsync.py site-paths assets) \
      || { echo "取不到建站产物清单（gitsync.py site-paths），本轮不提交"; exit 1; }
    # **data/en 也要加。** 原来重试分支漏了它：译稿留成未跟踪文件，别的线提交同名文件后，
    # 下一次同步被这些文件挡住、autostash 冲突——2026-09-23 那次事故就是从这里开始的。
    # 现在整个 data/ 都加（上面 adopt 已经把别人的改动对齐回来了）。
    git add -A data $SITE_FILES 2>/dev/null || true
    if git diff --cached --quiet; then echo "已是最新，无需推送"; exit 0; fi
    # 提交前再核一次：树里少了 origin 已有的集，提交就等于把它们删掉。
    python3 pipeline/gitsync.py missing origin/main data/episodes >/dev/null || { echo "重试后树里仍缺 origin 已有的集，拒绝提交"; exit 1; }
    git -c user.name="podcast-bot" -c user.email="podcast-bot@users.noreply.github.com" \
        commit -q -m "digest + build (local)"
    sleep $((RANDOM % 5 + 3))
  done
  echo "push 失败——本轮产出仍在本地，下次跑批会带上"
  exit 1
} 2>&1 | tee -a "$LOG"
run_rc=$?     # 这一轮的退出码要原样交出去（通知、slot 判断、测试都认它），别被下面的 kick_people 盖掉

# 这一班跑完就顺手开人物补跑。整点那一拉指望不上：launchd 不会在日更这个任务还在跑时再拉起它，
# 12-01 10:30 那班跑到 11:30 以后，11:30 那一下根本没发生——补跑要白等到下一个整点。
kick_people
exit "$run_rc"
